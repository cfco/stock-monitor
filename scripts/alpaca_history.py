#!/usr/bin/env python3
"""
alpaca_history.py — Alpaca 美股历史数据（REST API，免费版 IEX 口径）

分工约定（整个美股方案统一遵循「实时=WS、历史=REST」）：
  - 本文件只管 REST：历史 K 线、最新价快照（休市兜底）、昨收缓存、交易时段判断
  - 实时推送在 alpaca_stream.py（WebSocket），它会反过来调用本文件

免费版（Basic plan）关键约束，代码据此设计：
  - 实时/历史数据口径统一用 feed=iex（免费版仅 IEX 交易所数据免费且实时，
    SIP 全市场实时需付费；请求带 feed=sip 会 403）
  - 夜盘（ET 20:00-04:00，23/5 交易时段）：行情由 Blue Ocean ATS 提供，
    免费版可用 feed=overnight 取实时指示性报价、feed=boats 取历史 K 线
    （延迟 15 分钟），日盘仍用 IEX。实时推送由 alpaca_stream 连
    wss://stream.data.alpaca.markets/v1beta1/overnight
  - REST 限流 200 次/分钟，本模块自带本地限流器（上限 180，留余量）
  - 代理：美股数据统一走本地代理 127.0.0.1:7890（直连访问不到 Alpaca，用户指定）
  - 数据窗口：日盘 ET 04:00-20:00 + 夜盘 ET 20:00-04:00（周一 00:00 到周五
    20:00 连续有行情）；实测 20:00 起既有指示性报价也有成交

返回格式与 A 股接口对齐（复用悬浮图渲染）：
  K 线 = [{'time','open','high','low','close','volume'}, ...] 升序
    1min   → time='HH:MM'（北京时间）
    daily  → time='MM-DD'（北京时间日期）
  快照 = {code: {'price','yest_close','change_pct'}}
"""

import datetime
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

# ============================================================
# 常量与时区
# ============================================================
DATA_API = 'https://data.alpaca.markets/v2'          # 行情数据 API（K线/报价/快照）
TRADING_API = 'https://paper-api.alpaca.markets/v2'  # 交易 API（免费版默认 paper 账户，assets 名称在这）
LIVE_API = 'https://api.alpaca.markets/v2'           # 交易 API 实盘地址（paper key 打这里会 401，兜底用）
FEED = 'iex'                    # 日盘（ET 04:00-20:00）实时/历史口径
FEED_OVERNIGHT = 'overnight'    # 夜盘（ET 20:00-04:00）实时指示性报价（免费版可用）
FEED_BOATS = 'boats'            # 夜盘历史 K 线（Blue Ocean ATS，延迟 15 分钟）
MAX_REQ_PER_MIN = 180           # 官方 200/分钟，留 20 次余量避免 429
SNAPSHOT_TTL = 60               # 快照缓存有效期（秒）：休市时价格不变，不必每轮请求
SNAPSHOT_RETRY_BACKOFF = 60     # 单只股票缺失/请求失败后的重试间隔
SNAPSHOT_QUOTE_MAX_AGE = 300     # 最新报价事件超过 5 分钟不作为实时价
SYMBOLS_PER_BATCH = 250         # Alpaca 批量 symbols 单次上限
# 盘前盘后用买卖中值当现价的前提：价差够窄。实测（ET 05:28 盘前）AAPL
# bp=325.91 / ap=360.46（价差 10%）且无成交，中值 343.19 比昨收低 1.1%，
# 直接取中值会显示假涨跌、并可能误触目标价预警 —— 价差超这个比例就不认这条报价
MAX_SPREAD_RATIO = 0.01

TZ_ET = ZoneInfo('America/New_York')   # 美东（判断交易时段/是否"今天"）
TZ_SH = ZoneInfo('Asia/Shanghai')      # 北京（K 线时间展示口径）

# 周期映射：悬浮图周期 → Alpaca timeframe
TIMEFRAME_MAP = {'1min': '1Min', 'daily': '1Day', 'weekly': '1Week'}

# 美股默认走本地代理（直连访问不到 Alpaca 时用 127.0.0.1:7890），可通过
# 设置页「美股代理」或环境变量 STOCK_MONITOR_ALPACA_PROXY 覆盖：
#   host:port  → 走该 HTTP 代理
#   direct     → 直连（同时忽略系统代理环境变量）
#   留空       → 用环境变量，仍为空则回退默认 127.0.0.1:7890
DEFAULT_PROXY = '127.0.0.1:7890'
PROXY_ENV_VAR = 'STOCK_MONITOR_ALPACA_PROXY'
PROXY_HOST = '127.0.0.1'
PROXY_PORT = 7890


