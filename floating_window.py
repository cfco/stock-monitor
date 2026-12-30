#!/usr/bin/env python3
"""
floating_window.py — Stock Monitor 桌面悬浮窗 v5.6.0
PySide6 原生 Win11 风格悬浮窗：无边框、置顶、半透明、可拖拽
数据获取复用 price_alert.py（A股）+ alpaca_*.py（美股 Alpaca 免费版）：
  - A股：八路免费接口轮询（腾讯×2 / 新浪 / 东方财富×2 / 华尔街见闻 / 同花顺 / 上交所官方）
  - 美股：日盘实时=WebSocket（IEX），夜盘实时=WebSocket（v1beta1/overnight），
          REST 负责历史K线、夜盘兜底与休市价格（alpaca_history）
紧凑版：1/3 宽度，支持目标价 + 单日涨跌% 双预警
"""

import datetime
import json
import logging
import logging.handlers
import math
import os
import queue
import sys
import threading
import time


def _resource_dir():
    """只读资源目录：源码运行时是项目根，打包成 exe 后是 PyInstaller 解包目录。"""
    if getattr(sys, 'frozen', False):
        return getattr(sys, '_MEIPASS', os.path.dirname(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _data_dir():
    """可写数据目录：必须是用户看得见、重启不丢的位置。

    打包后不能再用 __file__ 定位配置文件 —— 那指向 PyInstaller 的临时解包目录，
    程序一退出就被清理，用户改好的自选股会莫名丢失。
    """
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


sys.path.insert(0, os.path.join(_resource_dir(), 'scripts'))
# 美股（Alpaca 免费版）：实时=WebSocket（alpaca_stream），历史/兜底=REST（alpaca_history）
import alpaca_history
import alpaca_stream
import secret_store  # 本地凭证 DPAPI 加密（Alpaca Key/Secret）
from kline_view import KLINE_SIZES as KLINE_SIZES
from kline_view import KlineTooltip
from kline_view import compute_kline_axis as compute_kline_axis
from price_alert import (
    check_pct_alert,
    close_tdx_client,
    configure_tdx_nodes,
    format_price,
    get_kline_1min,
    get_quotes_batch,
    get_source_health,
    is_a_share_trading_time,
    is_bj_code,
    normalize_a_share_code,
    quote_is_stale,
    search_stocks_by_name,
)
from PySide6.QtCore import QLocale, QLockFile, QPoint, Qt, QThread, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QDoubleValidator,
    QFont,
    QIcon,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QGraphicsDropShadowEffect,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStyledItemDelegate,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from quote_card import CARD_TIME_MIN_WINDOW_WIDTH, QuoteCard, _ScreenColorDetector
from symbols import is_us_symbol, normalize_us_symbol
from ui_theme import (
    COLOR_ALERT,
    COLOR_CLOSED,
    COLOR_DOWN,
    COLOR_FLAT,
    get_color,
    get_current_theme,
    set_theme,
)
from version import VERSION

# ============================================================
# 配置
# ============================================================
# 源码运行：项目内 scripts/watchlist_config.json
# 打包 exe：exe 同级的 watchlist_config.json（用户可直接编辑，重启不丢）
CONFIG_FILE = (
    os.path.join(_data_dir(), 'watchlist_config.json')
    if getattr(sys, 'frozen', False)
    else os.path.join(_data_dir(), 'scripts', 'watchlist_config.json')
)

# 运行日志目录（源码/exe 都放在用户可写的数据目录下，不写 PyInstaller 临时目录）
LOG_DIR = os.path.join(_data_dir(), 'logs')
LOG_FILE = os.path.join(LOG_DIR, 'stock-monitor.log')


class _LogTee:
    """把 print 同时写到控制台（如果有）和轮转日志文件。"""

    def __init__(self, stream, logger, level):
        self._stream = stream
        self._logger = logger
        self._level = level

    def write(self, data):
        if self._stream is not None:
            try:
                self._stream.write(data)
            except Exception:
                pass
        text = str(data).rstrip()
        if text:
            self._logger.log(self._level, text)
        return len(data)

    def flush(self):
        if self._stream is not None:
            try:
                self._stream.flush()
            except Exception:
                pass

    def __getattr__(self, name):
        if self._stream is None:
            raise AttributeError(name)
        return getattr(self._stream, name)


def setup_logging():
    """配置 2MB×3 的轮转日志，并接管 print/stderr（打包后无控制台也能留证）。

    日志目录不可写（例如 exe 放在 Program Files）时静默退化为不落盘，
    绝不能因为日志问题让整个程序起不来。
    """
    logger = logging.getLogger('stock_monitor')
    if getattr(logger, '_sm_configured', False):
        return logger
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            LOG_FILE, maxBytes=2 * 1024 * 1024, backupCount=3, encoding='utf-8'
        )
    except OSError as e:
        try:
            print(f'[Logging] 无法创建日志文件，改为仅控制台输出: {e}', file=sys.__stderr__)
        except Exception:
            pass
        logger._sm_configured = True
        return logger
    handler.setFormatter(logging.Formatter(
        '%(asctime)s %(levelname)s %(message)s', '%Y-%m-%d %H:%M:%S'
    ))
    logger.addHandler(handler)
    logger._sm_configured = True

    # 保留原控制台输出，同时落盘。注意 logger 自身只挂文件 handler、不传播，
    # 否则写日志又会进入被接管的 stderr，形成递归。
    sys.stdout = _LogTee(sys.stdout, logger, logging.INFO)
    sys.stderr = _LogTee(sys.stderr, logger, logging.ERROR)
    return logger

CRITICAL_THRESHOLD = 0.01

# 方向映射：中文显示 ↔ 英文存储
DIR_LABELS = {'below': '跌破', 'above': '涨破', 'both': '双向'}
DIR_VALUES = {'跌破': 'below', '涨破': 'above', '双向': 'both'}
PCT_DIR_LABELS = {'below': '跌', 'above': '涨', 'both': '双向'}
PCT_DIR_VALUES = {'跌': 'below', '涨': 'above', '双向': 'both'}


# ============================================================
# 配置读写 / Schema 校验
# ============================================================
VALID_SOURCES = ('auto', 'tencent', 'tdx')
VALID_THEMES = ('auto', 'dark', 'light')
VALID_KLINE_SIZES = ('small', 'medium', 'large')
VALID_DIRECTIONS = ('below', 'above', 'both')


def _finite_float(value):
    """把配置/输入转为有限 float；非法值返回 None（NaN/Infinity 一律拒绝）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def normalize_alert_item(item):
    """校验并归一单条监控项；无法修复时返回 (None, 错误说明)。

    代码大小写/``s_`` 前缀统一；北交所明确拒绝；目标价/涨跌幅必须是正数。
    返回的 dict 只含已知字段，避免脏字段进入取数路径。
    """
    if not isinstance(item, dict):
        return None, '监控项不是对象'
    raw_code = str(item.get('code') or '').strip()
    if not raw_code:
        return None, '缺少代码'
    us_code = normalize_us_symbol(raw_code)
    if us_code:
        code = us_code
    else:
        code = normalize_a_share_code(raw_code)
        if not code:
            if is_bj_code(raw_code):
                return None, f'暂不支持北交所代码 {raw_code}（仅支持沪深 sh/sz）'
            return None, f'无法识别代码 {raw_code}（A股 sh/sz + 6位数字，或美股代码）'

    target = None
    if item.get('target') is not None:
        target = _finite_float(item.get('target'))
        if target is None or target <= 0:
            return None, f'{code} 的目标价必须是正数'

    target_pct = None
    if item.get('target_pct') is not None:
        target_pct = _finite_float(item.get('target_pct'))
        if target_pct is None or target_pct == 0:
            return None, f'{code} 的目标涨跌幅必须是非零数字'
        target_pct = abs(target_pct)

    direction = item.get('dir', 'below')
    if direction not in VALID_DIRECTIONS:
        direction = 'below'
    pct_dir = item.get('pct_dir', 'both')
    if pct_dir not in VALID_DIRECTIONS:
        pct_dir = 'both'
    return {
        'code': code,
        'name': str(item.get('name') or '').strip(),
        'target': target,
        'dir': direction,
        'target_pct': target_pct,
        'pct_dir': pct_dir,
        'position': str(item.get('position') or ''),
        'note': str(item.get('note') or ''),
    }, ''


def normalize_config(raw):
    """按当前版本 schema 归一配置，返回配置副本；不因局部坏字段整份丢弃。

    - 顶层必须是对象
    - tdx_nodes 必须是合法节点列表，否则忽略（旧实现会在启动时 KeyError）
    - alerts 逐条校验，坏项跳过并打印，其他自选股继续加载
    """
    if not isinstance(raw, dict):
        raise ValueError('配置顶层必须是 JSON 对象')

    config = dict(raw)                 # 保留未知字段（如前向兼容的扩展配置）
    interval = _finite_float(config.get('interval'))
    config['interval'] = int(interval) if interval is not None else 5
    config['interval'] = max(1, min(120, config['interval']))

    if config.get('source') not in VALID_SOURCES:
        config['source'] = 'auto'
    if config.get('theme') not in VALID_THEMES:
        config['theme'] = 'auto'
    if config.get('kline_size') not in VALID_KLINE_SIZES:
        config['kline_size'] = 'small'
    if not isinstance(config.get('tdx_host'), str):
        config['tdx_host'] = ''

    alpaca = config.get('alpaca')
    if not isinstance(alpaca, dict):
        alpaca = {}
    else:
        alpaca = dict(alpaca)
    alpaca['enabled'] = alpaca.get('enabled') is True
    config['alpaca'] = alpaca

    nodes = config.get('tdx_nodes')
    valid_nodes = []
    if isinstance(nodes, list):
        for node in nodes:
            if not isinstance(node, dict):
                continue
            host = node.get('host')
            if not isinstance(host, str) or not host.strip():
                continue
            priority = _finite_float(node.get('priority'))
            valid_nodes.append({
                'id': str(node.get('id') or host),
                'name': str(node.get('name') or host),
                'host': host.strip(),
                'priority': int(priority) if priority is not None else 99,
            })
    if valid_nodes:
        config['tdx_nodes'] = valid_nodes
    else:
        # 坏节点配置只丢弃这一段，绝不触发整份配置备份/重置
        config.pop('tdx_nodes', None)

    raw_alerts = config.get('alerts')
    if raw_alerts is None:
        raw_alerts = []
    if not isinstance(raw_alerts, list):
        print('[Config] alerts 不是数组，已重置为空列表')
        raw_alerts = []
    alerts = []
    for index, item in enumerate(raw_alerts, 1):
        normalized, error = normalize_alert_item(item)
        if normalized is None:
            print(f'[Config] 跳过第 {index} 条监控项: {error}')
            continue
        alerts.append(normalized)
    config['alerts'] = alerts
    return config


def _apply_tdx_config(config):
    """把 tdx_host / tdx_nodes 应用到数据层；空值恢复内置默认节点。"""
    configure_tdx_nodes(
        str(config.get('tdx_host') or '').strip(),
        config.get('tdx_nodes'),
    )


def load_config():
    # 打包后首次运行：exe 同级还没有配置文件，先把随包资源释放一份出来，
    # 否则用户打开就是空列表，还得自己一个个加
    if not os.path.exists(CONFIG_FILE):
        bundled = os.path.join(_resource_dir(), 'scripts', 'watchlist_config.json')
        if os.path.exists(bundled):
            try:
                with open(bundled, encoding='utf-8-sig') as src:
                    data = json.load(src)
                with open(CONFIG_FILE, 'w', encoding='utf-8-sig') as dst:
                    json.dump(data, dst, ensure_ascii=False, indent=2)
                print(f'[Config] 已释放默认配置到 {CONFIG_FILE}')
            except Exception as e:
                print(f'[Config] 释放默认配置失败: {e}')

    try:
        with open(CONFIG_FILE, encoding='utf-8-sig') as f:
            raw_config = json.load(f)
        config = normalize_config(raw_config)
        # 旧版明文凭证 → DPAPI 密文迁移（幂等；有变更才落盘一次）
        try:
            if secret_store.migrate_config(config):
                save_config(config)
        except Exception as e:
            print(f'[Config] 凭证迁移失败(不影响启动): {e}')
        _apply_tdx_config(config)
        return config
    except Exception as e:
        print(f'Error loading config: {e}')
        # 损坏配置先改名留证再回退默认值：否则随后任何一次保存（含美股自动补名）
        # 都会把空 alerts 覆写上去，自选股整份不可恢复
        try:
            backup = CONFIG_FILE + '.broken-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
            os.replace(CONFIG_FILE, backup)
            print(f'[Config] 损坏配置已备份到 {backup}，可手工修复后重启')
        except OSError as rename_err:
            print(f'[Config] 备份损坏配置失败: {rename_err}')
        return {'interval': 5, 'source': 'auto', 'alerts': [], 'theme': 'auto'}


def save_config(config):
    """原子写：先写同目录临时文件再替换，避免进程在写入中途被杀留下半截 JSON。

    落盘前统一过 schema，防止调用方（含自动补名等旁路）把非法结构写回去。
    """
    try:
        config = normalize_config(config)
    except Exception as e:
        print(f'Error validating config: {e}')
        return False
    tmp = CONFIG_FILE + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8-sig') as f:
            json.dump(config, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CONFIG_FILE)
        return True
    except Exception as e:
        print(f'Error saving config: {e}')
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


# K 线预取并发上限：免费接口对同一 IP 有频率限制，4 路足够覆盖几十只自选股；
# 使用全局守护线程池，批次超时后释放旗标，卡死任务不会叠加线程或阻止退出。
KLINE_FETCH_WORKERS = 4
KLINE_FETCH_TIMEOUT = 20
_kline_queue = queue.Queue(maxsize=KLINE_FETCH_WORKERS * 4)
_kline_workers_started = False
_kline_workers_lock = threading.Lock()


def _kline_worker():
    while True:
        owner, fetch_one, task, label, cancelled, finish_one = _kline_queue.get()
        try:
            if cancelled.is_set():
                continue
            try:
                cache_key, klines = fetch_one(*task)
                if klines and not cancelled.is_set():
                    owner._kline_put(cache_key, klines)
            except Exception as e:
                print(f'[Kline {label}] {task} failed: {e}')
        finally:
            finish_one()
            _kline_queue.task_done()


def _ensure_kline_workers():
    global _kline_workers_started
    with _kline_workers_lock:
        if _kline_workers_started:
            return
        for i in range(KLINE_FETCH_WORKERS):
            threading.Thread(target=_kline_worker, daemon=True,
                             name=f'kline-worker-{i}').start()
        _kline_workers_started = True


def _normalize_quote_ts(value):
    """把行情时间戳归一为合法的 Unix 秒；0/负数/毫秒/越界/非数字返回 None。

    上游时间戳脏值时若直接交给 datetime.fromtimestamp()，Windows 上会抛
    OSError/ValueError 并打死取数线程；这里统一收口成「无时间戳」。
    """
    ts = _finite_float(value)
    if ts is None or ts <= 0:
        return None
    if ts > 100_000_000_000:          # 毫秒时间戳
        ts /= 1000
    if not (0 < ts < 10_000_000_000):
        return None
    return ts


def _format_quote_update(quote_ts, fallback):
    """行情事件时间 → 本地 HH:MM:SS；时间戳缺失/越界时退回 fallback。"""
    ts = _normalize_quote_ts(quote_ts)
    if ts is None:
        return fallback
    try:
        return datetime.datetime.fromtimestamp(ts).strftime('%H:%M:%S')
    except (OSError, OverflowError, ValueError):
        return fallback


# ============================================================
# 后台数据拉取线程
# ============================================================
class QuoteWorker(QThread):
    quote_updated = Signal(dict)
    alert_triggered = Signal(dict)
    status_changed = Signal(str)
    batch_done = Signal(str)              # 每轮结束（用于测试/心跳）
    batch_updated = Signal(str, int)      # 仅本轮拿到有效行情时发出（时间戳 + 条数）
    source_health_changed = Signal(dict)

    def __init__(self, config):
        super().__init__()
        self.config = config
        self.running = False
        self._lock = threading.Lock()
        # 一次性预警：集合里是「已经提醒过且条件仍在持续」的条件键。
        # 条件解除后移除，下次再满足会重新提醒；不再使用 60 秒冷却。
        self.alert_latches = set()
        self.kline_cache = {}       # {code: (timestamp, klines)} 1分钟; {code_daily/weekly: ...} 日K/周K
        self._kline_lock = threading.Lock()  # 保护 kline_cache 跨线程读写
        self._kline_fetching = False
        self._us_kline_fetching = False   # 美股 1 分钟 K 线预取标志（与 A 股互不阻塞）
        self._kline_period_fetching = False
        self._first_loop = True     # 首次循环标记（启动时无论是否交易时间都请求一次，避免空白）
        self._degraded = False
        self._last_status = None      # 已发出的状态点档位，避免每轮重复 emit
        self.fatal_error = False

    def update_config(self, config):
        with self._lock:
            self.config = config
            # 条件可能已改写：旧锁存不能继续压制新条件
            self.alert_latches.clear()

    def _kline_get(self, key):
        """线程安全地读 K 线缓存（返回 (timestamp, klines) 或 None）；命中即刷新 LRU"""
        with self._kline_lock:
            entry = self.kline_cache.get(key)
            if entry is not None:
                self.kline_cache.pop(key, None)
                self.kline_cache[key] = entry
            return entry

    def _kline_put(self, key, klines):
        """线程安全地写 K 线缓存；LRU 上限 600 条，淘汰最久未访问的键（O(1)）"""
        with self._kline_lock:
            self.kline_cache.pop(key, None)       # 重新插入 → 移到末尾（最近使用）
            self.kline_cache[key] = (time.time(), klines)
            while len(self.kline_cache) > 600:
                self.kline_cache.pop(next(iter(self.kline_cache)))

    def stop(self):
        self.running = False

    def run(self):
        """QThread 入口：任何一轮取数抛出的异常都不能让线程静默死掉。

        原实现里 run() 整段没有兜底，异常会让线程直接终止，而 'stopped' 也发不出去
        —— 状态点保持绿色、时间标签停走，用户以为一切正常（本项目最难查的那类故障）。
        """
        self.running = True
        self._last_status = 'running'
        self.status_changed.emit('running')
        fatal_streak = 0
        try:
            while self.running:
                loop_started = time.time()
                try:
                    self._run_loop()
                    break                       # stop() 置位后的正常退出
                except Exception as e:
                    # 能撑过 2 分钟说明是偶发，重新计数；连续快速失败才是真坏了
                    fatal_streak = 1 if time.time() - loop_started > 120 else fatal_streak + 1
                    print(f'[Worker] 取数循环异常（第 {fatal_streak} 次）: {e}')
                    if fatal_streak >= 3:
                        break
                    time.sleep(1)
        finally:
            self.running = False
            self.fatal_error = fatal_streak >= 3
            self.status_changed.emit('error' if self.fatal_error else 'stopped')
            try:
                close_tdx_client()
            except Exception:
                pass

    def _run_loop(self):
        consecutive_errors = 0
        max_errors = 10

        while self.running:
            with self._lock:
                config = self.config
            interval = max(config.get('interval', 5), 1)
            source = config.get('source', 'auto')
            alerts = config.get('alerts', [])
            loop_success = False
            fresh_count = 0
            latest_quote_ts = 0.0
            now_str = datetime.datetime.now().strftime('%H:%M:%S')
            is_first_loop = self._first_loop
            a_trading_time = is_a_share_trading_time()

            # 批量获取行情（按数据源分组，减少请求次数）
            fetch_start = time.time()
            # 「启用美股」关掉后彻底不碰美股（REST 也不发）：原先只是停 WS，
            # 快照与日K 预取照旧打 Alpaca，既耗配额又和界面开关的语义不符
            us_enabled = bool((config.get('alpaca') or {}).get('enabled'))
            valid_codes = [item.get('code', '') for item in alerts
                           if item.get('code')
                           and (us_enabled or not is_us_symbol(item.get('code')))]

            # 按市场分流：非美股走 A 股八路轮询，美股走 Alpaca（WS 缓存优先，REST 兜底）
            # 美股按归一化代码请求（大写、剥掉 us 前缀），结果再映射回配置里的原样代码：
            # 否则手改/旧版配置的 'aapl'、'usAAPL' 永远查不到键，卡片会一直显示 '--'
            a_codes = [c for c in valid_codes if not is_us_symbol(c)]
            us_key = {}
            for c in valid_codes:
                us_sym = normalize_us_symbol(c)
                if us_sym:
                    us_key.setdefault(us_sym, c)
            us_codes = list(us_key.values())
            us_data_window = bool(
                us_key and alpaca_history.has_credentials()
                and alpaca_history.in_us_data_window())
            a_active = bool(a_codes and a_trading_time)
            a_fresh_success = False
            us_fresh_success = False

            results = {}
            # A股交易时间外不刷新行情（首次启动除外，避免空白）
            if a_codes and (is_first_loop or a_trading_time):
                results.update(get_quotes_batch(a_codes, source))
            if us_key:
                # 美股每轮都取：交易时段读 WS 内存缓存（零网络开销），
                # 休市时段走 REST，REST 内部有 60s TTL 节流，不会浪费免费版配额
                try:
                    got = alpaca_stream.get_quotes_batch(list(us_key))
                    results.update({us_key[k]: v for k, v in got.items() if k in us_key})
                except Exception as e:
                    print(f'[Alpaca] 美股取数异常: {e}')
            self._first_loop = False

            # 串行处理结果
            for item in alerts:
                if not self.running:
                    break
                code = item.get('code', '')
                target = item.get('target')
                direction = item.get('dir', 'below')
                target_pct = item.get('target_pct')
                pct_dir = item.get('pct_dir', 'below')
                name = item.get('name') or code
                position = item.get('position', '')
                note = item.get('note', '')

                q = results.get(code)
                if q is None:
                    continue
                price = _finite_float(q.get('price'))
                if price is None or price <= 0:
                    continue

                is_us = is_us_symbol(code)
                # 非交易时段只展示；盘中还要拒绝上游明确标旧或时间戳过期的行情。
                market_live = us_data_window if is_us else a_trading_time
                stale = not market_live or quote_is_stale(
                    q, max_age=alpaca_history.SNAPSHOT_QUOTE_MAX_AGE if is_us else 90)
                quote_ts = _normalize_quote_ts(q.get('quote_ts'))
                quote_update = _format_quote_update(quote_ts, now_str)
                if not stale:
                    if is_us:
                        us_fresh_success = True
                    else:
                        a_fresh_success = True
                    fresh_count += 1
                    latest_quote_ts = max(latest_quote_ts, quote_ts or time.time())
                else:
                    # 休市/陈旧行情不参与预警，并解除锁存，下一交易时段可重新提醒。
                    for side in ('below', 'above'):
                        self.alert_latches.discard((code, 'price', side))
                        self.alert_latches.discard((code, 'pct', side))

                payload = {
                    'name': name,
                    'code': code,
                    'price': price,
                    'change_pct': _finite_float(q.get('change_pct')),
                    'yest_close': _finite_float(q.get('yest_close')),
                    'target': target,
                    'direction': direction,
                    'target_pct': target_pct,
                    'pct_dir': pct_dir,
                    'position': position,
                    'note': note,
                    'last_update': quote_update,
                    'stale': stale,
                }
                self.quote_updated.emit(payload)

                if stale:
                    continue

                if target is not None:
                    # 先更新两侧锁存，再按实际触发方向提醒；both 时跌破/涨破互不压制。
                    below_hit = direction in ('below', 'both') and price <= target
                    above_hit = direction in ('above', 'both') and price >= target
                    if self._latch_once((code, 'price', 'below'), below_hit) and below_hit:
                        self.alert_triggered.emit({
                            'time': now_str,
                            'message': self._format_price_alert(name, code, price, target, 'below'),
                            'code': code, 'name': name,
                            'price': price, 'target': target,
                            'direction': 'below',
                        })
                    if self._latch_once((code, 'price', 'above'), above_hit) and above_hit:
                        self.alert_triggered.emit({
                            'time': now_str,
                            'message': self._format_price_alert(name, code, price, target, 'above'),
                            'code': code, 'name': name,
                            'price': price, 'target': target,
                            'direction': 'above',
                        })

                if target_pct is not None:
                    change_pct = _finite_float(q.get('change_pct'))
                    if change_pct is not None:
                        hit, hit_dir = self._pct_hit(change_pct, target_pct, pct_dir)
                        active_below = hit and hit_dir == '跌'
                        active_above = hit and hit_dir == '涨'
                        if self._latch_once((code, 'pct', 'below'), active_below) and active_below:
                            self.alert_triggered.emit({
                                'time': now_str,
                                'message': self._format_pct_alert(
                                    name, code, price, change_pct, target_pct, 'below'),
                                'code': code, 'name': name,
                                'price': price, 'target': target_pct,
                                'direction': 'below',
                            })
                        if self._latch_once((code, 'pct', 'above'), active_above) and active_above:
                            self.alert_triggered.emit({
                                'time': now_str,
                                'message': self._format_pct_alert(
                                    name, code, price, change_pct, target_pct, 'above'),
                                'code': code, 'name': name,
                                'price': price, 'target': target_pct,
                                'direction': 'above',
                            })

            # 每个活跃市场单独判定；混合监控时不能用美股成功掩盖 A 股失败。
            market_idle = not a_active and not us_data_window
            loop_success = market_idle or (
                (not a_active or a_fresh_success)
                and (not us_data_window or us_fresh_success)
            )
            if loop_success:
                consecutive_errors = 0
                if self._degraded:
                    # 恢复后状态点必须回到绿色，不能永远停在红点
                    self._degraded = False
            else:
                consecutive_errors += 1
                if consecutive_errors >= max_errors:
                    self._degraded = True
                    try:
                        close_tdx_client()
                    except Exception:
                        pass
                    consecutive_errors = 0

            # 状态点三态：故障红、休市灰、正常绿。休市单列出来是因为它和
            # 「数据卡住不更新」在界面上长得一模一样，用户分不出来。
            status = 'error' if self._degraded else ('closed' if market_idle else 'running')
            if status != self._last_status:
                self._last_status = status
                self.status_changed.emit(status)

            self.batch_done.emit(now_str)
            if fresh_count:
                latest_update = _format_quote_update(latest_quote_ts, now_str)
                self.batch_updated.emit(latest_update, fresh_count)
            try:
                self.source_health_changed.emit(get_source_health())
            except Exception as e:
                print(f'[SourceHealth] {e}')

            # A-share kline async prefetch (every 30s, non-blocking)
            # 非交易时间跳过1分钟K线刷新（首次启动除外，避免空白）
            if not self._kline_fetching and (is_first_loop or is_a_share_trading_time()):
                self._kline_fetching = True
                codes_to_fetch = []
                now_ts = time.time()
                for c in a_codes:  # 仅 A 股（美股走下方独立预取，门控不同）
                    last_ts = (self._kline_get(c) or (0, []))[0]
                    if now_ts - last_ts > 30:
                        codes_to_fetch.append(c)
                if codes_to_fetch:
                    t = threading.Thread(target=self._fetch_a_share_klines, args=(codes_to_fetch,), daemon=True)
                    t.start()
                else:
                    self._kline_fetching = False

            # 美股1分钟K线异步预取（Alpaca 数据窗口 ET 04:00-20:00 + 夜盘 20:00-04:00
            # 内每 30s 刷新；休市时数据不变，不重复拉取，悬浮图直接用既有缓存）
            if us_codes and not self._us_kline_fetching \
                    and (is_first_loop or alpaca_history.in_us_data_window()):
                codes_to_fetch = []
                now_ts = time.time()
                for c in us_codes:
                    last_ts = (self._kline_get(c) or (0, []))[0]
                    if now_ts - last_ts > 30:
                        codes_to_fetch.append(c)
                if codes_to_fetch:
                    self._us_kline_fetching = True
                    t = threading.Thread(target=self._fetch_us_klines, args=(codes_to_fetch,), daemon=True)
                    t.start()

            # 日K/周K 异步预加载（启动时全刷；之后距上次预加载 > 60min 即刷新）
            # 不再以「是否交易时间」为硬性门控：交易时间内按此门控正常刷新，
            # 非交易时间若距上次预加载已超 60min 也会刷新，避免长期挂机却一直显示旧 K 线
            if not self._kline_period_fetching:
                period_pairs = []
                now_ts = time.time()
                for c in valid_codes:          # 已按「启用美股」过滤，关掉的不再预取
                    for period in ('daily', 'weekly'):
                        cache_key = f'{c}_{period}'
                        last_ts = (self._kline_get(cache_key) or (0, []))[0]
                        if is_first_loop or now_ts - last_ts > 3600:  # 首轮或距上次预加载 > 60min
                            period_pairs.append((c, period))
                if period_pairs:
                    self._kline_period_fetching = True
                    t = threading.Thread(target=self._fetch_kline_period, args=(period_pairs,), daemon=True)
                    t.start()

            # 等待下一轮（减去本轮获取耗时，保证实际刷新频率）
            fetch_duration = max(0, time.time() - fetch_start)
            sleep_time = max(0.5, interval - fetch_duration)
            slept = 0
            while slept < sleep_time and self.running:
                time.sleep(0.1)
                slept += 0.1

    def _run_kline_batch(self, tasks, fetch_one, label):
        """全局有界队列预取；超时放弃本批结果，后续批次仍可继续。"""
        if not tasks:
            return
        _ensure_kline_workers()
        cancelled = threading.Event()
        done = threading.Event()
        remaining = [len(tasks)]
        counter_lock = threading.Lock()

        def finish_one():
            with counter_lock:
                remaining[0] -= 1
                if remaining[0] == 0:
                    done.set()

        deadline = time.monotonic() + KLINE_FETCH_TIMEOUT
        for task in tasks:
            item = (self, fetch_one, task, label, cancelled, finish_one)
            try:
                _kline_queue.put_nowait(item)
                continue
            except queue.Full:
                pass
            remaining_time = deadline - time.monotonic()
            if remaining_time <= 0:
                cancelled.set()
                print(f'[Kline {label}] 预取队列已满，放弃本批')
                return
            try:
                _kline_queue.put(item, timeout=remaining_time)
            except queue.Full:
                cancelled.set()
                print(f'[Kline {label}] 预取队列已满，放弃本批')
                return
        if not done.wait(max(0, deadline - time.monotonic())):
            cancelled.set()
            print(f'[Kline {label}] 预取超过 {KLINE_FETCH_TIMEOUT}s，放弃本批剩余结果')

    def _fetch_a_share_klines(self, codes):
        """后台线程: 获取A股1分钟K线并缓存（并发上限 4）"""
        try:
            self._run_kline_batch(
                [(code,) for code in codes],
                lambda code: (
                    code,
                    # 分时全天化：拉当天全部1分钟K线（A股240根+缓冲），
                    # latest_day_only 按最后一根日期过滤出同一交易日，
                    # 得到"开盘至当前"的完整数据，而不是只看最近60根
                    get_kline_1min(code, 300, latest_day_only=True),
                ),
                'A股分时',
            )
        finally:
            self._kline_fetching = False

    def _fetch_us_klines(self, codes):
        """后台线程: 获取美股1分钟K线并缓存（Alpaca REST，feed=iex，并发上限 4）"""
        try:
            self._run_kline_batch(
                [(code,) for code in codes],
                lambda code: (
                    code,
                    # 缓存键用配置里的原样代码（卡片按它取），请求用归一化后的代码；
                    # 取 1000 根（Alpaca 上限）覆盖完整日盘/夜盘时段，由 get_kline 按交易日裁剪
                    alpaca_history.get_kline(
                        normalize_us_symbol(code) or code, '1min', 1000),
                ),
                '美股分时',
            )
        finally:
            self._us_kline_fetching = False

    def _fetch_kline_period(self, code_period_pairs):
        """后台线程: 获取日K/周K并缓存（启动时+每小时刷新），按市场分流"""
        from price_alert import get_kline

        def fetch_one(code, period):
            # 美股走 Alpaca，A股走东方财富/腾讯；日K预取顺带更新美股昨收缓存
            if is_us_symbol(code):
                klines = alpaca_history.get_kline(code, period, 60)
            else:
                klines = get_kline(code, period, 60)
            return f'{code}_{period}', klines

        try:
            self._run_kline_batch(code_period_pairs, fetch_one, '日周K')
        finally:
            self._kline_period_fetching = False

    def _latch_once(self, key, active):
        """返回本次是否应提醒：同一条件持续为真只提醒一次，解除后可再次提醒。"""
        if active:
            if key in self.alert_latches:
                return False
            self.alert_latches.add(key)
            return True
        self.alert_latches.discard(key)
        return False

    def _pct_hit(self, change_pct, target_pct, pct_dir):
        """涨跌幅判定，返回 (是否命中, 实际方向中文)。"""
        hit, direction = check_pct_alert(change_pct, target_pct, pct_dir)
        return (hit, direction) if hit else (False, '')

    def _format_price_alert(self, name, code, price, target, direction):
        label = DIR_LABELS.get(direction, '触发')
        return (f'{name} {label} {format_price(code, target)} | '
                f'当前: {format_price(code, price)}')

    def _format_pct_alert(self, name, code, price, change_pct, target_pct, direction):
        label = '跌' if direction == 'below' else '涨'
        return (f'{name} {label}幅 {abs(change_pct):.2f}% '
                f'达到 {abs(target_pct)}% | 当前: {format_price(code, price)}')


# ============================================================
# 异步股票代码查询线程（避免网络请求阻塞UI）
# ============================================================
def _search_candidates_by_name(text):
    """按名称/拼音反查候选：A 股走腾讯 smartbox，美股走 Alpaca assets（未启用时为空）"""
    candidates = []
    try:
        candidates.extend(search_stocks_by_name(text))
    except Exception:
        pass
    try:
        candidates.extend(alpaca_history.search_symbols_by_name(text))
    except Exception:
        pass
    return candidates


# 仍在运行的解析线程：模块级持有引用直到 finished（对话框关闭后线程还能安全收尾，
# 既不会访问已销毁的控件，也不会因 QThread 运行中被 GC 而 abort）
_live_resolve_threads = []
_live_resolve_lock = threading.Lock()


def _track_resolve_thread(th):
    with _live_resolve_lock:
        _live_resolve_threads.append(th)
    th.finished.connect(lambda t=th: _untrack_resolve_thread(t))


def _untrack_resolve_thread(th):
    with _live_resolve_lock:
        try:
            _live_resolve_threads.remove(th)
        except ValueError:
            pass


def _wait_live_resolve_threads(timeout=1.0):
    deadline = time.monotonic() + max(0.0, timeout)
    with _live_resolve_lock:
        pending = list(_live_resolve_threads)
    for th in pending:
        remaining_ms = int(max(0.0, deadline - time.monotonic()) * 1000)
        try:
            th.wait(max(1, remaining_ms))
        except RuntimeError:
            pass


def _bump_resolve_generation(dialog, request_key):
    """使该单元格在途的解析请求全部失效，并取消仍在防抖等待的线程。"""
    generations = dialog._resolve_generations
    generations[request_key] = generations.get(request_key, 0) + 1
    latest_map = getattr(dialog, '_resolve_latest', None)
    if isinstance(latest_map, dict):
        latest = latest_map.pop(request_key, None)
        if latest is not None and hasattr(latest, 'cancel'):
            latest.cancel()


class _StockResolveThread(QThread):
    """在后台线程查询股票代码，避免阻塞UI事件循环

    debounce > 0 时线程启动后先等待一小段时间：期间同一单元格再次编辑会调用
    cancel() 立即唤醒并放弃本次查询，避免每次编辑都发一次网络请求。
    """
    finished_resolve = Signal(list)  # 传递候选列表 [(code, name), ...]

    def __init__(self, input_text, debounce=0.0):
        super().__init__()
        self.input_text = input_text
        self._debounce = max(0.0, float(debounce or 0.0))
        self._cancelled = threading.Event()

    def cancel(self):
        self._cancelled.set()

    def run(self):
        candidates = []
        if self._debounce > 0 and self._cancelled.wait(self._debounce):
            self.finished_resolve.emit([])
            return
        if self._cancelled.is_set():
            self.finished_resolve.emit([])
            return
        try:
            from price_alert import get_quote_tencent
            text = self.input_text.strip()
            lower_text = text.lower()

            # 美股代码（含 usAAPL 写法）：名称从 Alpaca assets 接口解析，失败留空由用户自填
            us_sym = normalize_us_symbol(text)
            if us_sym:
                name = ''
                try:
                    name = alpaca_history.get_symbol_name(us_sym)
                except Exception:
                    name = ''
                candidates = [(us_sym, name)]

            # 已带前缀：沪深代码（含大写/s_ 写法）归一后照常解析名称
            elif normalize_a_share_code(text):
                canonical = normalize_a_share_code(text)
                try:
                    q = get_quote_tencent(canonical)
                    name = q.get('name', '')
                    price = q.get('price')
                    if name and name != canonical and price and price > 0:
                        candidates = [(canonical, name)]
                    else:
                        candidates = [(canonical, '')]
                except Exception:
                    candidates = [(canonical, '')]

            # 北交所/港股暂不支持：不再生成会被数据层静默丢弃的候选
            elif is_bj_code(text) or lower_text.startswith('hk'):
                candidates = []

            # 6位数字: sh 和 sz 两边都查
            elif text.isdigit() and len(text) == 6:
                for prefix in ['sh', 'sz']:
                    full_code = prefix + text
                    try:
                        q = get_quote_tencent(full_code)
                        name = q.get('name', '')
                        price = q.get('price')
                        if name and name != full_code and price and price > 0:
                            candidates.append((full_code, name))
                    except Exception:
                        continue
                if not candidates:
                    candidates = [('sh' + text, '')]

            # 其余输入（中文名/拼音/英文名）按名称反查代码，多候选同样弹窗选择
            else:
                candidates = _search_candidates_by_name(text)

        except Exception as e:
            import traceback
            print(f'[StockResolveThread] error: {e}\n{traceback.format_exc()}')

        self.finished_resolve.emit(candidates)


# ============================================================
# Alpaca 凭证弹窗（勾选「启用美股」时才出现，设置页不显示账号信息）
# ============================================================
class AlpacaCredsDialog(QDialog):
    """Alpaca API Key/Secret 输入弹窗

    - 预填本地已存凭证（解密回填；Secret 密文回显下看不到内容，直接点确定即沿用旧凭证）
    - 确定 → accept，调用方把凭证加密写进内存配置（随「保存」落盘）
    - 取消 → reject，调用方回滚勾选状态
    """

    def __init__(self, parent=None, api_key='', secret=''):
        super().__init__(parent)
        self.setWindowTitle('Alpaca 凭证')
        self.setMinimumWidth(400)

        layout = QVBoxLayout(self)
        storage_tip = (
            '凭证经 Windows DPAPI 加密后仅保存在本机配置文件，不会明文落盘。'
            if sys.platform == 'win32'
            else '当前平台不支持安全凭证持久化；请使用 Windows，凭证不会保存到配置文件。'
        )
        tip = QLabel(
            '输入 Alpaca API Key / Secret（免费版即可，paper 账户）。\n' + storage_tip
        )
        tip.setWordWrap(True)
        layout.addWidget(tip)

        form = QFormLayout()
        self.key_edit = QLineEdit(api_key)
        self.key_edit.setPlaceholderText('Alpaca API Key ID')
        form.addRow('API Key:', self.key_edit)
        self.secret_edit = QLineEdit(secret)
        self.secret_edit.setEchoMode(QLineEdit.Password)
        self.secret_edit.setPlaceholderText('Alpaca Secret Key')
        form.addRow('Secret:', self.secret_edit)
        layout.addLayout(form)

        btns = QHBoxLayout()
        btns.addStretch(1)
        ok_btn = QPushButton('确定')
        ok_btn.clicked.connect(self.accept)
        cancel_btn = QPushButton('取消')
        cancel_btn.clicked.connect(self.reject)
        btns.addWidget(ok_btn)
        btns.addWidget(cancel_btn)
        layout.addLayout(btns)

    def get_creds(self):
        """返回 (api_key, secret) 的去空格输入值"""
        return self.key_edit.text().strip(), self.secret_edit.text().strip()


# ============================================================
# 设置对话框（增删改监控股票）
# ============================================================
class _NumericColumnDelegate(QStyledItemDelegate):
    """目标价 / 目标% 两列的编辑器只收数字，非法字符在输入时就被挡掉。

    保存时的逐行校验仍然保留，它才是最终判定：空单元格表示「不设这条预警」，
    而「目标价必须 > 0」「目标% 不能为 0」这类跨字段规则 validator 表达不了。
    显式钉成 C locale，否则部分区域设置下小数点会被判成非法输入。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.validator = QDoubleValidator(0.0, 1000000.0, 3)
        self.validator.setNotation(QDoubleValidator.StandardNotation)
        self.validator.setLocale(QLocale.c())

    def createEditor(self, parent, option, index):
        editor = super().createEditor(parent, option, index)
        editor.setValidator(self.validator)
        return editor


class SettingsDialog(QDialog):
    config_changed = Signal(dict)

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = json.loads(json.dumps(config))
        self._block_signals = False  # 防止信号循环
        self._closed = False         # 对话框已关闭：回调不再触碰控件
        self._resolve_thread = None  # 最近一次异步查询线程引用
        self._resolve_generations = {}
        self._resolve_latest = {}    # {request_key: 最新线程}，用于防抖取消
        self._resolve_threads = []
        self._build_ui()
        self._load_table()
        # 监听代码单元格变化，自动解析名称
        self.table.cellChanged.connect(self._on_code_changed)

    def _build_ui(self):
        self.setWindowTitle('监控设置')
        self.setMinimumSize(720, 520)
        self.setStyleSheet(
            f'QDialog {{ background: {get_color("bg")}; color: {get_color("text")}; }}'
            f'QLabel {{ color: {get_color("text")}; font-size: 12px; }}'
            f'QLineEdit, QComboBox, QSpinBox {{'
            f'  background: {get_color("bg_light")}; color: {get_color("text")};'
            f'  border: 1px solid {get_color("border")}; border-radius: 4px;'
            f'  padding: 4px 6px; font-size: 12px;'
            f'}}'
            f'QLineEdit:focus, QComboBox:focus {{ border-color: {COLOR_DOWN}; }}'
            f'QComboBox QAbstractItemView {{'
            f'  background: {get_color("bg_light")}; color: {get_color("text")};'
            f'  border: 1px solid {get_color("border")};'
            f'  selection-background-color: {get_color("border")}; selection-color: {get_color("text")};'
            f'  outline: none; padding: 2px; font-size: 12px;'
            f'}}'
            f'QComboBox::drop-down {{ border: none; width: 20px; }}'
            f'QComboBox::down-arrow {{ image: none; border-left: 4px solid transparent;'
            f'  border-right: 4px solid transparent; border-top: 5px solid {get_color("text_dim")}; }}'
            f'QSpinBox::up-button, QSpinBox::down-button {{'
            f'  background: {get_color("bg_light")}; border: none; width: 16px; }}'
            f'QSpinBox::up-arrow {{ border-left: 3px solid transparent;'
            f'  border-right: 3px solid transparent; border-bottom: 4px solid {get_color("text_dim")}; }}'
            f'QSpinBox::down-arrow {{ border-left: 3px solid transparent;'
            f'  border-right: 3px solid transparent; border-top: 4px solid {get_color("text_dim")}; }}'
        )

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        # 全局设置
        top_box = QGroupBox('全局设置')
        top_box.setStyleSheet(
            f'QGroupBox {{ color: {get_color("text")}; border: 1px solid {get_color("border")};'
            f'  border-radius: 6px; margin-top: 10px; padding-top: 14px;'
            f'  font-weight: 600; font-size: 12px;'
            f'}}'
            f'QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 5px; }}'
        )
        top_form = QFormLayout(top_box)
        top_form.setSpacing(8)

        self.interval_spin = QSpinBox()
        self.interval_spin.setRange(1, 120)
        self.interval_spin.setValue(self.config.get('interval', 5))
        self.interval_spin.setSuffix(' 秒')
        top_form.addRow('刷新间隔:', self.interval_spin)

        self.kline_size_combo = QComboBox()
        self.kline_size_combo.addItems(['small', 'medium', 'large'])
        self.kline_size_combo.setCurrentText(self.config.get('kline_size', 'small'))
        top_form.addRow('K线图大小:', self.kline_size_combo)

        self.source_combo = QComboBox()
        self.source_combo.addItems(['auto', 'tencent', 'tdx'])
        self.source_combo.setCurrentText(self.config.get('source', 'auto'))
        top_form.addRow('数据源:', self.source_combo)

        self.theme_combo = QComboBox()
        self.theme_combo.addItems(['auto', 'dark', 'light'])
        self.theme_combo.setCurrentText(self.config.get('theme', 'auto'))
        top_form.addRow('主题:', self.theme_combo)
        self.tdx_host_edit = QLineEdit()
        self.tdx_host_edit.setText(self.config.get('tdx_host', ''))
        self.tdx_host_edit.setPlaceholderText('留空使用默认节点')
        top_form.addRow('TDX服务器:', self.tdx_host_edit)

        # Alpaca（美股）配置区：设置页不显示任何账号信息；
        # 勾选启用时才弹窗输入凭证（DPAPI 加密存本地），取消勾选不清除已存凭证。
        # 注意：必须先 setChecked 再连 toggled，否则已启用状态下每次打开设置都会弹窗
        alc_cfg = self.config.get('alpaca')
        if not isinstance(alc_cfg, dict):
            alc_cfg = {}
        self.us_enable_check = QCheckBox('启用美股（夜盘实时 WS + REST 历史K线）')
        self.us_enable_check.setChecked(bool(alc_cfg.get('enabled')))
        self.us_enable_check.toggled.connect(self._on_us_enable_toggled)
        top_form.addRow('美股:', self.us_enable_check)
        self.alpaca_proxy_edit = QLineEdit(str(alc_cfg.get('proxy') or ''))
        self.alpaca_proxy_edit.setPlaceholderText('127.0.0.1:7890（留空默认；direct 直连）')
        top_form.addRow('美股代理:', self.alpaca_proxy_edit)
        layout.addWidget(top_box)

        # 表格
        table_label = QLabel('监控列表（双击编辑；填代码联想名称，代码为空时填名称联想代码）')
        table_label.setStyleSheet('font-weight: 600; font-size: 12px; margin-top: 4px;')
        layout.addWidget(table_label)

        self.table = QTableWidget()
        self.table.setColumnCount(9)
        self.table.setHorizontalHeaderLabels(
            ['代码', '名称', '目标价', '方向', '目标%', '%方向', '仓位', '备注', '操作']
        )
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(8, QHeaderView.Fixed)
        self.table.setColumnWidth(8, 60)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.DoubleClicked | QTableWidget.SelectedClicked)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        # 2=目标价 4=目标%：输入层只收数字（保存时的逐行校验仍是最终判定）
        self._numeric_delegate = _NumericColumnDelegate(self.table)
        self.table.setItemDelegateForColumn(2, self._numeric_delegate)
        self.table.setItemDelegateForColumn(4, self._numeric_delegate)
        self.table.setStyleSheet(
            f'QTableWidget {{ gridline-color: {get_color("border")};'
            f'  background: {get_color("bg")}; alternate-background-color: {get_color("bg_light")};'
            f'  border: 1px solid {get_color("border")}; border-radius: 6px;'
            f'}}'
            f'QTableWidget::item {{ padding: 4px; }}'
            f'QHeaderView::section {{'
            f'  background: {get_color("bg_light")}; color: {get_color("text")};'
            f'  padding: 4px; border: none; border-right: 1px solid {get_color("border")};'
            f'  font-weight: 600;'
            f'}}'
        )
        self.table.setAlternatingRowColors(True)
        layout.addWidget(self.table, 1)

        btn_add_row = QPushButton('+ 新增')
        btn_add_row.setCursor(Qt.PointingHandCursor)
        btn_add_row.setStyleSheet(
            f'QPushButton {{ background: {COLOR_DOWN}; color: white; border: none;'
            f'  padding: 6px 16px; border-radius: 4px; font-size: 12px; font-weight: 600;'
            f'}}'
            f'QPushButton:hover {{ opacity: 0.85; }}'
        )
        btn_add_row.clicked.connect(self._add_row)
        layout.addWidget(btn_add_row)

        bottom = QHBoxLayout()
        bottom.addStretch()

        btn_cancel = QPushButton('取消')
        btn_cancel.setCursor(Qt.PointingHandCursor)
        btn_cancel.setStyleSheet(
            f'QPushButton {{ background: {COLOR_FLAT}; color: white; border: none;'
            f'  padding: 6px 20px; border-radius: 4px; font-size: 12px;'
            f'}}'
            f'QPushButton:hover {{ opacity: 0.85; }}'
        )
        btn_cancel.clicked.connect(self.reject)

        btn_save = QPushButton('保存')
        btn_save.setCursor(Qt.PointingHandCursor)
        btn_save.setStyleSheet(
            f'QPushButton {{ background: {COLOR_DOWN}; color: white; border: none;'
            f'  padding: 6px 20px; border-radius: 4px; font-size: 12px; font-weight: 600;'
            f'}}'
            f'QPushButton:hover {{ opacity: 0.85; }}'
        )
        btn_save.clicked.connect(self._save_and_close)

        bottom.addWidget(btn_cancel)
        bottom.addWidget(btn_save)
        layout.addLayout(bottom)

    def _load_table(self):
        self._loading = True
        if isinstance(getattr(self, '_resolve_generations', None), dict):
            self._resolve_generations.clear()
        alerts = self.config.get('alerts', [])
        self.table.setRowCount(len(alerts))
        dir_items = ['below', 'above', 'both']
        dir_labels = [DIR_LABELS[v] for v in dir_items]
        pct_dir_items = ['below', 'above', 'both']
        pct_dir_labels = [PCT_DIR_LABELS[v] for v in pct_dir_items]
        pos_items = ['', '多仓', '空仓']

        for row, item in enumerate(alerts):
            self._set_cell(row, 0, item.get('code', ''))
            self._set_cell(row, 1, item.get('name', ''))
            target = item.get('target')
            self._set_cell(row, 2, str(target) if target is not None else '')
            self._set_combo_cell(row, 3, item.get('dir', 'below'), dir_items, dir_labels)
            target_pct = item.get('target_pct')
            self._set_cell(row, 4, str(target_pct) if target_pct is not None else '')
            self._set_combo_cell(row, 5, item.get('pct_dir', 'both'), pct_dir_items, pct_dir_labels)
            self._set_combo_cell(row, 6, item.get('position', ''), pos_items)
            self._set_cell(row, 7, item.get('note', ''))

            del_btn = QPushButton('✕')
            del_btn.setCursor(Qt.PointingHandCursor)
            del_btn.setFixedSize(28, 24)
            del_btn.setStyleSheet(
                f'QPushButton {{ background: transparent; color: {COLOR_ALERT};'
                f'  border: 1px solid {COLOR_ALERT}; border-radius: 3px; font-size: 12px;'
                f'}}'
                f'QPushButton:hover {{ background: {COLOR_ALERT}; color: white; }}'
            )
            del_btn.clicked.connect(lambda _=False, b=del_btn: self._delete_row(b))
            self.table.setCellWidget(row, 8, del_btn)
        self._loading = False

    def _set_cell(self, row, col, value):
        item = QTableWidgetItem(str(value))
        item.setTextAlignment(Qt.AlignCenter)
        item.setForeground(QColor(get_color('text')))
        self.table.setItem(row, col, item)

    def _set_combo_cell(self, row, col, value, items, labels=None):
        """设置下拉单元格，labels为中文显示映射"""
        combo = QComboBox()
        if labels:
            # 中文显示，英文存储
            for label_item, data_val in zip(labels, items, strict=False):
                combo.addItem(label_item, data_val)
            # 选中匹配的英文值
            idx = items.index(value) if value in items else 0
            combo.setCurrentIndex(idx)
        else:
            combo.addItems(items)
            combo.setCurrentText(value if value in items else items[0])
        combo.setStyleSheet(
            f'QComboBox {{ background: {get_color("bg_light")}; color: {get_color("text")};'
            f'  border: 1px solid {get_color("border")}; border-radius: 3px; padding: 2px 4px;'
            f'}}'
        )
        self.table.setCellWidget(row, col, combo)

    def _add_row(self):
        row = self.table.rowCount()
        self.table.insertRow(row)
        dir_items = ['below', 'above', 'both']
        dir_labels = [DIR_LABELS[v] for v in dir_items]
        pct_dir_items = ['below', 'above', 'both']
        pct_dir_labels = [PCT_DIR_LABELS[v] for v in pct_dir_items]
        pos_items = ['', '多仓', '空仓']

        self._set_cell(row, 0, '')
        self._set_cell(row, 1, '')
        self._set_cell(row, 2, '')
        self._set_combo_cell(row, 3, 'below', dir_items, dir_labels)
        self._set_cell(row, 4, '')
        self._set_combo_cell(row, 5, 'both', pct_dir_items, pct_dir_labels)
        self._set_combo_cell(row, 6, '', pos_items)
        self._set_cell(row, 7, '')

        del_btn = QPushButton('✕')
        del_btn.setCursor(Qt.PointingHandCursor)
        del_btn.setFixedSize(28, 24)
        del_btn.setStyleSheet(
            f'QPushButton {{ background: transparent; color: {COLOR_ALERT};'
            f'  border: 1px solid {COLOR_ALERT}; border-radius: 3px; font-size: 12px;'
            f'}}'
            f'QPushButton:hover {{ background: {COLOR_ALERT}; color: white; }}'
        )
        del_btn.clicked.connect(lambda _=False, b=del_btn: self._delete_row(b))
        self.table.setCellWidget(row, 8, del_btn)
        self.table.setCurrentCell(row, 0)

    def _delete_row(self, btn):
        """按按钮「当前」所在行删除。

        不能用创建时捕获的行号：removeRow 会把下方行整体上移，
        旧行号继续用就会删错行（保存即真丢自选股）。
        """
        for row in range(self.table.rowCount()):
            if self.table.cellWidget(row, 8) is btn:
                generations = getattr(self, '_resolve_generations', None)
                if isinstance(generations, dict):
                    for col in (0, 1):
                        item = self.table.item(row, col)
                        if item is not None:
                            generations.pop(id(item), None)
                self.table.removeRow(row)
                return

    def _on_code_changed(self, row, col):
        """代码列变化→解析名称；名称列输入（代码还为空）→反查代码"""
        if getattr(self, '_closed', False):
            return
        if self._block_signals or getattr(self, '_loading', False):
            return
        if col not in (0, 1):
            return

        item = self.table.item(row, col)
        if not item:
            return
        text = item.text().strip()
        if not text:
            code_item = item if col == 0 else self.table.item(row, 0)
            if code_item is not None:
                _bump_resolve_generation(self, id(code_item))
            return

        if col == 1:
            # 只在代码为空时反查（新增股票场景）；已有代码说明是手动改名称，不打扰
            code_item = self.table.item(row, 0)
            if code_item is None:
                return
            if code_item.text().strip():
                # 手动改名称时，使该行尚未返回的代码解析失效，避免旧结果覆盖新名称。
                _bump_resolve_generation(self, id(code_item))
                return
            target_item, name_item = code_item, item
        else:
            # 沪深代码（含大写/s_）统一归一再解析；北交所/港股不发起无意义请求。
            canonical = normalize_a_share_code(text)
            if canonical and canonical != text:
                self._block_signals = True
                item.setText(canonical)
                self._block_signals = False
                text = canonical
            if is_bj_code(text) or text.lower().startswith('hk'):
                return
            target_item, name_item = item, self.table.item(row, 1)

        # 回调必须绑定「发出信号的那个线程」：原先是从 self._resolve_thread 反查 item，
        # 旧线程已结束但排队中的回调会把候选写进新线程的行 —— 名称/代码错挂到别的股票。
        # 绑定后既不用 wait 阻塞界面，也不用担心误删引用（运行中的 QThread 被 GC 会 abort）。
        request_key = id(target_item)
        _bump_resolve_generation(self, request_key)
        generation = self._resolve_generations[request_key]
        # 防抖 200ms：同一格连续编辑会取消上一个还在等待的线程，只发最后一次请求
        th = _StockResolveThread(text, debounce=0.2)
        th._generation = generation
        th._request_key = request_key
        th._row = row
        th._item = target_item
        th._name_item = name_item
        latest_map = getattr(self, '_resolve_latest', None)
        if isinstance(latest_map, dict):
            latest_map[request_key] = th
        th.finished_resolve.connect(lambda cands, t=th: self._on_resolve_done(cands, t))
        self._resolve_thread = th
        _track_resolve_thread(th)
        # 保住仍在跑的线程引用（PySide6 不会替运行中的 QThread 兜住 Python 引用）
        self._resolve_threads = [t for t in getattr(self, '_resolve_threads', []) if t.isRunning()]
        self._resolve_threads.append(th)
        th.start()

    def _on_resolve_done(self, candidates, thread):
        """异步查询完成回调(在主线程执行)；只写发起这次查询的那一行"""
        if getattr(self, '_closed', False):
            return                       # 对话框已销毁：不再触碰已删除的控件
        if not candidates:
            return
        request_key = getattr(thread, '_request_key', None)
        if request_key is None or self._resolve_generations.get(request_key) != thread._generation:
            return
        row = getattr(thread, '_row', -1)
        if row < 0 or row >= self.table.rowCount():
            return

        item = getattr(thread, '_item', None)
        name_item = getattr(thread, '_name_item', None)
        if item is None or self.table.item(row, 0) is not item:
            return
        if name_item is not None and self.table.item(row, 1) is not name_item:
            return

        chosen = None
        if len(candidates) == 1:
            chosen = candidates[0]
        else:
            # 多个候选，弹窗选择
            labels = [f'{c[0]}  {c[1]}' for c in candidates]
            from PySide6.QtWidgets import QInputDialog
            sel, ok = QInputDialog.getItem(
                self, '选择股票',
                f'匹配到以下 {len(candidates)} 只股票，请选择：',
                labels, 0, False
            )
            if ok and sel:
                chosen = candidates[labels.index(sel)]

        if chosen:
            self._block_signals = True
            item.setText(chosen[0])
            if name_item:
                name_item.setText(chosen[1] or '')
            self._block_signals = False

    def done(self, result):
        """对话框关闭（保存/取消/关闭按钮）时收尾在途解析请求。

        失效 generation、取消防抖中的线程并断开信号，回调不会再落到已销毁的
        表格/控件上；线程本身由模块级注册表保活到真正结束。
        """
        self._closed = True
        generations = getattr(self, '_resolve_generations', None)
        if isinstance(generations, dict):
            generations.clear()
        latest_map = getattr(self, '_resolve_latest', None)
        if isinstance(latest_map, dict):
            for th in list(latest_map.values()):
                if hasattr(th, 'cancel'):
                    th.cancel()
            latest_map.clear()
        for th in list(getattr(self, '_resolve_threads', [])):
            try:
                th.finished_resolve.disconnect()
            except (RuntimeError, TypeError):
                pass
        self._resolve_threads = []
        super().done(result)

    def _on_us_enable_toggled(self, checked):
        """「启用美股」勾选联动

        - 勾选：弹凭证窗，预填本地已存凭证（解密回填）；确定 → 加密写入内存配置，
          随「保存」落盘；取消/留空 → 回滚勾选为未启用
        - 取消勾选：什么都不做（凭证保留，下次再勾选弹窗仍预填旧值可继续用）
        """
        if not checked:
            return
        alc = self.config.get('alpaca')
        if not isinstance(alc, dict):
            alc = {}
            self.config['alpaca'] = alc
        key, secret = secret_store.load_alpaca_creds(alc)
        dlg = AlpacaCredsDialog(self, key, secret)
        if dlg.exec() == QDialog.Accepted:
            k, s = dlg.get_creds()
            if not k or not s:
                QMessageBox.warning(self, '凭证不完整', 'API Key 和 Secret 都不能为空。')
                self._set_us_check_silent(False)
                return
            # DPAPI 加密写入内存段（点「保存」时随其它设置一起写盘）
            try:
                secret_store.store_alpaca_creds(alc, k, s)
            except (secret_store.SecretStoreError, OSError) as e:
                QMessageBox.warning(self, '无法安全保存凭证', str(e))
                self._set_us_check_silent(False)
                return
        else:
            self._set_us_check_silent(False)

    def _set_us_check_silent(self, checked):
        """回滚复选框状态但不触发 toggled（避免再次弹窗）"""
        self.us_enable_check.blockSignals(True)
        self.us_enable_check.setChecked(checked)
        self.us_enable_check.blockSignals(False)

    def _save_and_close(self):
        alerts = []
        errors = []
        seen_codes = set()
        for row in range(self.table.rowCount()):
            code_item = self.table.item(row, 0)
            name_item = self.table.item(row, 1)
            target_item = self.table.item(row, 2)
            dir_combo = self.table.cellWidget(row, 3)
            pct_target_item = self.table.item(row, 4)
            pct_dir_combo = self.table.cellWidget(row, 5)
            pos_combo = self.table.cellWidget(row, 6)
            note_item = self.table.item(row, 7)
            row_label = f'第 {row + 1} 行'

            code = code_item.text().strip() if code_item else ''
            name_text = name_item.text().strip() if name_item else ''
            target_text = target_item.text().strip() if target_item else ''
            target_pct_text = pct_target_item.text().strip() if pct_target_item else ''
            position = pos_combo.currentText() if pos_combo else ''
            note = note_item.text().strip() if note_item else ''
            if not code:
                # 完全空白的行直接忽略；填了其它内容却没有代码的行必须报错，
                # 否则点保存就静默丢掉（名称反查尚未回填时最容易触发）
                if any((name_text, target_text, target_pct_text, position, note)):
                    errors.append(
                        f'{row_label}：缺少代码（请填写代码，或等待名称解析完成后再保存）')
                continue

            # 代码格式：A 股归一小写/s_ 前缀；美股统一大写；北交所明确拒绝。
            us_code = normalize_us_symbol(code)
            a_code = normalize_a_share_code(code)
            if us_code:
                code = us_code
            elif a_code:
                code = a_code
            elif is_bj_code(code):
                errors.append(f'{row_label}：暂不支持北交所代码「{code}」（仅支持沪深 sh/sz）')
                continue
            else:
                errors.append(
                    f'{row_label}：「{code}」不是合法代码'
                    '（A股 sh/sz + 6位数字；美股 1-5位字母如 AAPL）'
                )
                continue

            if code in seen_codes:
                errors.append(f'{row_label}：代码「{code}」重复')
                continue
            seen_codes.add(code)

            name = name_text or code

            target = None
            if target_text:
                target = _finite_float(target_text)
                if target is None or target <= 0:
                    errors.append(f'{row_label}：目标价「{target_text}」必须是大于 0 的数字')
                    continue

            target_pct = None
            if target_pct_text:
                target_pct = _finite_float(target_pct_text)
                if target_pct is None or target_pct == 0:
                    errors.append(f'{row_label}：目标涨跌幅「{target_pct_text}」必须是非零数字')
                    continue
                target_pct = abs(target_pct)

            direction = dir_combo.currentData() if dir_combo and dir_combo.currentData() else 'below'
            pct_dir = pct_dir_combo.currentData() if pct_dir_combo and pct_dir_combo.currentData() else 'both'
            if direction not in VALID_DIRECTIONS or pct_dir not in VALID_DIRECTIONS:
                errors.append(f'{row_label}：预警方向不合法')
                continue

            alerts.append({
                'code': code,
                'name': name,
                'target': target,
                'dir': direction,
                'target_pct': target_pct,
                'pct_dir': pct_dir,
                'position': position,
                'note': note,
            })

        if errors:
            detail = '\n'.join(errors[:10])
            if len(errors) > 10:
                detail += f'\n……另有 {len(errors) - 10} 条错误'
            QMessageBox.warning(
                self, '配置有误，未保存',
                '请修正以下问题后再保存：\n\n' + detail,
            )
            return

        self.config['interval'] = self.interval_spin.value()
        self.config['kline_size'] = self.kline_size_combo.currentText()
        self.config['source'] = self.source_combo.currentText()
        self.config['theme'] = self.theme_combo.currentText()
        # 必须一并保存：start_monitor() 会读 config['tdx_host'] 覆盖 price_alert 的节点表，
        # 漏存则界面上填的自定义 TDX 服务器每次重启都丢失（原先就是这个问题）
        self.config['tdx_host'] = self.tdx_host_edit.text().strip()
        # Alpaca：只同步开关/代理。凭证由勾选时的弹窗加密写入（api_key_enc/secret_enc），
        # 这里不能重建整个 alpaca 段，否则会把密文凭证字段覆盖丢失
        if not isinstance(self.config.get('alpaca'), dict):
            self.config['alpaca'] = {}
        self.config['alpaca']['enabled'] = self.us_enable_check.isChecked()
        proxy_text = self.alpaca_proxy_edit.text().strip() if hasattr(self, 'alpaca_proxy_edit') else ''
        if proxy_text:
            self.config['alpaca']['proxy'] = proxy_text
        else:
            self.config['alpaca'].pop('proxy', None)
        self.config['alerts'] = alerts

        if save_config(self.config):
            self.config_changed.emit(self.config)
            self.accept()
        else:
            QMessageBox.critical(self, '保存失败', '无法写入配置文件，请检查权限。')