def _build_opener(host, port):
    if host:
        proxy_url = f'http://{host}:{port}'
        return urllib.request.build_opener(urllib.request.ProxyHandler({
            'http': proxy_url,
            'https': proxy_url,
        }))
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def parse_proxy(value):
    """把配置/环境变量里的代理写法归一为 (host, port)；direct/none → ('', 0)。"""
    text = (value or '').strip()
    if not text:
        text = (os.environ.get(PROXY_ENV_VAR) or '').strip()
    if not text:
        text = DEFAULT_PROXY
    if text.lower() in ('direct', 'none', 'off'):
        return '', 0
    if '://' in text:
        text = text.split('://', 1)[1]
    text = text.split('/', 1)[0]
    host, sep, port_text = text.rpartition(':')
    if not sep or not host:
        host, port_text = text, '7890'
    try:
        port = int(port_text)
    except ValueError:
        port = 7890
    if not (0 < port < 65536):
        port = 7890
    return host.strip(), port


def configure_proxy(proxy=''):
    """应用代理配置（设置保存 / 启动时调用）；空值按环境变量→默认代理处理。"""
    global PROXY_HOST, PROXY_PORT, _OPENER
    host, port = parse_proxy(proxy)
    PROXY_HOST, PROXY_PORT = host, port
    _OPENER = _build_opener(host, port)


_OPENER = _build_opener(PROXY_HOST, PROXY_PORT)

# ============================================================
# 凭证（由 floating_window 启动时从配置注入）
# ============================================================
_creds = {'key': '', 'secret': ''}
_creds_lock = threading.Lock()


def configure(api_key, secret):
    """注入 Alpaca API 凭证（设置界面保存后调用）"""
    with _creds_lock:
        _creds['key'] = (api_key or '').strip()
        _creds['secret'] = (secret or '').strip()


def has_credentials():
    """是否已配置可用凭证（未配置时美股功能整体静默停用）"""
    with _creds_lock:
        return bool(_creds['key'] and _creds['secret'])


def _headers():
    """REST 请求头：凭证放在 Header，绝不打印到日志"""
    with _creds_lock:
        key, secret = _creds['key'], _creds['secret']
    return {
        'APCA-API-KEY-ID': key,
        'APCA-API-SECRET-KEY': secret,
        'Accept': 'application/json',
        'User-Agent': 'stock-monitor/1.0',
    }


# ============================================================
# 交易时段判断（日盘 04:00-20:00 + 夜盘 20:00-04:00 = 连续 24 小时）
# ============================================================
def in_us_day_window(now=None):
    """是否处于日盘数据窗口：ET 周一至五 04:00-20:00

    ET 04:00-09:30 盘前、09:30-16:00 正式盘、16:00-20:00 盘后，
    这三段 IEX feed 都有数据。
    """
    now = now or datetime.datetime.now(TZ_ET)
    if now.weekday() >= 5:                      # 周六/周日无日盘
        return False
    minutes = now.hour * 60 + now.minute
    return 4 * 60 <= minutes < 20 * 60


def in_us_overnight(now=None):
    """是否处于夜盘报价时段：ET 20:00-04:00（Blue Ocean ATS）

    实测 Blue Ocean 从 20:00 起就有连续更新的指示性报价与成交，因此报价口径
    从 20:00 起算；周日 20:00 开、周五 04:00 收，周五晚间与周六无夜盘。
    """
    now = now or datetime.datetime.now(TZ_ET)
    weekday = now.weekday()
    minutes = now.hour * 60 + now.minute
    if weekday == 5:                            # 周六整日无夜盘
        return False
    if weekday == 6:                            # 周日 20:00 开始有报价
        return minutes >= 20 * 60
    if weekday == 4 and minutes >= 20 * 60:     # 周五晚间无夜盘
        return False
    return minutes >= 20 * 60 or minutes < 4 * 60


def in_us_overnight_trading(now=None):
    """是否处于夜盘成交时段：ET 20:00-04:00

    实测（ET 12-27 20:01）20:00 起 BOATS 就有成交，分钟K 也随 15 分钟延迟
    陆续产出，因此分时K线从 20:00 起就走 feed=boats，不再等 21:00 —— 否则
    开盘首小时的分时图会缺一段。
    """
    return in_us_overnight(now)


def seconds_to_next_session_boundary(now=None):
    """距下一个交易时段分界（ET 04:00 / 20:00）还有多少秒

    WebSocket 用它在分界点主动断开重连：日盘流（IEX）与夜盘流（overnight）
    是两条不同的地址，不能一条连接跨时段硬撑。
    """
    now = now or datetime.datetime.now(TZ_ET)
    for day_offset in range(3):
        day = (now + datetime.timedelta(days=day_offset)).date()
        for hour in (4, 20):
            boundary = datetime.datetime.combine(
                day, datetime.time(hour, 0), tzinfo=TZ_ET)
            if boundary > now:
                return max(1.0, (boundary - now).total_seconds())
    return 3600.0


def in_us_data_window(now=None):
    """是否处于美股有行情的时段：日盘 04:00-20:00 + 夜盘 20:00-04:00

    即周一 00:00 到周五 20:00 连续不断（唯一空档是周五 20:00 至周日 20:00），
    节假日 Alpaca 流基本无数据，连接本身无害，不单独判节假日。
    """
    now = now or datetime.datetime.now(TZ_ET)
    return in_us_day_window(now) or in_us_overnight(now)


def _quote_feed(now=None):
    """当前时段该用的报价 feed：夜盘走 overnight（Blue Ocean 指示性报价），日盘走 IEX"""
    return FEED_OVERNIGHT if in_us_overnight(now) else FEED


# ============================================================
# 本地限流器（免费版 200 请求/分钟）
# ============================================================
_rate_lock = threading.Lock()
_req_times = []          # 最近 60 秒内的请求时间戳
_cool_until = 0.0        # 收到 429 后的冷却截止时间


def _allow_request():
    """本地节流：60 秒窗口内不超过 MAX_REQ_PER_MIN 次；429 冷却期内直接拒绝"""
    now = time.time()
    with _rate_lock:
        if now < _cool_until:
            return False
        # 清出窗口外的旧记录
        while _req_times and now - _req_times[0] > 60:
            _req_times.pop(0)
        if len(_req_times) >= MAX_REQ_PER_MIN:
            return False
        _req_times.append(now)
        return True


def _mark_rate_limited():
    """收到 429：冷却 60 秒，期间所有 REST 请求直接跳过，避免雪上加霜"""
    global _cool_until
    with _rate_lock:
        _cool_until = time.time() + 60
    print('[Alpaca REST] 触发限流(429)，本地冷却 60 秒')


# ============================================================
# HTTP 底层
# ============================================================
def _http_get(path, params=None, timeout=6, base=None, quiet_401=False):
    """GET Alpaca REST，返回 dict；失败/限流/无数据返回 None

    base: 指定 API 地址（默认行情 DATA_API；assets 等交易 API 端点传 TRADING_API/LIVE_API）
    quiet_401: 401 不打印 —— paper key 打 live 地址（或反之）会 401，
               这是「地址不适用」而非凭证错误，打印会误导排查
    注意：404（该 symbol 无数据）与 401（凭证无效）都归入 None，
    由调用方按空结果降级处理，不让单只股票拖垮整批。
    """
    if not has_credentials():
        return None
    if not _allow_request():
        return None

    url = (base or DATA_API) + path
    if params:
        url += '?' + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=_headers())
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            body = resp.read().decode('utf-8')
        return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        if e.code == 429:
            _mark_rate_limited()
        elif e.code == 401 and not quiet_401:
            print('[Alpaca REST] 401 凭证无效，请检查 API Key/Secret')
        elif e.code not in (401, 404):   # 404=该代码无数据，属正常空态，不刷屏
            print(f'[Alpaca REST] HTTP {e.code}: {path}')
        return None
    except Exception as e:
        print(f'[Alpaca REST] 请求失败 {path}: {e}')
        return None


# ============================================================
# 昨收缓存（涨跌幅基准，snapshot 与日K预取都会更新它）
# ============================================================
_prev_close = {}                    # {symbol: 昨收/前收}
_prev_lock = threading.Lock()


def get_prev_close(symbol):
    with _prev_lock:
        return _prev_close.get(symbol.upper())


def _set_prev_close(symbol, value):
    if value is not None:
        with _prev_lock:
            _prev_close[symbol.upper()] = float(value)


def _parse_iso(ts):
    """解析 Alpaca ISO8601 时间戳（兼容结尾 Z 写法，Py3.10 的 fromisoformat 不认 Z）"""
    if not ts:
        return None
    try:
        return datetime.datetime.fromisoformat(str(ts).replace('Z', '+00:00'))
    except ValueError:
        return None


def _session_date(t_et):
    """bar → 所属美股交易日

    夜盘 20:00 之后的成交归属下一交易日（Alpaca 的 trade date 口径：
    20:00-23:59 记 T+1，00:00-04:00 记当日），这样「周一 20:00 → 周二 04:00」
    能连续归到同一个交易日，分时图不会被零点切成两段。
    """
    if t_et.hour >= 20:
        return t_et.date() + datetime.timedelta(days=1)
    return t_et.date()