# ============================================================
# 主悬浮窗（1/3 宽度）
# ============================================================
class FloatingWindow(QWidget):
    # 美股名称后台补全结果：后台线程不能直接改 UI，统一经此信号回主线程
    us_name_backfilled = Signal(str, str)   # (code, name)

    def __init__(self):
        super().__init__()
        self.config = load_config()
        self.cards = {}
        self.worker = None
        self._drag_offset = None
        self._kline_tooltip = None
        self._kline_fetcher = None
        self._settings_dialog = None
        self._shutting_down = False
        self._last_quotes = {}
        self._source_health_snapshot = None
        self._moved = False
        self.us_name_backfilled.connect(self._on_us_name_backfilled)

        # 系统托盘
        self._tray_icon = None
        self._build_tray_icon()

        # 初始化主题
        self._theme_mode = self.config.get('theme', 'auto')
        if self._theme_mode == 'auto':
            detected = _ScreenColorDetector(self).detect()
            set_theme(detected)
        else:
            set_theme(self._theme_mode)

        self._init_window()
        self._init_ui()
        self._restore_window_position()

        # auto 模式下每 30 秒检测屏幕颜色（截图 + 200 点采样开销不小，10s 仍偏频繁）
        self._theme_timer = QTimer(self)
        self._theme_timer.timeout.connect(self._check_theme)
        self._theme_timer.start(30000)   # 10s→30s：降低截图与像素采样频率

        QTimer.singleShot(300, self.start_monitor)

    def _init_window(self):
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setMinimumWidth(200)
        self.setMaximumWidth(320)

    def _init_ui(self):
        self.setStyleSheet('FloatingWindow { background: transparent; }')
        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        outer.setSpacing(0)

        self.container = QFrame()
        self.container.setObjectName('container')
        self.container.setStyleSheet(
            f'#container {{'
            f'  background: {get_color("bg")};'
            f'  border-radius: 10px;'
            f'  border: 1px solid {get_color("border")};'
            f'}}'
        )
        outer.addWidget(self.container)

        shadow = QGraphicsDropShadowEffect(self.container)
        shadow.setBlurRadius(16)
        shadow.setColor(QColor(0, 0, 0, 160))
        shadow.setOffset(0, 3)
        self.container.setGraphicsEffect(shadow)

        container_layout = QVBoxLayout(self.container)
        container_layout.setContentsMargins(0, 0, 0, 0)
        container_layout.setSpacing(0)

        # 标题栏和状态栏已合并到底部栏

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # 显式移除 corner widget，彻底清除水平滚动条占用的空间
        self.scroll.setCornerWidget(None)
        self.scroll.setStyleSheet(
            f'QScrollArea {{ background: transparent; border: none; }}'
            f'QScrollBar:vertical {{ background: {get_color("bg_light")}; width: 6px; margin: 0; }}'
            f'QScrollBar::handle:vertical {{ background: {get_color("border")}; border-radius: 3px; min-height: 20px; }}'
            f'QScrollBar::handle:vertical:hover {{ background: {get_color("text_dim")}; }}'
            f'QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; background: transparent; }}'
            f'QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}'
            # 水平滚动条：高度设为0，彻底不占空间
            f'QScrollBar:horizontal {{ height: 0; width: 0; background: transparent; }}'
            f'QScrollBar::handle:horizontal {{ background: transparent; }}'
            f'QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ height: 0; width: 0; }}'
        )

        self.list_widget = QWidget()
        self.list_widget.setStyleSheet(f'QWidget {{ background: {get_color("bg")}; }}')
        self.list_layout = QVBoxLayout(self.list_widget)
        self.list_layout.setContentsMargins(2, 2, 2, 2)
        self.list_layout.setSpacing(1)
        self.list_layout.addStretch(0)
        self.scroll.setWidget(self.list_widget)
        container_layout.addWidget(self.scroll, 1)

        # 底部按钮栏
        self._build_bottom_bar(container_layout)
        self._rebuild_cards()



    def _build_bottom_bar(self, parent_layout):
        bar = QFrame()
        bar.setFixedHeight(32)
        bar.setStyleSheet(
            f'background: transparent; border-top: 1px solid {get_color("border")};'
        )
        h = QHBoxLayout(bar)
        h.setContentsMargins(6, 0, 6, 0)
        h.setSpacing(4)

        # 左侧：状态点 + 更新时间
        self.status_dot = QLabel('●')
        self.status_dot.setStyleSheet(f'color: {COLOR_FLAT}; font-size: 9px;')
        h.addWidget(self.status_dot)

        self.update_label = QLabel('--:--')
        self.update_label.setStyleSheet(f'color: {get_color("text_dim")}; font-size: 9px;')
        h.addWidget(self.update_label)

        # 数据源健康：8/8 表示八路 A 股源均可用；红/黄提示被临时屏蔽
        self.source_label = QLabel('源 --')
        self.source_label.setStyleSheet(
            f'color: {get_color("text_dim")}; font-size: 8px;'
        )
        self.source_label.setToolTip('A 股数据源健康状态')
        h.addWidget(self.source_label)

        # 美股实时流状态：绿=已连接 / 黄=连接中 / 红=认证或连接失败 / 灰=休市或未启用
        self.us_status_label = QLabel('US')
        self.us_status_label.setStyleSheet(f'color: {COLOR_FLAT}; font-size: 8px;')
        self.us_status_label.setToolTip('美股实时流状态')
        self.us_status_label.setVisible(False)
        h.addWidget(self.us_status_label)

        h.addStretch()

        # 右侧：设置（保存时自动刷新配置）
        self.btn_settings = QPushButton('⚙')
        self.btn_settings.setCursor(Qt.PointingHandCursor)
        self.btn_settings.setFixedSize(24, 20)
        self.btn_settings.setStyleSheet(
            f'QPushButton {{ background: {get_color("bg_light")}; color: {get_color("text")};'
            f'  border: 1px solid {get_color("border")}; border-radius: 4px; font-size: 11px; }}'
            f'QPushButton:hover {{ background: {get_color("border")}; }}'
        )
        self.btn_settings.clicked.connect(self._open_settings)
        h.addWidget(self.btn_settings)

        parent_layout.addWidget(bar)

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton and (
                self.container.underMouse() or self.childAt(event.pos()) is None):
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._drag_offset is not None and event.buttons() & Qt.LeftButton:
            # 钳制在屏幕内：拖出边界后既看不见也点不到（双击关闭也够不着），
            # 而托盘「显示」只是 show()，窗口等于找不回
            self.move(self._clamp_into_screen(event.globalPosition().toPoint() - self._drag_offset))
            self._moved = True
            event.accept()

    def _clamp_into_screen(self, pos: QPoint) -> QPoint:
        """把窗口左上角限制在「光标所在屏幕」的可见区域内"""
        screen = QApplication.screenAt(pos) or QApplication.primaryScreen()
        geo = screen.availableGeometry()
        w, h = self.width() or 140, self.height() or 400
        return QPoint(max(geo.left(), min(pos.x(), geo.right() - w)),
                      max(geo.top(), min(pos.y(), geo.bottom() - h)))

    def mouseReleaseEvent(self, event: QMouseEvent):
        self._drag_offset = None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply_time_column_visibility()

    def _apply_time_column_visibility(self):
        """窗口太窄放不下更新时间整列时把它藏起来，而不是裁成半截。

        判断挂在窗口宽度上、不挂在卡片 width() 上：卡片一旦显示时间列，
        自身最小宽就被顶到 272，width() 永远不会小于阈值，条件自锁。
        """
        show = self.width() >= CARD_TIME_MIN_WINDOW_WIDTH
        for card in getattr(self, 'cards', {}).values():
            card.set_time_visible(show)

    def showEvent(self, event):
        super().showEvent(event)
        # X11 下部分窗口管理器会在 map 的那一刻重新摆放一次，把 __init__ 里
        # 算好的右下角坐标覆盖掉。首次 show 之后再补一次定位；只补一次，
        # 否则会跟用户之后的手动拖动打架。
        if getattr(self, '_repositioned_on_show', False):
            return
        self._repositioned_on_show = True
        QTimer.singleShot(0, self._reapply_initial_position)

    def mouseDoubleClickEvent(self, event: QMouseEvent):
        """双击任意位置关闭程序"""
        if event.button() == Qt.LeftButton:
            self.close()

    def _build_tray_icon(self):
        """创建系统托盘图标"""
        pixmap = self._create_tray_pixmap()
        self._tray_icon = QSystemTrayIcon(QIcon(pixmap), self)
        self._tray_icon.setToolTip('Stock Monitor')
        self._tray_icon.activated.connect(self._on_tray_activated)

        # QMenu 必须挂 parent 且保留引用：setContextMenu 不接管所有权，
        # 局部变量离开作用域后 QMenu 被销毁，托盘右键菜单会悬空（不显示或崩溃）
        menu = QMenu(self)
        show_action = QAction('显示悬浮窗', menu)
        show_action.triggered.connect(self.show)
        quit_action = QAction('退出', menu)
        quit_action.triggered.connect(self.close)
        menu.addAction(show_action)
        menu.addSeparator()
        menu.addAction(quit_action)
        self._tray_menu = menu
        self._tray_icon.setContextMenu(menu)
        self._tray_icon.show()

    def _create_tray_pixmap(self):
        """创建托盘图标: 红色圆形+白色上涨箭头"""
        size = 64
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setBrush(QColor('#e74c3c'))
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(4, 4, size - 8, size - 8)
        painter.setPen(QPen(QColor('#ffffff'), 3))
        painter.drawLine(32, 44, 32, 20)
        painter.drawLine(24, 28, 32, 20)
        painter.drawLine(40, 28, 32, 20)
        painter.end()
        return pixmap

    def _on_tray_activated(self, reason):
        """点击托盘图标显示窗口"""
        if reason == QSystemTrayIcon.Trigger:
            self.show()
            # 窗口曾被拖到屏幕外的话，只 show() 依然看不见：拉回可见区域
            self.move(self._clamp_into_screen(self.pos()))
            self.raise_()
            self.activateWindow()

    def _move_to_bottom_right(self):
        screen = QApplication.primaryScreen().availableGeometry()
        w, h = self.width() or 140, self.height() or 400
        x = screen.right() - w - 20
        y = screen.bottom() - h - 20
        self.move(max(0, x), max(0, y))

    def _restore_window_position(self):
        """恢复上次关闭时的窗口位置（钳制到屏幕内），没有记录则贴右下角。"""
        pos = _parse_window_pos(getattr(self, 'config', None))
        if pos is not None:
            self._restored_from_config = True
            self.move(self._clamp_into_screen(pos))
        else:
            self._restored_from_config = False
            self._move_to_bottom_right()

    def _reapply_initial_position(self):
        """首次 show 后补一次定位（X11 窗口管理器可能在 map 时重排）。"""
        if getattr(self, '_restored_from_config', False):
            self.move(self._clamp_into_screen(self.pos()))
        else:
            self._move_to_bottom_right()

    def _rebuild_cards(self):
        while self.list_layout.count() > 1:
            item = self.list_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()
        self.cards.clear()

        alerts = self.config.get('alerts', [])
        seen = {}
        for item in alerts:
            code = item.get('code', '')
            if code in seen:
                continue
            seen[code] = item
            name = item.get('name') or code
            card = QuoteCard(code, name)
            card.set_data({
                'price': None, 'change_pct': None,
                'target': item.get('target'),
                'direction': item.get('dir', 'below'),
                'target_pct': item.get('target_pct'),
                'pct_dir': item.get('pct_dir', 'below'),
                'position': item.get('position', ''),
                'note': item.get('note', ''),
                'last_update': '--',
            })
            self.list_layout.insertWidget(self.list_layout.count() - 1, card)
            self.cards[code] = card

        n = len(self.cards)
        # 精确计算高度：每张卡片24px + 间距1px + 边距4px
        # 最多显示10条，超过则需要滚动
        MAX_VISIBLE = 10
        CARD_H = 24
        CARD_SPACING = 1
        LIST_MARGIN_H = 4   # 列表上下边距
        BOTTOM_BAR_H = 32   # 底部按钮栏
        OUTER_MARGIN_H = 12  # 外框上下边距
        CONTAINER_BORDER_H = 2  # 容器1px边框上下
        BUFFER_H = 4  # 补偿DPI和渲染误差

        visible_n = min(n, MAX_VISIBLE)
        if visible_n > 0:
            list_content_h = visible_n * CARD_H + max(0, visible_n - 1) * CARD_SPACING + LIST_MARGIN_H
        else:
            list_content_h = 0
        total_h = OUTER_MARGIN_H + CONTAINER_BORDER_H + list_content_h + BOTTOM_BAR_H + BUFFER_H

        # 300 而不是 280：卡片单行含更新时间需要 292，280 会让它一上线就被裁掉；
        # 已处于允许区间内的用户宽度保留，避免每次重建卡片都被重置回 300
        width = self.width()
        if not (self.minimumWidth() <= width <= self.maximumWidth()):
            width = 300
        self.resize(width, total_h)
        self._apply_time_column_visibility()
        # 重置滚动区域最小高度
        self.scroll.setMinimumHeight(0)

    def _check_theme(self):
        """auto 模式下定期检测屏幕颜色，切换主题"""
        if self._theme_mode != 'auto':
            return
        detected = _ScreenColorDetector(self).detect()
        if detected != get_current_theme():
            set_theme(detected)
            self._apply_theme()

    def _apply_theme(self):
        """主题切换后刷新所有界面元素"""
        # 容器
        self.container.setStyleSheet(
            f'#container {{'
            f'  background: {get_color("bg")};'
            f'  border-radius: 10px;'
            f'  border: 1px solid {get_color("border")};'
            f'}}'
        )
        # 滚动条
        self.scroll.setStyleSheet(
            f'QScrollArea {{ background: transparent; border: none; }}'
            f'QScrollBar:vertical {{ background: {get_color("bg_light")}; width: 6px; margin: 0; }}'
            f'QScrollBar::handle:vertical {{ background: {get_color("border")}; border-radius: 3px; min-height: 20px; }}'
            f'QScrollBar::handle:vertical:hover {{ background: {get_color("text_dim")}; }}'
            f'QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; background: transparent; }}'
            f'QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}'
            f'QScrollBar:horizontal {{ height: 0; width: 0; background: transparent; }}'
            f'QScrollBar::handle:horizontal {{ background: transparent; }}'
            f'QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ height: 0; width: 0; }}'
        )
        # 列表背景
        self.list_widget.setStyleSheet(f'QWidget {{ background: {get_color("bg")}; }}')
        # 底栏标签
        self.update_label.setStyleSheet(f'color: {get_color("text_dim")}; font-size: 9px;')
        self._render_source_health()
        self._update_us_status()
        self.btn_settings.setStyleSheet(
            f'QPushButton {{ background: {get_color("bg_light")}; color: {get_color("text")};'
            f'  border: 1px solid {get_color("border")}; border-radius: 4px; font-size: 11px; }}'
            f'QPushButton:hover {{ background: {get_color("border")}; }}'
        )
        # 刷新所有卡片
        for card in self.cards.values():
            card._on_theme_changed()

    def _open_settings(self):
        dlg = SettingsDialog(self.config, self)
        dlg.config_changed.connect(self._on_config_changed)
        self._settings_dialog = dlg
        dlg.exec()
        # 对话框以 self 为 parent，exec 返回后仍作为子对象存活（含整张表）：
        # 每打开一次就泄漏一份，长期挂机 + 频繁改设置会持续吃内存
        dlg.deleteLater()
        self._settings_dialog = None

    def _on_config_changed(self, new_config):
        self.config = new_config
        # 检查主题是否变化
        new_theme = new_config.get('theme', 'auto')
        if new_theme != self._theme_mode:
            self._theme_mode = new_theme
            if new_theme == 'auto':
                detected = _ScreenColorDetector(self).detect()
                set_theme(detected)
            else:
                set_theme(new_theme)
            self._apply_theme()
        old = self.worker
        was_running = old is not None and old.isRunning()
        if was_running:
            old.stop()
            if old.wait(300):
                # 旧线程已退出：start_monitor 会重建卡片并立刻拉起新线程
                self.start_monitor()
            else:
                # 旧线程还卡在一次取数里。此时直接 start_monitor() 会被它的
                # isRunning() 守卫挡掉，新线程永远建不起来 —— 行情从此永久停更。
                print('[Monitor] 旧取数线程 300ms 内未退出，等它真正结束后自动重启')
                old.finished.connect(self._restart_monitor)
                self._rebuild_cards()
        else:
            # 线程早已死掉/还没启动过（状态红点）：只重建卡片的话，用户改完设置
            # 看到的是新股票列表配旧行情，且要再等 5 秒自愈才动。立即拉起。
            self._rebuild_cards()
            self._restart_monitor()

    def _apply_alpaca_config(self):
        """把 Alpaca 配置注入数据层，并按监控列表启停 WebSocket 线程

        启动与「设置保存」两条路径都经过这里，保证凭证/订阅列表变更即时生效。
        """
        alc = self.config.get('alpaca')
        if not isinstance(alc, dict):
            alc = {}
        # 代理：留空用环境变量/默认 127.0.0.1:7890，填 direct 直连
        alpaca_history.configure_proxy(str(alc.get('proxy') or ''))
        # 凭证从密文字段解密后只进内存（alpaca_history 模块级），不打印到任何日志
        key, secret = secret_store.load_alpaca_creds(alc)
        alpaca_history.configure(key, secret)
        alpaca_stream.credentials_changed()
        us_codes = [
            normalize_us_symbol(item.get('code', ''))
            for item in self.config.get('alerts', [])
        ]
        us_codes = [c for c in us_codes if c]
        if alc.get('enabled') and us_codes:
            alpaca_stream.ensure_started(us_codes)
        else:
            alpaca_stream.stop()
        updater = getattr(self, '_update_us_status', None)
        if callable(updater):
            updater()

    def _backfill_us_names(self):
        """后台给名称为空的美股代码自动补名称

        场景：设置里直接输 AAPL 时，若凭证还没配置好（或 assets 端点当时不可用），
        名称解析会留空并保存；凭证生效后由本方法兜底补全，免去用户手动重输代码。
        """
        if not alpaca_history.has_credentials():
            print('[Alpaca] 名称补全跳过：未配置凭证')
            return
        todo = [
            item.get('code')
            for item in self.config.get('alerts', [])
            if is_us_symbol(item.get('code', '')) and not item.get('name')
        ]
        todo = list(dict.fromkeys(todo))          # 去重保序
        print(f'[Alpaca] 名称补全检查: 待补={todo}')
        if not todo:
            return

        def work():
            for code in todo:
                try:
                    name = alpaca_history.get_symbol_name(code)
                except Exception as e:
                    print(f'[Alpaca] 名称补全异常 {code}: {e}')
                    name = ''
                print(f'[Alpaca] 名称补全 {code} -> {name!r}')
                if name:
                    self.us_name_backfilled.emit(code, name)

        threading.Thread(target=work, daemon=True, name='us-name-backfill').start()

    def _on_us_name_backfilled(self, code, name):
        """补名结果（主线程执行）：写配置 + 落盘 + 刷新卡片名称显示"""
        changed = False
        for item in self.config.get('alerts', []):
            if item.get('code') == code and not item.get('name'):
                item['name'] = name
                changed = True
        if changed:
            save_config(self.config)
        card = self.cards.get(code)
        if card:
            card.name = name
            card._update_name_elided()

    def _restart_monitor(self):
        """补一次重启：设置保存超时分支 / 线程连续异常自愈共用。"""
        if getattr(self, '_shutting_down', False):
            return
        if self.worker is not None and self.worker.isRunning():
            return
        self.start_monitor()

    def _on_worker_finished(self, worker=None):
        """取数线程退出：非用户停止且是连续异常时，5 秒后自动重建。

        finished 直接连到本方法（不套 lambda），保证槽在主线程执行；
        槽内用 sender() 取回对应 worker，避免旧线程退出误触发重启。
        """
        if worker is None:
            worker = self.sender()
        if worker is not self.worker or getattr(self, '_shutting_down', False):
            return
        if not getattr(worker, 'fatal_error', False):
            return
        print('[Monitor] 取数线程连续异常已退出，5 秒后自动重启')
        self.worker = None
        worker.deleteLater()
        QTimer.singleShot(5000, self._restart_monitor)

    def start_monitor(self):
        if getattr(self, '_shutting_down', False):
            return
        if self.worker and self.worker.isRunning():
            return
        if self.worker is not None:
            # 已结束的旧对象及时释放，避免 restart 时引用链越积越长
            self.worker.deleteLater()
            self.worker = None
        self.config = load_config()
        # TDX 节点：tdx_host 为空时必须恢复内置节点（清空自定义服务器后的复位的）
        _apply_tdx_config(self.config)
        # 美股（Alpaca）：注入凭证 + 启动实时 WebSocket（历史K线由 REST 按需拉取）
        self._apply_alpaca_config()
        self._rebuild_cards()
        # 凭证就绪后，给名称为空的美股代码后台补名称（首次会全量拉 assets，约1-2秒）
        self._backfill_us_names()
        worker = QuoteWorker(self.config)
        worker.quote_updated.connect(self.on_quote)
        worker.alert_triggered.connect(self.on_alert)
        worker.status_changed.connect(self.on_status)
        worker.batch_done.connect(self.on_batch_done)
        worker.batch_updated.connect(self.on_batch_updated)
        worker.source_health_changed.connect(self.on_source_health)
        worker.finished.connect(self._on_worker_finished)
        self.worker = worker
        worker.start()

    def show_kline_for_card(self, code, name, mouse_pos, period='1min'):
        """Show kline tooltip instantly from cache (zero latency)
        period: '1min' | 'daily' | 'weekly'
        """
        cache_key = code if period == '1min' else f'{code}_{period}'
        klines = []
        if self.worker and hasattr(self.worker, '_kline_get'):
            cached = self.worker._kline_get(cache_key)
            if cached:
                klines = cached[1]
        quote = self._last_quotes.get(code) or {}
        # 有缓存则显示；无缓存（日K/周K尚未加载）也显示空态，保持位置稳定
        self._show_kline_tooltip(
            code, name, klines, mouse_pos, period,
            ref_close=quote.get('yest_close'),
        )

    def _show_kline_tooltip(self, code, name, klines, mouse_pos, period='1min',
                            ref_close=None):
        """显示K线悬浮图, 智能定位
        切换周期时若tooltip已可见，仅更新数据不重定位，避免图跳动
        """
        size_key = self.config.get('kline_size', 'small')
        if self._kline_tooltip is None:
            self._kline_tooltip = KlineTooltip(size_key, main_window=self)
        elif self._kline_tooltip.size_key != size_key:
            # 尺寸变更时重建
            self._kline_tooltip.close()
            self._kline_tooltip = KlineTooltip(size_key, main_window=self)

        already_visible = self._kline_tooltip.isVisible()
        self._kline_tooltip.set_data(code, name, klines, ref_close, period)

        # 仅在首次显示时定位；切周期时保持位置不变
        if not already_visible:
            # 用鼠标所在屏幕，而不是主屏：多显示器下右侧副屏会算到主屏边界外
            screen_obj = QApplication.screenAt(mouse_pos) or QApplication.primaryScreen()
            screen = screen_obj.availableGeometry()
            tip_w = self._kline_tooltip.width()
            tip_h = self._kline_tooltip.height()

            # 默认: 鼠标右下方
            x = mouse_pos.x() + 15
            y = mouse_pos.y() + 15
            # 右侧不够 → 左侧
            if x + tip_w > screen.right():
                x = mouse_pos.x() - tip_w - 15
            # 下方不够 → 上方
            if y + tip_h > screen.bottom():
                y = mouse_pos.y() - tip_h - 15
            # 确保不超出屏幕
            x = max(screen.left(), min(x, screen.right() - tip_w))
            y = max(screen.top(), min(y, screen.bottom() - tip_h))

            # 避让悬浮窗本体：K线图现在可接收鼠标（双击关闭），若盖住悬浮窗
            # 会挡住卡片悬停导致图反复消失，因此优先放到悬浮窗外侧
            main_geo = self.frameGeometry()
            overlap = not (x + tip_w < main_geo.left() or x > main_geo.right()
                           or y + tip_h < main_geo.top() or y > main_geo.bottom())
            if overlap:
                # 优先: 贴到悬浮窗正上方
                y_top = main_geo.top() - tip_h - 4
                if y_top >= screen.top():
                    y = y_top
                else:
                    # 其次: 贴到悬浮窗正左侧
                    x_left = main_geo.left() - tip_w - 4
                    if x_left >= screen.left():
                        x = x_left
                    else:
                        # 放不下: 贴悬浮窗顶边，允许少量重叠
                        y = max(screen.top(), main_geo.top() - tip_h)
                # 避让后再次确保不出屏幕
                x = max(screen.left(), min(x, screen.right() - tip_w))
                y = max(screen.top(), min(y, screen.bottom() - tip_h))

            self._kline_tooltip.move(x, y)

        self._kline_tooltip.show()
        self._kline_tooltip.raise_()

    def hide_kline_tooltip(self):
        """隐藏K线悬浮图"""
        if self._kline_tooltip:
            self._kline_tooltip.hide()

    def on_quote(self, data):
        code = data.get('code')
        self._last_quotes[code] = dict(data)
        card = self.cards.get(code)
        if card:
            card.set_data(data)

    def on_alert(self, data):
        """预警触发时显示系统托盘通知并唤醒窗口"""
        name = data.get('name', '')
        message = data.get('message', '')
        if self._tray_icon and self._tray_icon.isSystemTrayAvailable():
            self._tray_icon.showMessage(
                f'{name} 预警触发',
                message,
                QSystemTrayIcon.Warning,
                5000,
            )
        # 仅在窗口不可见时才唤起，避免每次预警都强抢焦点打断用户操作
        if not self.isVisible():
            self.show()
            self.raise_()
            self.activateWindow()

    def on_status(self, status):
        """状态点四态：正常绿 / 休市蓝 / 停止灰 / 故障红，悬停给出原因。

        休市必须和「正常在跑」分开：两者界面表现一致（数字都不动），
        用户没法判断是没到点还是取数卡住了。
        """
        states = {
            'running': (COLOR_DOWN, '行情刷新正常'),
            'closed': (COLOR_CLOSED, '非交易时段：不刷新属预期，恢复交易后自动继续'),
            'stopped': (COLOR_FLAT, '取数线程已停止'),
            'error': (COLOR_ALERT, '连续取数失败，正在自动重试'),
        }
        color, tip = states.get(status, (COLOR_FLAT, status))
        self.status_dot.setStyleSheet(f'color: {color}; font-size: 9px;')
        self.status_dot.setToolTip(tip)

    def on_batch_done(self, now_str):
        """一轮结束心跳。这里不刷新「更新时间」：休市/全部取数失败时
        batch_done 照样会来，用它当更新时间会显示一个假的「刚刚更新」。"""
        return

    def on_batch_updated(self, now_str, count):
        """仅在本轮确实拿到有效行情时刷新更新时间，避免假新鲜。"""
        self.update_label.setText(now_str)
        self.update_label.setToolTip(f'最近一次有效行情 {now_str}（本轮 {count} 条）')

    def on_source_health(self, snapshot):
        """刷新底栏数据源健康提示：可用/总数，被临时屏蔽的源列在 tooltip。"""
        if not isinstance(snapshot, dict) or not snapshot:
            return
        self._source_health_snapshot = snapshot
        total = len(snapshot)
        available = total - sum(
            1 for info in snapshot.values() if not info.get('available'))
        self.source_label.setText(f'源 {available}/{total}')
        self._render_source_health()
        self._update_us_status()

    def _render_source_health(self):
        """按最近一次快照重绘数据源健康颜色/提示（主题切换后也要保持）。"""
        snapshot = getattr(self, '_source_health_snapshot', None)
        if not isinstance(snapshot, dict) or not snapshot:
            self.source_label.setStyleSheet(
                f'color: {get_color("text_dim")}; font-size: 8px;')
            return
        total = len(snapshot)
        disabled = [
            str(info.get('label') or name)
            for name, info in snapshot.items()
            if not info.get('available')
        ]
        available = total - len(disabled)
        if not disabled:
            self.source_label.setStyleSheet(
                f'color: {get_color("text_dim")}; font-size: 8px;')
            self.source_label.setToolTip('A 股数据源全部可用')
            return
        color = COLOR_ALERT if available == 0 else COLOR_FLAT
        self.source_label.setStyleSheet(f'color: {color}; font-size: 8px;')
        self.source_label.setToolTip(
            '临时屏蔽: ' + '、'.join(disabled) + '\n屏蔽 300 秒后自动恢复'
        )

    def _update_us_status(self):
        """底栏 US 状态灯：把 Alpaca 认证/代理/断线错误显示出来，而不是只写日志。"""
        label = getattr(self, 'us_status_label', None)
        if label is None:
            return
        config = getattr(self, 'config', None)
        if not isinstance(config, dict):
            label.setVisible(False)
            return
        alc = config.get('alpaca')
        if not isinstance(alc, dict):
            alc = {}
        has_us = any(is_us_symbol(item.get('code', ''))
                     for item in config.get('alerts', []) if isinstance(item, dict))
        if not (alc.get('enabled') and has_us):
            label.setVisible(False)
            return
        get_status = getattr(alpaca_stream, 'get_status', None)
        status = get_status() if callable(get_status) else {}
        state = status.get('state', 'idle') if isinstance(status, dict) else 'idle'
        colors = {
            'connected': COLOR_DOWN,
            'connecting': '#f0ad4e',
            'error': COLOR_ALERT,
            'idle': COLOR_FLAT,
        }
        label.setVisible(True)
        label.setStyleSheet(f'color: {colors.get(state, COLOR_FLAT)}; font-size: 8px;')
        message = status.get('message', '') if isinstance(status, dict) else ''
        host = getattr(alpaca_history, 'PROXY_HOST', '')
        port = getattr(alpaca_history, 'PROXY_PORT', '')
        proxy_text = f'{host}:{port}' if host else '直连'
        label.setToolTip(f'美股实时流: {message or state}\n代理: {proxy_text}')

    def closeEvent(self, event):
        # 先落关闭标记：worker.finished 的自愈回调据此不再重建线程
        self._shutting_down = True
        if getattr(self, '_moved', False) and isinstance(getattr(self, 'config', None), dict):
            self.config['window_pos'] = [self.x(), self.y()]
            try:
                save_config(self.config)
            except Exception as e:
                print(f'[Config] 保存窗口位置失败: {e}')
        if getattr(self, '_theme_timer', None) is not None:
            self._theme_timer.stop()
        _wait_live_resolve_threads(1.0)
        if self._kline_tooltip is not None:
            self._kline_tooltip.close()
            self._kline_tooltip = None
        if self._tray_icon is not None:
            self._tray_icon.hide()
        worker = self.worker
        if worker is not None:
            worker.stop()
            if not worker.wait(3000):
                # 仍在阻塞请求里的线程由进程退出兜底；提前置空会析构运行中的
                # QThread 并触发 abort，所以这里保留引用
                print('[Monitor] 取数线程 3 秒内未退出，随进程退出')
            else:
                self.worker = None
        try:
            alpaca_stream.stop()
        except Exception:
            pass
        try:
            close_tdx_client()
        except Exception:
            pass
        event.accept()
        # 清理完毕后真正退出进程：app 设了 setQuitOnLastWindowClosed(False)，
        # 仅 accept 不会终止进程；双击/托盘「退出」都走这里，需显式 quit
        QApplication.quit()