def _same_day_bars(rows_desc, session_aware=False):
    """按「最新一根所在的 ET 交易日」过滤降序 bar 列表（时间戳坏的直接跳过）

    session_aware=True 时按夜盘口径归日（见 _session_date），夜盘跨零点不分段；
    日盘 IEX 数据本来没有夜盘 bar，沿用自然日即可。
    """
    kept = []
    day = None
    for bar in rows_desc:
        t = _parse_iso(bar.get('t')) if isinstance(bar, dict) else None
        if t is None:
            continue
        t_et = t.astimezone(TZ_ET)
        et_day = _session_date(t_et) if session_aware else t_et.date()
        if day is None:
            day = et_day
        if et_day != day:
            break                       # 降序排列，往后都是更早的交易日
        kept.append(bar)
    return kept


def _bar_number(bar, key):
    """bar 数值字段安全取值（坏数据按 0 处理，不能让一只股票拖垮整根K线）"""
    try:
        return float(bar.get(key) or 0)
    except (AttributeError, TypeError, ValueError):
        return 0.0


def _trade_date_start_iso(day):
    """交易日 → bar 时间戳（00:00 ET；北京时间仍是同一天，标签不会错日）"""
    start = datetime.datetime.combine(day, datetime.time(0, 0), tzinfo=TZ_ET)
    return start.astimezone(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _merge_daily_sessions(day_rows, overnight_rows):
    """IEX 日盘日K + BOATS 夜盘日K → 一个完整交易日的日K

    美股交易日从前一晚 20:00（夜盘）到当日 20:00（盘后结束），免费档没有
    SIP 全市场日K，单看任一条 feed 都缺半个交易日：
      - open 取夜盘开盘（更早），close 取日盘收盘（更晚）
      - high/low 取两端极值，volume 相加（两个场所各自的部分成交量）
    bar 时间戳统一归一到交易日 00:00 ET，并按交易日降序返回。
    """
    merged = {}

    def _put(day, row, is_overnight):
        o = _bar_number(row, 'o')
        h = _bar_number(row, 'h')
        low = _bar_number(row, 'l')
        c = _bar_number(row, 'c')
        item = merged.get(day)
        if item is None:
            merged[day] = {'o': o, 'h': h, 'l': low, 'c': c,
                           'v': _bar_number(row, 'v')}
            return
        if is_overnight and o > 0:
            item['o'] = o                      # 夜盘更早：交易日开盘价在夜盘
        elif not is_overnight and c > 0:
            item['c'] = c                      # 日盘更晚：收盘价取日盘
        item['h'] = max(item['h'], h)
        lows = [x for x in (item['l'], low) if x > 0]
        item['l'] = min(lows) if lows else 0.0
        item['v'] += _bar_number(row, 'v')

    # 先放日盘再放夜盘：_put 依赖这个顺序决定 open/close 取哪边
    for row in day_rows or []:
        t = _parse_iso(row.get('t')) if isinstance(row, dict) else None
        if t is None:
            continue
        _put(t.astimezone(TZ_ET).date(), row, False)
    for row in overnight_rows or []:
        t = _parse_iso(row.get('t')) if isinstance(row, dict) else None
        if t is None:
            continue
        _put(_session_date(t.astimezone(TZ_ET)), row, True)

    return [{'t': _trade_date_start_iso(day), **merged[day]}
            for day in sorted(merged, reverse=True)]


def _fetch_overnight_daily(symbol, count, start):
    """夜盘日K（BOATS，延迟 15 分钟）；取不到返回 []，日K退回日盘口径"""
    data = _http_get(f'/stocks/{urllib.parse.quote(symbol)}/bars', {
        'timeframe': '1Day',
        'limit': min(count + 1, 1000),
        'sort': 'desc',
        'feed': FEED_BOATS,
        'adjustment': 'raw',
        'start': start,
    })
    return (data or {}).get('bars') or []


def _close_of(bar):
    """取日K收盘价；坏数据返回 None。
    原先是 bars_desc[1]['c'] 裸下标，一根缺字段的 bar 会让整批美股快照抛出去，
    结果是「一只票的坏数据 → 所有美股这一轮全部没有行情」。"""
    try:
        return float(bar.get('c') or 0) or None
    except (AttributeError, TypeError, ValueError):
        return None


def _resolve_prev_close(bars_desc, now_et=None):
    """从按时间降序排列的日K里解析「涨跌幅基准价」

    口径约定（与 A 股 yest_close 对齐）：
      - 夜盘内：基准=最近一次日K收盘（夜盘归属下一交易日，涨跌幅对的是昨收）
      - 最新日K是今天（日盘内）→ 今天已在交易，基准=昨天收盘（b1.c）
      - 最新日K不是今天（今天还没有 bar）：
          * 当前处于今天的数据窗口（盘前/白天刚开）→ 基准=最新日K收盘（b0.c，即昨收）
          * 窗口外（周末/深夜）→ 显示最近交易日的当日涨跌，基准=b1.c
    返回 (基准价, 最新日K收盘价)；bar 不足时基准可能为 None。
    """
    if not bars_desc:
        return None, None
    now_et = now_et or datetime.datetime.now(TZ_ET)
    b0 = bars_desc[0]
    t0 = _parse_iso(b0.get('t')) if isinstance(b0, dict) else None
    b0_is_today = bool(t0 and t0.astimezone(TZ_ET).date() == now_et.date())
    latest_close = _close_of(b0)
    prev_bar_close = _close_of(bars_desc[1]) if len(bars_desc) > 1 else None

    if in_us_overnight(now_et):
        prev = latest_close                      # 夜盘：对比最近一次收盘，而不是再前一日
    elif b0_is_today:
        prev = prev_bar_close
    elif in_us_data_window(now_et):
        prev = latest_close                      # 盘前：报价对昨收
    else:
        prev = prev_bar_close or latest_close
    return prev, latest_close


DAILY_BARS_PER_SYMBOL = 32     # 40 自然日约 28 个交易日，留余量按 32 根/只估算


def _fetch_daily_bars(codes):
    """批量拉最近 2 根日K（降序），返回 ({symbol: [bar, ...]}, 请求失败的 symbol 集)"""
    out = {}
    failed = set()
    # 必须显式传 start：实测不传 start 时 Alpaca 返回 bars=null（空），
    # 40 自然日足够覆盖 2 根日K（长假/停牌也够）
    start = (datetime.datetime.now(TZ_ET) - datetime.timedelta(days=40)).date().isoformat()
    # limit 是整次请求的总条数上限（1000）：按每股 32 根估算分块，自选股再多也不会截断
    chunk_size = max(1, min(SYMBOLS_PER_BATCH, 1000 // DAILY_BARS_PER_SYMBOL))
    for i in range(0, len(codes), chunk_size):
        chunk = codes[i:i + chunk_size]
        data = _http_get('/stocks/bars', {
            'symbols': ','.join(chunk),
            'timeframe': '1Day',
            # 注意：limit 是「整次请求的 bar 总数」，不是每股条数 —— 传 2*N 时
            # 实测只返回其中一只股票（其余股票一根都没有，昨收直接变 None）。
            # 取 1000（接口上限）覆盖小自选列表的 40 天日K绰绰有余
            'limit': 1000,
            'sort': 'desc',
            'feed': FEED,
            'adjustment': 'raw',
            'start': start,                   # 实测缺省 start 会返回空，必须给
        })
        bars_map = (data or {}).get('bars')
        if data is None:
            failed.update(sym.upper() for sym in chunk)
        elif isinstance(bars_map, dict):
            for sym, rows in bars_map.items():
                if rows:
                    out[sym.upper()] = rows
    return out, failed


def _fetch_latest_quotes(codes):
    """批量拉最新报价（含盘前盘后与夜盘），返回 ({symbol: quote_dict}, 请求失败的 symbol 集)

    夜盘用 feed=overnight（Blue Ocean 指示性报价，免费版可用），日盘用 IEX。
    """
    out = {}
    failed = set()
    feed = _quote_feed()
    for i in range(0, len(codes), SYMBOLS_PER_BATCH):
        chunk = codes[i:i + SYMBOLS_PER_BATCH]
        data = _http_get('/stocks/quotes/latest', {
            'symbols': ','.join(chunk),
            'feed': feed,
        })
        q_map = (data or {}).get('quotes')
        if data is None:
            failed.update(sym.upper() for sym in chunk)
        elif isinstance(q_map, dict):
            for sym, q in q_map.items():
                if isinstance(q, dict) and q:
                    out[sym.upper()] = q
    return out, failed


def pick_quote_price(bp, ap, last_trade=None, ref=None):
    """报价 → 可信现价（REST 与 WebSocket 共用的唯一口径）

    优先级：最近成交价 > 买卖中值（仅当价差够窄）> 单边价。
    价差过宽时返回 None，由调用方回退到最近收盘价 —— 盘前"有价无市"的中值
    只是挂单噪声，拿它算涨跌会显示假百分比甚至误触预警（见 MAX_SPREAD_RATIO）。
    ref 只用于判定价差宽窄，不参与取值。
    """
    try:
        bp = float(bp or 0)
        ap = float(ap or 0)
    except (TypeError, ValueError):
        return None
    try:
        lt = float(last_trade or 0)
    except (TypeError, ValueError):
        lt = 0
    if lt > 0:
        return round(lt, 4)
    if bp > 0 and ap > 0:
        mid = (bp + ap) / 2
        reference = float(ref or 0) if ref else 0
        if reference > 0 and abs(ap - bp) / reference > MAX_SPREAD_RATIO:
            return None                      # 宽价差：中值不可信
        return round(mid, 4)
    if bp > 0:
        return round(bp, 4)
    if ap > 0:
        return round(ap, 4)
    return None


def _quote_price(q, ref=None):
    """从最新报价里取价（口径见 pick_quote_price）"""
    if not isinstance(q, dict):
        return None
    return pick_quote_price(q.get('bp'), q.get('ap'), q.get('p'), ref)


# ============================================================
# 快照批量（休市兜底：最近收盘价 + 涨跌幅）
# ============================================================
_snap_lock = threading.Lock()
_snap_fetch_lock = threading.Lock()   # 串行化 REST 快照请求，避免旧响应覆盖新结果
_snap_cache = {}                  # {symbol: snapshot}
_snap_ts = 0.0                    # 上次请求 codes 全部成功的时间
_snap_fresh_ts = {}               # {symbol: 该 symbol 最近一次成功刷新时间}
_snap_retry_after = {}            # {symbol: 缺失/失败后的下一次可请求时间}


def _snapshot_results_locked(codes, now):
    """只返回本次请求的缓存；超过 TTL 或处于失败退避期的旧值明确标 stale。"""
    out = {}
    for code in codes:
        snap = _snap_cache.get(code)
        if snap is None:
            continue
        age = now - _snap_fresh_ts.get(code, 0.0)
        item = dict(snap)
        item['stale'] = bool(snap.get('stale')) or (
            not (0 <= age < SNAPSHOT_TTL) or now < _snap_retry_after.get(code, 0.0)
        )
        out[code] = item
    return out


def latest_snapshot_batch(codes, force=False):
    """批量获取美股最新价快照（REST 兜底路径）

    返回 {code: {'price','yest_close','change_pct','stale'}}；取不到的不含在结果里。
    每只股票独立缓存 TTL，缺失/请求失败后退避 60 秒；旧缓存可用但一定标 stale=True。
    force=True 绕过新鲜 TTL（如 WebSocket 每次连上后要拿一次最新昨收），
    但缺失/失败退避仍生效，避免强制补拉高频击穿配额。
    请求整体串行，避免并发调用时旧响应或迟到失败覆盖新结果。
    """
    codes = list(dict.fromkeys(c.upper() for c in codes if c))
    if not codes or not has_credentials():
        return {}
    with _snap_fetch_lock:
        return _latest_snapshot_batch_serialized(codes, force)


def _latest_snapshot_batch_serialized(codes, force):
    global _snap_ts
    now = time.time()
    with _snap_lock:
        due = []
        for code in codes:
            fresh = 0 <= now - _snap_fresh_ts.get(code, 0.0) < SNAPSHOT_TTL
            if (force or not fresh) and now >= _snap_retry_after.get(code, 0.0):
                due.append(code)
        if not due:
            return _snapshot_results_locked(codes, now)

    daily, daily_failed = _fetch_daily_bars(due)
    quotes, quotes_failed = _fetch_latest_quotes(due)
    now_et = datetime.datetime.now(TZ_ET)
    in_window = in_us_data_window(now_et)      # 窗口内用实时报价，窗口外用收盘价

    updated = {}
    failed = daily_failed | quotes_failed
    for sym in due:
        if sym in failed:
            continue                        # 任一接口失败都不用另一接口的旧价冒充新鲜快照
        bars = daily.get(sym)
        prev, latest_close = _resolve_prev_close(bars, now_et) if bars else (None, None)
        if prev is not None:
            _set_prev_close(sym, prev)

        quote = quotes.get(sym)
        if in_window and not isinstance(quote, dict):
            continue                            # 畸形/缺失报价进入退避，不拖垮同批其它股票
        quote = quote if isinstance(quote, dict) else {}
        if (in_window and latest_close is None and not quote.get('p')
                and quote.get('bp') and quote.get('ap')):
            continue                            # 昨收未知无法判宽价差：双侧报价暂不采信
        quote_price = _quote_price(quote, ref=latest_close)
        if in_window and sym not in quotes:
            continue                            # 缺报价进入 60s 退避，不用收盘价冒充成功刷新
        price = quote_price
        quote_time = _parse_iso(quote.get('t'))
        quote_ts = quote_time.timestamp() if quote_time else None
        stale = not in_window or quote_price is None
        if in_window and quote_ts is not None:
            stale = stale or now - quote_ts > SNAPSHOT_QUOTE_MAX_AGE or quote_ts - now > 60
        elif in_window:
            stale = True
        # 休市（数据窗口外）优先用最近收盘价（选项6-A）：
        # 盘后报价的买卖价差可能极宽（实测 AAPL 周五盘后 bp=328.76/ap=363.43，
        # 中值 346 严重偏离收盘 343.39），窗口外用中值会显示"错价"
        if not in_window and latest_close:
            price = latest_close
        if price is None:
            price = latest_close               # 窗口内但无实时报价 → 最近收盘价兜底
        if price is None:
            continue

        # 涨跌幅 = (现价 - 基准) / 基准；基准拿不到就留 None（渲染为 '--'）
        change_pct = None
        base = get_prev_close(sym)
        if base:
            change_pct = round((price - base) / base * 100, 2)

        updated[sym] = {
            'price': price,
            'yest_close': base,
            'change_pct': change_pct,
            'stale': stale,
            'quote_ts': quote_ts,
        }

    # 合并进缓存（失败的 symbol 保留旧值，避免网络抖动时价格闪烁为 '--'）
    with _snap_lock:
        _snap_cache.update(updated)
        unresolved = set(due) - set(updated)
        for sym in updated:
            _snap_fresh_ts[sym] = now
            _snap_retry_after.pop(sym, None)
        for sym in unresolved:
            _snap_retry_after[sym] = now + SNAPSHOT_RETRY_BACKOFF
        if not unresolved and not failed:
            _snap_ts = now
        if len(_snap_cache) > 300:              # 防无界增长
            for key in list(_snap_cache)[:-100]:
                _snap_cache.pop(key, None)
                _snap_fresh_ts.pop(key, None)
                _snap_retry_after.pop(key, None)
        return _snapshot_results_locked(codes, now)


# ============================================================
# 股票名称（Alpaca assets 接口，设置界面代码自动补名称用）
# ============================================================
_assets_cache = {}                 # {symbol: name} 进程内缓存
_assets_loaded = False
_assets_ts = 0.0
_assets_lock = threading.Lock()
_assets_load_lock = threading.Lock()   # 串行化全量拉取，避免并发线程重复打接口
_assets_failed_at = 0.0                # 上次拉取失败时间（失败冷却，避免每次输入都重试）
ASSETS_RETRY_BACKOFF = 60


def _assets_in_cooldown():
    return bool(_assets_failed_at) and (time.time() - _assets_failed_at) < ASSETS_RETRY_BACKOFF


def _load_assets(max_pages=6):
    """全量拉取美股资产列表（分页），建立 symbol → name 映射

    /v2/assets 属于交易 API（不在 data.alpaca.markets 上，打行情地址是 404）：
    免费版默认 paper 账户 → 先打 paper 地址；paper key 打实盘地址会 401，
    此时再兜底试实盘地址（覆盖用实盘账户的用户）。
    该接口不属于行情数据，不占 feed 口径限制；美股 active 约 1 万多只，
    limit=10000 约 2 页拉完。拉取失败保留旧缓存并进入 60 秒冷却，避免
    断网时每次输入都重试两个 base × 10 秒超时。返回是否加载成功。
    """
    global _assets_loaded, _assets_ts, _assets_failed_at
    with _assets_load_lock:
        for base in (TRADING_API, LIVE_API):
            names = {}
            token = None
            for _ in range(max_pages):
                params = {'status': 'active', 'asset_class': 'us_equity', 'limit': 10000}
                if token:
                    params['page_token'] = token
                # quiet_401：换 base 兜底时的 401 是地址不适用，不是凭证错误
                data = _http_get('/assets', params, timeout=10, base=base, quiet_401=True)
                if data is None:
                    break                        # 该 base 不可用（如 paper key 打实盘），换下一个
                rows = data if isinstance(data, list) else []
                for a in rows:
                    sym = (a or {}).get('symbol')
                    nm = (a or {}).get('name')
                    if sym and nm:
                        names[sym.upper()] = nm
                token = (data or {}).get('next_page_token') if isinstance(data, dict) else None
                if not rows or not token:
                    break
            if names:
                with _assets_lock:
                    _assets_cache.update(names)
                    _assets_loaded = True
                    _assets_ts = time.time()
                    _assets_failed_at = 0.0
                print(f'[Alpaca] 已加载 {len(names)} 只美股名称')
                return True
        _assets_failed_at = time.time()
        return False


def get_symbol_name(symbol, refresh_hours=24):
    """查美股名称；未命中缓存时懒加载 assets（每 24 小时最多全量刷一次）"""
    sym = (symbol or '').upper()
    if not sym or not has_credentials():
        return ''
    with _assets_lock:
        if sym in _assets_cache:
            return _assets_cache[sym]
        need_load = (not _assets_loaded) or (time.time() - _assets_ts > refresh_hours * 3600)
    if need_load and not _assets_in_cooldown():
        try:
            _load_assets()
        except Exception as e:
            print(f'[Alpaca] 加载股票名称失败: {e}')
    with _assets_lock:
        return _assets_cache.get(sym, '')


def search_symbols_by_name(query, limit=20):
    """按名称反查美股代码（不区分大小写子串匹配），返回 [(symbol, name), ...]。

    未配置凭证时返回 []；assets 缓存懒加载口径与 get_symbol_name 一致。
    名称前缀命中的排在前面，其余按代码排序，最多返回 limit 条。
    """
    q = (query or '').strip().lower()
    if not q or not has_credentials():
        return []
    with _assets_lock:
        need_load = (not _assets_loaded) or (time.time() - _assets_ts > 24 * 3600)
    if need_load and not _assets_in_cooldown():
        try:
            _load_assets()
        except Exception as e:
            print(f'[Alpaca] 加载股票名称失败: {e}')
    with _assets_lock:
        matches = [(sym, nm) for sym, nm in _assets_cache.items() if q in nm.lower()]
    matches.sort(key=lambda item: (not item[1].lower().startswith(q), item[0]))
    return matches[:limit]


# ============================================================
# 历史 K 线（悬浮图数据源）
# ============================================================
def get_kline(code, period='1min', count=60):
    """获取美股历史 K 线（多周期），返回与 A 股一致的格式

    period: '1min' | 'daily' | 'weekly' → Alpaca 1Min / 1Day / 1Week
    数据源：Alpaca bars REST，desc 取最近 count 根后反转为升序。
    日盘用 feed=iex；夜盘分时改用 feed=boats（Blue Ocean，延迟 15 分钟），
    否则夜盘时段 IEX 没有成交，分时图会是一片空白。
    时间统一转北京时间展示（与 A 股卡片的本地时间口径一致）。
    """
    if not has_credentials():
        return []
    symbol = (code or '').upper()
    timeframe = TIMEFRAME_MAP.get(period)
    if not timeframe:
        return []

    overnight = in_us_overnight_trading()
    feed = FEED_BOATS if (period == '1min' and overnight) else FEED
    # 必须显式传 start：实测缺省 start 时 Alpaca bars 返回 null（空），K线会全空。
    # 按周期给回溯窗口（自然日），保证覆盖 count 根 + 长假/停牌余量
    start_days = {'1Min': 5, '1Day': 400, '1Week': 1500}[timeframe]
    start = (datetime.datetime.now(TZ_ET) - datetime.timedelta(days=start_days)).date().isoformat()

    data = _http_get(f'/stocks/{urllib.parse.quote(symbol)}/bars', {
        'timeframe': timeframe,
        'limit': min(count, 1000),
        'sort': 'desc',
        'feed': feed,
        'adjustment': 'raw',
        'start': start,                         # 实测缺省 start 会返回空，必须给
    })
    rows = (data or {}).get('bars') or []
    if not rows:
        return []                               # 404（无数据）也走这里，静默降级

    if period == '1min':
        # 只保留最新一根所在的交易日：盘前今日不足 count 根时，desc 取数会把上一
        # 交易日的 bar 补进来，而标签只有 HH:MM → 图上出现两根同一时刻分属两天
        rows = _same_day_bars(rows, session_aware=overnight)
        if not rows:
            return []

    # 日K顺手更新昨收缓存（挂机跨日时保持涨跌幅基准新鲜）
    if period == 'daily':
        # 昨收必须用「日盘收盘」口径，所以在合并夜盘之前算 —— 合并后当天
        # 最新价会变成夜盘价，涨跌幅会被算成 0
        prev, _ = _resolve_prev_close(rows)
        _set_prev_close(symbol, prev)
        # 日K 补夜盘：交易日从 20:00 开始，免费档得把日盘/夜盘两条 feed 拼起来
        rows = _merge_daily_sessions(rows, _fetch_overnight_daily(symbol, count, start))
        if count > 0:
            rows = rows[:count]

    out = []
    for r in rows:                              # rows 为降序，反转成升序画图
        t = _parse_iso(r.get('t'))
        if t is None:
            continue
        t_sh = t.astimezone(TZ_SH)
        if period == '1min':
            time_str = t_sh.strftime('%H:%M')
        else:
            time_str = t_sh.strftime('%m-%d')
        try:
            out.append({
                'time': time_str,
                'open': float(r.get('o') or 0),
                'high': float(r.get('h') or 0),
                'low': float(r.get('l') or 0),
                'close': float(r.get('c') or 0),
                'volume': float(r.get('v') or 0),
            })
        except (TypeError, ValueError):
            continue
    out.reverse()
    return out