# ============================================================
# 入口
# ============================================================
def _parse_window_pos(config):
    """从配置读取上次保存的窗口坐标；缺失/格式不对返回 None。"""
    saved = config.get('window_pos') if isinstance(config, dict) else None
    if isinstance(saved, (list, tuple)) and len(saved) == 2:
        try:
            return QPoint(int(saved[0]), int(saved[1]))
        except (TypeError, ValueError):
            return None
    return None


def _ensure_positionable_platform():
    """Wayland 下强制走 xcb（XWayland），否则本程序的窗口定位全部失效。

    xdg-shell 在协议层就禁止客户端自己决定窗口位置，Qt 的 move() 会被静默丢弃，
    WindowStaysOnTopHint 也只是建议。而"贴屏幕右下角"和"K 线图按鼠标位置弹出并
    避开主窗口"这两件事都依赖绝对定位，没有可替代的写法。

    只在同时满足三个条件时才改：当前是 Wayland 会话、用户没显式指定过
    QT_QPA_PLATFORM、且 xcb 插件真的存在 —— 最后一条是防止在精简安装上
    把"位置不对"变成"根本起不来"。
    """
    if os.environ.get('QT_QPA_PLATFORM'):
        return
    on_wayland = (os.environ.get('XDG_SESSION_TYPE', '').lower() == 'wayland'
                  or bool(os.environ.get('WAYLAND_DISPLAY')))
    if not on_wayland:
        return
    try:
        from PySide6.QtCore import QLibraryInfo
        plugins = QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath)
        have_xcb = any(
            os.path.exists(os.path.join(plugins, 'platforms', name))
            for name in ('libqxcb.so', 'libqxcb.dll')
        )
    except Exception:
        have_xcb = False
    if not have_xcb:
        print('[Platform] 检测到 Wayland，但本机没有 xcb 插件：保持默认后端。'
              '窗口位置与 K 线图定位会被合成器忽略')
        return
    os.environ['QT_QPA_PLATFORM'] = 'xcb'
    print('[Platform] 检测到 Wayland：客户端定位被协议禁止，改用 xcb(XWayland) 启动。'
          '想回到原生 Wayland 请显式设 QT_QPA_PLATFORM=wayland')


def main():
    setup_logging()
    _ensure_positionable_platform()
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName('Stock Monitor')

    # 单实例：QLockFile 同时避免两个进程写同一份自选股配置、双份托盘图标，
    # 以及重复消耗免费行情接口配额。锁随进程退出自动释放，崩溃后按默认
    # 30 秒过期策略处理。
    instance_lock = QLockFile(os.path.join(_data_dir(), 'stock-monitor.lock'))
    if not instance_lock.tryLock(200):
        QMessageBox.information(
            None, 'Stock Monitor',
            '程序已经在运行。\n\n'
            '如果确认没有窗口，可能是上次异常退出残留了锁文件：\n'
            f'{instance_lock.fileName()}',
        )
        return 1
    app.aboutToQuit.connect(instance_lock.unlock)

    font = QFont('Microsoft YaHei UI', 9)
    app.setFont(font)

    window = FloatingWindow()
    window.show()

    print('=' * 50)
    print(f'  Stock Monitor Floating Window v{VERSION}')
    print(f'  Started: {datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}')
    print(f'  Config: {CONFIG_FILE}')
    print(f'  Log: {LOG_FILE}')
    print('=' * 50)

    return app.exec()


if __name__ == '__main__':
    sys.exit(main())

