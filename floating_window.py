#!/usr/bin/env python3
"""
floating_window.py — Stock Monitor 桌面悬浮窗 v5.5.1
PySide6 原生 Win11 风格悬浮窗：无边框、置顶、半透明、可拖拽
数据获取复用 price_alert.py（A股）+ alpaca_*.py（美股 Alpaca 免费版）：
  - A股：八路免费接口轮询（腾讯×2 / 新浪 / 东方财富×2 / 华尔街见闻 / 同花顺 / 上交所官方）
  - 美股：日盘实时=WebSocket（IEX），夜盘实时=WebSocket（v1beta1/overnight），
          REST 负责历史K线、夜盘兜底与休市价格（alpaca_history）
紧凑版：1/3 宽度，支持目标价 + 单日涨跌% 双预警
"""

import os
import sys
import re
import json
import time
import math
import logging
import logging.handlers
import datetime
import threading
import queue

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
from price_alert import (
    close_tdx_client, get_quotes_batch, get_kline_1min,
    configure_tdx_nodes, format_price, get_source_health,
    is_a_share_trading_time, is_bj_code, normalize_a_share_code,
    price_decimals, quote_is_stale, search_stocks_by_name,
)
# 美股（Alpaca 免费版）：实时=WebSocket（alpaca_stream），历史/兜底=REST（alpaca_history）
import alpaca_history
import alpaca_stream
import secret_store          # 本地凭证 DPAPI 加密（Alpaca Key/Secret）


# 美股代码规则：1-5 位字母，可带类股后缀（如 AAPL / BRK.B）
_US_SYMBOL_RE = re.compile(r'^[A-Za-z]{1,5}(\.[A-Za-z]{1,2})?$')


def normalize_us_symbol(code):
    """把输入归一化为 Alpaca 美股代码；非美股返回空串

    规则：
      - 直接匹配 1-5 位字母（AAPL、USB、BRK.B）→ 大写返回
      - 支持腾讯式 us 前缀写法（usAAPL → AAPL）：整体不匹配时剥掉 us 前缀再试
      - A 股代码（sh/sz/bj + 数字）含数字，天然不匹配本规则，不会误判
    """
    c = (code or '').strip()
    if not c:
        return ''
    if _US_SYMBOL_RE.match(c):
        return c.upper()
    if c[:2].lower() == 'us' and _US_SYMBOL_RE.match(c[2:]):
        return c[2:].upper()
    return ''


def is_us_symbol(code):
    """判断是否为美股代码（行情分流 / 货币符号 / 市场标签共用的单一判定入口）"""
    return bool(normalize_us_symbol(code))

from PySide6.QtCore import Qt, QThread, Signal, QPoint, QRect, QTimer, QSize, QLockFile, QLocale
from PySide6.QtGui import (
    QFont, QColor, QPalette, QIcon, QPainter, QBrush, QPen,
    QMouseEvent, QPaintEvent, QAction, QIntValidator, QDoubleValidator, QCursor,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication, QWidget, QLabel, QVBoxLayout, QHBoxLayout,
    QPushButton, QFrame, QGraphicsDropShadowEffect, QScrollArea,
    QMessageBox, QSizePolicy,
    QDialog, QLineEdit, QComboBox, QTableWidget, QTableWidgetItem,
    QHeaderView, QFormLayout, QGroupBox, QSpinBox, QCheckBox,
    QStyledItemDelegate,
    QSystemTrayIcon, QMenu,
)

# ============================================================
# 配置
# ============================================================
VERSION = "5.5.1"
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

# 颜色 - 涨跌色（两套主题共用）
COLOR_UP = '#e74c3c'
COLOR_DOWN = '#2ecc71'
COLOR_FLAT = '#95a5a6'
COLOR_ALERT = '#ff5555'
COLOR_TRIGGERED = '#00e676'  # 预警触发荧光绿
COLOR_CLOSED = '#4a7fb5'     # 休市：既不是故障红也不是正常绿，避免和「卡住不更新」混淆

# 双主题
THEME_DARK = {
    'bg': '#1a1a2e',
    'bg_light': '#252540',
    'text': '#ffffff',
    'text_dim': '#aaaaaa',
    'border': '#3a3a55',
    'default_card': '#1a1a2e',
}
THEME_LIGHT = {
    'bg': '#f5f5f5',
    'bg_light': '#e8e8e8',
    'text': '#1a1a1a',
    'text_dim': '#666666',
    'border': '#cccccc',
    'default_card': '#ffffff',
}

# 当前主题（启动时默认深色）
_current_theme = 'dark'
_theme = THEME_DARK

def get_color(key):
    """获取当前主题颜色"""
    return _theme.get(key, THEME_DARK[key])

def set_theme(theme_name):
    """切换主题: 'dark' 或 'light'"""
    global _current_theme, _theme
    _current_theme = theme_name
    _theme = THEME_DARK if theme_name == 'dark' else THEME_LIGHT

def get_current_theme():
    return _current_theme

# 兼容性: 保留 COLOR_BG 等名称但改为动态函数调用
# 由于代码中大量使用 f'{COLOR_BG}' 拼接，这里用属性对象保持兼容
class _ColorProxy:
    """代理对象，str()时返回当前主题对应颜色"""
    def __init__(self, key):
        self.key = key
    def __str__(self):
        return get_color(self.key)
    def __repr__(self):
        return get_color(self.key)
    def __format__(self, format_spec):
        return get_color(self.key)

COLOR_BG = _ColorProxy('bg')
COLOR_BG_LIGHT = _ColorProxy('bg_light')
COLOR_TEXT = _ColorProxy('text')
COLOR_TEXT_DIM = _ColorProxy('text_dim')
COLOR_BORDER = _ColorProxy('border')
COLOR_DEFAULT_CARD = _ColorProxy('default_card')

CRITICAL_THRESHOLD = 0.01

# 方向映射：中文显示 ↔ 英文存储
DIR_LABELS = {'below': '跌破', 'above': '涨破', 'both': '双向'}
DIR_VALUES = {'跌破': 'below', '涨破': 'above', '双向': 'both'}
PCT_DIR_LABELS = {'below': '跌', 'above': '涨', 'both': '双向'}
PCT_DIR_VALUES = {'跌': 'below', '涨': 'above', '双向': 'both'}


def check_pct_alert(change_pct, target_pct, pct_dir):
    """单日涨跌幅预警的唯一判定入口（QuoteWorker 与 QuoteCard 共用）。

    口径约定：用户填正数 3 表示「3%」，方向由 pct_dir 决定 ——
      below = 跌幅达到、above = 涨幅达到、both = 涨跌任一达到。

    返回 (是否触发, 方向中文)。

    为什么要有这个函数：原先判定逻辑在 _check_pct_alert 与 QuoteCard.set_data
    里各写了一遍，且 below 分支写成 `change_pct <= target_pct`（没取负），
    用户填 3 时 `change_pct <= 3` 连「涨 1%」都会命中 —— 误触发。
    抽成单一入口后口径只有一处，不会再分叉。
    """
    if change_pct is None or target_pct is None:
        return False, ''
    abs_target = abs(target_pct)
    if pct_dir == 'below':
        if change_pct <= -abs_target:          # 跌幅达到阈值（填正数 3 表示跌 3%）
            return True, '跌'
    elif pct_dir == 'above':
        if change_pct >= abs_target:           # 涨幅达到阈值
            return True, '涨'
    elif abs(change_pct) >= abs_target:        # both/未知：涨跌任一达到
        return True, '涨' if change_pct >= 0 else '跌'
    return False, ''


def check_price_alert(price, target, direction):
    """目标价预警的唯一判定入口（QuoteWorker 与 QuoteCard 共用）。

    方向约定：below=跌破, above=涨破, both=双向。
    返回 (是否触发, 方向中文)。

    原先 _check_alert 与 QuoteCard.set_data 里各写一遍 `price <= target` 判定，
    两处口径可能再次分叉；抽成单一入口后判定逻辑只有一处。
    """
    if price is None or target is None:
        return False, ''
    if direction in ('below', 'both') and price <= target:
        return True, DIR_LABELS.get('below', '跌破')
    if direction in ('above', 'both') and price >= target:
        return True, DIR_LABELS.get('above', '涨破')
    return False, ''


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
                with open(bundled, 'r', encoding='utf-8-sig') as src:
                    data = json.load(src)
                with open(CONFIG_FILE, 'w', encoding='utf-8-sig') as dst:
                    json.dump(data, dst, ensure_ascii=False, indent=2)
                print(f'[Config] 已释放默认配置到 {CONFIG_FILE}')
            except Exception as e:
                print(f'[Config] 释放默认配置失败: {e}')

    try:
        with open(CONFIG_FILE, 'r', encoding='utf-8-sig') as f:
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
        """线程安全地读 K 线缓存（返回 (timestamp, klines) 或 None）"""
        with self._kline_lock:
            return self.kline_cache.get(key)

    def _kline_put(self, key, klines):
        """线程安全地写 K 线缓存，并做无界增长防护（超过上限淘汰最久未访问）"""
        with self._kline_lock:
            self.kline_cache[key] = (time.time(), klines)
            if len(self.kline_cache) > 600:
                oldest = min(self.kline_cache, key=lambda k: self.kline_cache[k][0])
                self.kline_cache.pop(oldest, None)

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
                quote_ts = _finite_float(q.get('quote_ts'))
                quote_update = (
                    datetime.datetime.fromtimestamp(quote_ts).strftime('%H:%M:%S')
                    if quote_ts is not None else now_str
                )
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

                # 部分接口会在行情里附带 K 线，直接预填缓存供悬停即时显示
                klines = q.get('klines', [])
                if klines:
                    self._kline_put(code, klines)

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
                    'klines': klines,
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
                latest_update = datetime.datetime.fromtimestamp(
                    latest_quote_ts).strftime('%H:%M:%S')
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
                    # 缓存键用配置里的原样代码（卡片按它取），请求用归一化后的代码
                    alpaca_history.get_kline(
                        normalize_us_symbol(code) or code, '1min', 60),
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
# K线悬浮图（鼠标悬停显示1分钟K线）
# ============================================================
KLINE_SIZES = {
    'small':  (320, 180),   # 小（默认）
    'medium': (640, 360),   # 中（长宽各×2）
    'large':  (960, 540),   # 大（长宽各×3）
}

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


def compute_kline_axis(high, low, close, decimals):
    """计算 K 线纵轴：按 tick 整数倍取步长，等分 5 段。

    参数:
      high/low: 当前可见K线的最高价/最低价
      close:    最新收盘价，用于决定余量留在上方还是下方
      decimals: 价格小数位（股票/指数 2，基金/ETF 3）

    返回:
      (axis_min, axis_max, labels, divisions)
      labels 从上到下共 divisions+1 个刻度文本；divisions 为实际显示的份数。
      整行都没有K线的空行会被剔除，剩余行重新占满绘图高度（5份 → 4份…）。

    规则:
      1. 步长向上取整到 1 个最小变动单位（股票 1 分、基金 0.1 分），
         保证每条网格线的值都落在整数分上；
      2. 5 段总跨度与真实波幅的差额（不足 5 个 tick）整块留在上方或下方：
         当前价靠近上沿 → 空在上方，靠近下沿 → 空在下方，给走势留预判空间；
      3. 若某一整行完全没有K线，该行不显示，显示份数相应减少。
    """
    tick = 10 ** (-decimals)
    data_lo = math.floor(low / tick)
    data_hi = math.ceil(high / tick)
    span_ticks = data_hi - data_lo
    try:
        close = float(close)
    except (TypeError, ValueError):
        close = (low + high) / 2

    if span_ticks <= 0:
        # 平盘/只有一根K线：固定 1 tick 步长，把价格放在中间，避免贴边
        step_ticks = 1
        bottom_tick = data_lo - 2
        top_tick = bottom_tick + step_ticks * 5
        divisions = 5
        axis_min = bottom_tick * tick
        axis_max = top_tick * tick
        labels = [f'{((top_tick - step_ticks * i) * tick):.{decimals}f}'
                  for i in range(divisions + 1)]
        return axis_min, axis_max, labels, divisions

    step_ticks = max(1, math.ceil(span_ticks / 5))
    if close >= (low + high) / 2:
        bottom_tick = data_lo
        top_tick = data_lo + step_ticks * 5
    else:
        top_tick = data_hi
        bottom_tick = data_hi - step_ticks * 5

    # 5等分定位不变；整行都落在真实价格区间之外（该行没有任何K线）时，
    # 该行不再显示：把上下边界收缩到真正有K线的行，剩余行重新占满绘图区。
    # 例如原来 5 份里有 1 份全空 → 实际显示 4 份；波动更小则继续减少。
    # 注意：K线只是擦到行的边界不算占用该行，否则贴着最低/最高价的那一行
    # 会被误判为有数据，看起来整行空白却仍显示。
    occupied = []
    for i in range(5):
        upper_tick = top_tick - step_ticks * i
        lower_tick = upper_tick - step_ticks
        if lower_tick >= data_hi or upper_tick <= data_lo:
            continue    # 整行在最高价之上 / 最低价之下 → 空行，丢弃
        occupied.append(i)
    if not occupied:
        # 极端情况（如平盘）：所有行内部都没有K线，保留包含当前价的那一行
        close_tick = int(round(close / tick))
        for i in range(5):
            upper_tick = top_tick - step_ticks * i
            lower_tick = upper_tick - step_ticks
            if lower_tick <= close_tick <= upper_tick:
                occupied = [i]
                break
        else:
            occupied = [2]
    first, last = occupied[0], occupied[-1]
    display_top = top_tick - step_ticks * first
    display_bottom = top_tick - step_ticks * (last + 1)
    divisions = max(1, int(round((display_top - display_bottom) / step_ticks)))

    axis_min = display_bottom * tick
    axis_max = display_top * tick
    labels = [f'{((display_top - step_ticks * i) * tick):.{decimals}f}'
              for i in range(divisions + 1)]
    return axis_min, axis_max, labels, divisions


# ============================================================
# 屏幕颜色采样检测器
# ============================================================
class _ScreenColorDetector:
    """采样软件窗口周围桌面区域的像素亮度，判断深浅"""

    def __init__(self, window):
        self.window = window

    def detect(self):
        """返回 'dark' 或 'light'"""
        try:
            import random
            screen = self.window.screen()
            if not screen:
                return 'dark'
            geo = screen.geometry()
            pixmap = screen.grabWindow(0, geo.x(), geo.y(), geo.width(), geo.height())
            img = pixmap.toImage()
            win_geo = self.window.geometry()
            samples = []
            for _ in range(200):
                side = random.choice(['top', 'bottom', 'left', 'right'])
                if side == 'top':
                    x = random.randint(win_geo.left(), max(win_geo.left(), win_geo.right()))
                    y = random.randint(max(0, win_geo.top() - 30), max(0, win_geo.top() - 5))
                elif side == 'bottom':
                    x = random.randint(win_geo.left(), max(win_geo.left(), win_geo.right()))
                    y = random.randint(win_geo.bottom() + 5, min(geo.height(), win_geo.bottom() + 30))
                elif side == 'left':
                    x = random.randint(max(0, win_geo.left() - 30), max(0, win_geo.left() - 5))
                    y = random.randint(win_geo.top(), max(win_geo.top(), win_geo.bottom()))
                else:
                    x = random.randint(win_geo.right() + 5, min(geo.width(), win_geo.right() + 30))
                    y = random.randint(win_geo.top(), max(win_geo.top(), win_geo.bottom()))
                if 0 <= x < img.width() and 0 <= y < img.height():
                    pixel = img.pixelColor(x, y)
                    samples.append(pixel.lightness())
            if not samples:
                return 'dark'
            avg = sum(samples) / len(samples)
            return 'light' if avg > 128 else 'dark'
        except Exception:
            return 'dark'


# ============================================================
# K线悬浮图
# ============================================================
class KlineTooltip(QWidget):
    """K线悬浮图窗口（无边框、置顶、可接收鼠标）

    鼠标交互（为什么不再穿透）：
      图为大尺寸时会大面积悬在悬浮窗外的桌面上，穿透状态下用户对着图
      双击时点击落到桌面，应用毫无反应 —— 即"双击关不掉"的根源。
      改为可接收鼠标后：
        - 双击图 = 双击悬浮窗，关闭整个应用（走主窗口 closeEvent 完整清理）
        - 鼠标移出图 → 自动隐藏（与卡片悬停行为衔接）
        - 单击不做任何事（不抢焦点，不改变显示状态）
    """

    def __init__(self, size_key='small', main_window=None):
        super().__init__()
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowDoesNotAcceptFocus   # 点击图时不抢主窗口焦点
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        # 主窗口引用用于双击关闭；下划线前缀，避免被外部遍历
        self._main_window = main_window
        w, h = KLINE_SIZES.get(size_key, KLINE_SIZES['small'])
        self.setFixedSize(w, h)

        self.code = ''
        self.name = ''
        self.klines = []
        self.period = '1min'
        self.ref_close = None

    def mouseDoubleClickEvent(self, event):
        """双击K线图 = 关闭整个应用（与双击悬浮窗本体等效）"""
        if event.button() == Qt.LeftButton and self._main_window is not None:
            event.accept()
            self._main_window.close()
        else:
            super().mouseDoubleClickEvent(event)

    def leaveEvent(self, event):
        """鼠标离开K线图: 自动隐藏"""
        self.hide()
        super().leaveEvent(event)

    def set_data(self, code, name, klines, ref_close=None, period='1min'):
        self.code = code
        self.name = name
        self.klines = klines
        self.ref_close = ref_close
        self.period = period
        self.update()

    def _price_fmt(self, price):
        """根据代码返回格式化后的价格字符串（统一走 price_alert 口径）。"""
        return format_price(self.code, price)

    def _change_pct(self):
        """涨跌幅相对基准价，而不是首根开盘价。

        分时优先用行情里的昨收；日K/周K用上一根收盘；都缺失时才退回首根开盘，
        避免把「今天开盘以来涨幅」误当成「相对昨收涨跌幅」。
        """
        if not self.klines:
            return 0.0
        last_close = self.klines[-1].get('close')
        reference = None
        if self.period == '1min':
            reference = self.ref_close
        if reference is None and len(self.klines) > 1:
            reference = self.klines[-2].get('close')
        if reference is None:
            reference = self.klines[0].get('open')
        try:
            reference = float(reference)
            last_close = float(last_close)
        except (TypeError, ValueError):
            return 0.0
        if reference <= 0 or not math.isfinite(reference) or not math.isfinite(last_close):
            return 0.0
        return (last_close - reference) / reference * 100

    @property
    def size_key(self):
        w, h = self.width(), self.height()
        for key, (sw, sh) in KLINE_SIZES.items():
            if w == sw and h == sh:
                return key
        return 'small' 

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)

        # 背景
        bg_color = QColor(get_color('bg'))
        bg_color.setAlpha(245)
        p.setBrush(QBrush(bg_color))
        p.setPen(QPen(QColor(get_color('border')), 1))
        p.drawRoundedRect(0, 0, self.width(), self.height(), 8, 8)

        if not self.klines:
            p.setPen(QColor(get_color('text_dim')))
            p.setFont(QFont('Microsoft YaHei UI', 9))
            p.drawText(self.rect(), Qt.AlignCenter, '暂无K线数据')
            p.end()
            return

        # 标题: 名称 + 代码 + 最新价
        last = self.klines[-1]
        p.setPen(QColor(get_color('text')))
        p.setFont(QFont('Microsoft YaHei UI', 9, QFont.Bold))
        title = f'{self.name}  {self.code}  {self._price_fmt(last["close"])}'
        p.drawText(10, 16, title)

        # 涨跌幅相对昨收/上一根收盘（见 _change_pct），不再用首根开盘价。
        pct = self._change_pct()
        pct_color = QColor(COLOR_UP) if pct >= 0 else QColor(COLOR_DOWN)
        pct_str = f'{pct:+.2f}%'
        p.setPen(pct_color)
        fm = p.fontMetrics()
        title_w = fm.horizontalAdvance(title)
        p.drawText(10 + title_w + 8, 16, pct_str)

        # K线绘制区域
        x0, y0 = 10, 26
        w = self.width() - 20
        h = self.height() - 42

        # 价格范围：纵轴上下界取当前可见K线的最高价/最低价
        max_price = max(k['high'] for k in self.klines)
        min_price = min(k['low'] for k in self.klines)

        # 纵轴刻度：步长取「整数分」并等分 5 段，余量按当前价位置留上/下。
        # 股票/指数按 1 分对齐，基金/ETF 按 0.1 分对齐（见 compute_kline_axis）。
        # divisions 为最终显示的份数：整行无K线的空行已被剔除并重新占满高度。
        decimals = price_decimals(self.code)
        axis_min, axis_max, axis_labels, divisions = compute_kline_axis(
            max_price, min_price, self.klines[-1].get('close'), decimals)
        price_range = axis_max - axis_min

        # 刻度文字放右侧独立列，避免压在蜡烛上；先测量最宽标签再让出空间，
        # 保证 small(320px) 窗口下 K 线仍有足够绘制宽度。
        p.setFont(QFont('Microsoft YaHei UI', 7))
        fm = p.fontMetrics()
        label_w = max(fm.horizontalAdvance(t) for t in axis_labels) + 4
        chart_w = max(10, w - label_w - 4)

        n = len(self.klines)
        # 浮点步长全量压缩：分时已是当天全量数据(~240根)，原先固定
        # 2px蜡烛+1px间隔在 small(320px) 宽度下只能画 ~100 根，画不下全天。
        # 改为步长 = 绘制区宽 / n 自适应，蜡烛宽度最小压到 1px；
        # 少量数据（日K/周K 60根）时步长变大，蜡烛自动变宽，行为与原先一致
        step = chart_w / n if n else 1.0
        bar_w = max(1, int(step) - 1)

        def price_to_y(price):
            return y0 + h - (price - axis_min) / price_range * h

        # 横向网格线先画、垫在K线下方：浅色虚线，不遮挡蜡烛主体。
        # 空行已在 compute_kline_axis 中剔除，这里按最终份数等分绘图高度。
        grid_color = QColor(get_color('text_dim'))
        grid_color.setAlpha(90)
        p.setPen(QPen(grid_color, 1, Qt.DashLine))
        for i in range(divisions + 1):
            gy = int(round(y0 + h * i / divisions))
            p.drawLine(x0, gy, x0 + chart_w, gy)

        # 画K线
        for i, k in enumerate(self.klines):
            x = x0 + int(i * step)          # 浮点步长取整落位，保证最后
            open_y = price_to_y(k['open'])   # 一根不越出右边界
            close_y = price_to_y(k['close'])
            high_y = price_to_y(k['high'])
            low_y = price_to_y(k['low'])

            if k['close'] >= k['open']:
                color = QColor(COLOR_UP)   # 红涨
            else:
                color = QColor(COLOR_DOWN)  # 绿跌

            p.setPen(QPen(color, 1))
            # 影线
            cx = x + bar_w // 2
            p.drawLine(cx, int(high_y), cx, int(low_y))
            # 实体
            body_top = int(min(open_y, close_y))
            body_h = max(1, int(abs(close_y - open_y)))
            p.setBrush(QBrush(color))
            p.drawRect(x, body_top, bar_w, body_h)

        # 纵轴刻度值（右侧）：顶部标签贴线下方、底部标签贴线上方，
        # 避免与标题行、底部时间行重叠；中间标签垂直居中于网格线。
        p.setPen(QColor(get_color('text_dim')))
        line_h = fm.height()
        label_x = x0 + chart_w + 4
        for i, text in enumerate(axis_labels):
            gy = y0 + h * i / divisions
            if i == 0:
                top = gy + 1
            elif i == divisions:
                top = gy - line_h - 1
            else:
                top = gy - line_h / 2
            p.drawText(QRect(int(label_x), int(top), label_w, line_h),
                       Qt.AlignRight | Qt.AlignVCenter, text)

        # 时间标注
        if n > 0:
            p.drawText(x0, self.height() - 6, self.klines[0]['time'])
            last_time = self.klines[-1]['time']
            tw = p.fontMetrics().horizontalAdvance(last_time)
            p.drawText(self.width() - 10 - tw, self.height() - 6, last_time)

        p.end()


# ============================================================
# 行情卡片 Widget（1/3 宽度紧凑版）
# ============================================================
# 卡片单行的硬需求宽度：name 70 + market 16 + price 70 + change 52 + time 40
#   + 4 段间距 16 + 卡片左右边距 8 = 272。
# 窗口要再让出 12 外边距 + 4 容器边框 + 4 列表边距 ≈ 292 才放得下时间列。
# 窗口最小仍是 200：放不下时由 _apply_time_column_visibility 整列隐藏。
CARD_TIME_MIN_WINDOW_WIDTH = 292


class QuoteCard(QFrame):
    """紧凑行情卡片（窗口宽度 1/3）

    颜色规则：
      - 默认：深色背景
      - 触发预警（目标价 or 涨跌幅）：绿色稳定显示
    """

    def __init__(self, code, name, parent=None):
        super().__init__(parent)
        self.code = code
        self.name = name
        self._triggered = False
        self._stale = False

        self.setObjectName('quoteCard')
        self.setFixedHeight(24)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 1, 4, 1)
        layout.setSpacing(4)

        # 名称（截断显示 + 悬停显示完整）
        self.name_label = QLabel(name)
        self.name_label.setFixedWidth(70)
        self.name_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.name_label.setStyleSheet(
            f'color: {get_color("text")}; font-size: 10px; font-weight: 600;'
        )
        self._update_name_elided()
        layout.addWidget(self.name_label)

        # 市场标签
        self.market_label = QLabel('')
        self.market_label.setFixedWidth(16)
        self.market_label.setAlignment(Qt.AlignCenter)
        self.market_label.setStyleSheet(
            f'color: {get_color("text_dim")}; font-size: 8px;'
            f'border: 1px solid {get_color("border")}; border-radius: 2px;'
        )
        layout.addWidget(self.market_label)

        # 价格（固定宽度 + 右对齐）
        self.price_label = QLabel('--')
        self.price_label.setFixedWidth(70)
        self.price_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.price_label.setStyleSheet(
            f'color: {get_color("text")}; font-size: 12px; font-weight: 700;'
        )
        layout.addWidget(self.price_label)

        # 涨跌幅（固定宽度 + 右对齐）
        self.change_label = QLabel('')
        self.change_label.setFixedWidth(52)
        self.change_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.change_label.setStyleSheet(
            f'color: {COLOR_FLAT}; font-size: 10px; font-weight: 600;'
        )
        layout.addWidget(self.change_label)

        # 弹性占位：把更新时间顶到卡片右缘。这里原先是个恒空的 status_label
        # （预警只以绿底表达、不显示文字），标签本身只剩布局职责，改用显式 stretch。
        layout.addStretch(1)

        # 更新时间（HH:MM；秒留给底栏和 tooltip，这里 48px 会让单行放不下）
        self.time_label = QLabel('')
        self.time_label.setFixedWidth(40)
        self.time_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.time_label.setStyleSheet(f'color: {get_color("text_dim")}; font-size: 8px;')
        layout.addWidget(self.time_label)

        self._apply_default_style()

        # K线悬浮图: hover防抖定时器（用QTimer实例，便于stop）
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.timeout.connect(self._request_kline)
        self.setMouseTracking(True)
        # 不在构造时常驻开启 WA_Hover（持续产生 hover 事件有开销），
        # 改为进入卡片时开启、离开时关闭（见 enterEvent/leaveEvent）。
        # 周期按钮自身的 WA_Hover 保留，用于 hover 切换 K 线周期。

        # K线周期切换按钮（浮动在卡片右侧内容上方，不占布局空间）
        self._period_buttons = {}
        self._period_active = '1min'
        for period, text in [('1min', '分时'), ('daily', '日K'), ('weekly', '周K')]:
            btn = QLabel(text, self)
            btn.setFixedHeight(14)
            btn.setFixedWidth(28)
            btn.setAlignment(Qt.AlignCenter)
            btn.setStyleSheet(self._period_btn_style(period == '1min'))
            btn.setAttribute(Qt.WA_Hover, True)
            btn.setMouseTracking(True)
            btn.installEventFilter(self)
            btn.setVisible(False)
            self._period_buttons[period] = btn

    def _period_btn_style(self, active):
        """周期按钮样式: active=当前选中(高亮) / inactive=普通"""
        if active:
            return (f'color: {COLOR_DOWN}; font-size: 8px; font-weight: 600;'
                    f'background: {get_color("border")};'
                    f'border: 1px solid {COLOR_DOWN}; border-radius: 2px;')
        return (f'color: {get_color("text")}; font-size: 8px;'
                f'background: {get_color("bg_light")};'
                f'border: 1px solid {get_color("border")}; border-radius: 2px;')

    def _show_period_buttons(self):
        """定位并显示周期切换按钮（浮在卡片左侧名称之后，不额外占地方）"""
        self._period_active = '1min'
        # 起始位置：名称(70) + 市场(16) + 边距(4+4) 之后
        x = 4 + 70 + 4 + 16 + 4
        for period in ['1min', 'daily', 'weekly']:
            btn = self._period_buttons[period]
            btn.setStyleSheet(self._period_btn_style(period == '1min'))
            btn.move(x, 5)
            btn.raise_()
            btn.setVisible(True)
            x += 30

    def enterEvent(self, event):
        """鼠标进入卡片: 300ms防抖后请求K线，并显示周期按钮"""
        # 进入时才开启 WA_Hover，减少非悬停态下的 hover 事件处理开销
        self.setAttribute(Qt.WA_Hover, True)
        self._hover_timer.start(300)
        self._show_period_buttons()
        super().enterEvent(event)

    def leaveEvent(self, event):
        """鼠标离开卡片: 取消请求并隐藏K线图和按钮

        特例: 光标已移入K线悬浮图矩形内时保持图显示 —— 否则图会在鼠标
        移向它的瞬间随本事件消失，"双击K线图关闭应用"永远点不到。
        鼠标离开图时由 KlineTooltip.leaveEvent 自行隐藏。
        """
        # 离开时关闭 WA_Hover，hover 开销只在悬停期间承担
        self.setAttribute(Qt.WA_Hover, False)
        self._hover_timer.stop()
        for btn in self._period_buttons.values():
            btn.setVisible(False)
        win = self.window()
        tip = getattr(win, '_kline_tooltip', None)
        if tip is not None and tip.isVisible() \
                and tip.frameGeometry().contains(QCursor.pos()):
            pass    # 光标进入K线图区域，图保持显示
        elif hasattr(win, 'hide_kline_tooltip'):
            win.hide_kline_tooltip()
        super().leaveEvent(event)

    def eventFilter(self, obj, event):
        """处理周期按钮的 hover: 指向哪个按钮就切换到对应周期K线"""
        from PySide6.QtCore import QEvent
        if event.type() == QEvent.HoverEnter:
            for period, btn in self._period_buttons.items():
                if obj == btn:
                    self._period_active = period
                    for p, b in self._period_buttons.items():
                        b.setStyleSheet(self._period_btn_style(p == period))
                    self._request_kline_with_period(period)
                    return True
        elif event.type() == QEvent.HoverLeave:
            for btn in self._period_buttons.values():
                if obj == btn:
                    # 离开按钮时保持当前 active 高亮
                    for p, b in self._period_buttons.items():
                        b.setStyleSheet(self._period_btn_style(p == self._period_active))
                    return True
        return super().eventFilter(obj, event)

    def _request_kline(self):
        """请求该股票的分时K线（默认1分钟）"""
        win = self.window()
        if hasattr(win, 'show_kline_for_card'):
            win.show_kline_for_card(self.code, self.name, QCursor.pos(), '1min')

    def _request_kline_with_period(self, period):
        """请求对应周期的K线（从缓存取，零延迟）"""
        win = self.window()
        if hasattr(win, 'show_kline_for_card'):
            win.show_kline_for_card(self.code, self.name, QCursor.pos(), period)

    def _update_name_elided(self):
        """截断长名称显示"""
        from PySide6.QtGui import QFontMetrics
        fm = QFontMetrics(self.name_label.font())
        elided = fm.elidedText(self.name, Qt.ElideRight, self.name_label.width() - 4)
        self.name_label.setText(elided)

    def _apply_default_style(self):
        self._triggered = False
        self.setStyleSheet(
            f'#quoteCard {{'
            f'  background: {get_color("default_card")};'
            f'  border: 1px solid {get_color("border")};'
            f'  border-radius: 6px;'
            f'}}'
            f'QLabel {{ background: transparent; color: {get_color("text")}; }}'
        )
        self.update()

    def _apply_triggered_style(self):
        self._triggered = True
        # 触发态背景/边框统一由 paintEvent 绘制，这里不再设置背景色与边框，
        # 避免「样式表背景」与「paintEvent 重绘」双重绘制导致覆盖/闪烁。
        # 仅保留标签文字色（黑）的样式。
        self.setStyleSheet(
            f'#quoteCard {{ border: none; }}'
            f'QLabel {{ background: transparent; color: #000000; }}'
        )
        self.update()

    def paintEvent(self, event):
        """重写paintEvent确保触发时整个卡片背景完全覆盖"""
        if self._triggered:
            from PySide6.QtGui import QPainter, QColor, QPen, QBrush
            from PySide6.QtCore import QRectF
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            rect = QRectF(self.rect()).adjusted(1, 1, -1, -1)
            # 填充背景
            p.setBrush(QBrush(QColor(COLOR_TRIGGERED)))
            p.setPen(Qt.NoPen)
            p.drawRoundedRect(rect, 6, 6)
            # 白色边框
            p.setPen(QPen(QColor('#ffffff'), 2))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(rect, 6, 6)
            p.end()
        super().paintEvent(event)

    def set_data(self, data):
        price = data.get('price')
        change_pct = data.get('change_pct')
        target = data.get('target')
        direction = data.get('direction', 'below')
        target_pct = data.get('target_pct')
        pct_dir = data.get('pct_dir', 'below')
        position = data.get('position', '')
        note = data.get('note', '')
        last_update = data.get('last_update', '')
        name = data.get('name', self.name)

        # 更新名称（如有变化）
        if name != self.name:
            self.name = name
            self._update_name_elided()

        # 货币符号：A股显示人民币，美股显示美元
        currency_symbol = '$' if is_us_symbol(self.code) else '¥'

        if price is not None:
            self.price_label.setText(f'{currency_symbol}{format_price(self.code, price)}')
        else:
            self.price_label.setText('--')

        # 涨跌幅
        if change_pct is not None:
            color = COLOR_UP if change_pct > 0 else (COLOR_DOWN if change_pct < 0 else COLOR_FLAT)
            sign = '+' if change_pct > 0 else ''
            self.change_label.setText(f'{sign}{change_pct:.2f}%')
            self.change_label.setStyleSheet(
                f'color: {color}; font-size: 10px; font-weight: 600;'
            )
        else:
            self.change_label.setText('')

        # 触发判断：目标价 OR 涨跌幅。触发与否只以卡片绿底表达，不显示预警文字。
        triggered = False
        stale = bool(data.get('stale'))

        if not stale and target is not None and price is not None:
            # 判定口径与 QuoteWorker 共用模块级 check_price_alert，避免两处分叉
            hit, _ = check_price_alert(price, target, direction)
            triggered = hit

        if not stale and not triggered and target_pct is not None and change_pct is not None:
            # 判定口径与 QuoteWorker 共用同一函数，避免两处逻辑再次分叉
            pct_hit, _ = check_pct_alert(
                change_pct, target_pct, data.get('pct_dir', 'both')
            )
            triggered = pct_hit

        # 只在状态变化时切换样式
        if triggered and not self._triggered:
            self._apply_triggered_style()
        elif not triggered and self._triggered:
            self._apply_default_style()

        # 市场标签：A股显示「A」，美股显示「US」
        self.market_label.setText('US' if is_us_symbol(self.code) else 'A')
        self.market_label.setStyleSheet(
            f'color: {get_color("text_dim")}; font-size: 9px;'
            f'border: 1px solid {get_color("border")}; border-radius: 2px;'
        )

        # 卡片自己的更新时间：之前只读不走，卡片永远没有「上次成功更新」的时间。
        self._stale = bool(data.get('stale'))
        stamp = str(last_update or '--')
        # 单行只有 40px 放时间，秒挤不进去；完整 HH:MM:SS 留在 tooltip 和底栏
        self.time_label.setText(stamp[:5])
        self.time_label.setToolTip(
            ('非交易时段收盘价（不参与预警）' if self._stale
             else '最近一次成功取数时间') + f'  {stamp}'
        )
        if self._stale:
            self.time_label.setStyleSheet(f'color: {COLOR_FLAT}; font-size: 8px;')
        else:
            self.time_label.setStyleSheet(
                f'color: {get_color("text_dim")}; font-size: 8px;'
            )
        self._apply_price_style()

        # position / note 一直只存不显示。卡片名称是截断渲染的，悬停这里同时补全名。
        lines = [f'{self.name}  {self.code}']
        if position:
            lines.append(f'持仓: {position}')
        if note:
            lines.append(f'备注: {note}')
        self.name_label.setToolTip('\n'.join(lines))

    def _apply_price_style(self):
        """非实时价（收盘价/停止更新）置灰，避免用户把整晚不动的旧价当成实时价。

        主题切换也要走这里，否则换肤会把灰掉的价格刷回正常色。
        """
        color = COLOR_FLAT if self._stale else get_color('text')
        self.price_label.setStyleSheet(
            f'color: {color}; font-size: 12px; font-weight: 700;'
        )

    def set_time_visible(self, visible):
        """窄窗口下整列隐藏更新时间。

        水平滚动条是关掉的，放不下时切掉半截比干净地不显示更糟。
        """
        self.time_label.setVisible(bool(visible))

    def _on_theme_changed(self):
        """主题切换时刷新所有标签颜色"""
        self.name_label.setStyleSheet(
            f'color: {get_color("text")}; font-size: 10px; font-weight: 600;'
        )
        self._apply_price_style()
        self.time_label.setStyleSheet(f'color: {get_color("text_dim")}; font-size: 8px;')
        # 市场标签
        self.market_label.setStyleSheet(
            f'color: {get_color("text_dim")}; font-size: 9px;'
            f'border: 1px solid {get_color("border")}; border-radius: 2px;'
        )
        # 重新应用卡片样式
        if self._triggered:
            self._apply_triggered_style()
        else:
            self._apply_default_style()
        self._update_name_elided()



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


class _StockResolveThread(QThread):
    """在后台线程查询股票代码，避免阻塞UI事件循环"""
    finished_resolve = Signal(list)  # 传递候选列表 [(code, name), ...]

    def __init__(self, input_text):
        super().__init__()
        self.input_text = input_text

    def run(self):
        candidates = []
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
        self._build_ui()
        self._load_table()
        # 监听代码单元格变化，自动解析名称
        self.table.cellChanged.connect(self._on_code_changed)
        self._block_signals = False  # 防止信号循环
        self._resolve_thread = None  # 异步查询线程引用
        self._resolve_generations = {}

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
            for label_item, data_val in zip(labels, items):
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
                self.table.removeRow(row)
                return

    def _on_code_changed(self, row, col):
        """代码列变化→解析名称；名称列输入（代码还为空）→反查代码"""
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
                request_key = id(code_item)
                self._resolve_generations[request_key] = (
                    self._resolve_generations.get(request_key, 0) + 1)
            return

        if col == 1:
            # 只在代码为空时反查（新增股票场景）；已有代码说明是手动改名称，不打扰
            code_item = self.table.item(row, 0)
            if code_item is None:
                return
            if code_item.text().strip():
                # 手动改名称时，使该行尚未返回的代码解析失效，避免旧结果覆盖新名称。
                request_key = id(code_item)
                self._resolve_generations[request_key] = (
                    self._resolve_generations.get(request_key, 0) + 1)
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
        generation = self._resolve_generations.get(request_key, 0) + 1
        self._resolve_generations[request_key] = generation
        th = _StockResolveThread(text)
        th._generation = generation
        th._request_key = request_key
        th._row = row
        th._item = target_item
        th._name_item = name_item
        th.finished_resolve.connect(lambda cands, t=th: self._on_resolve_done(cands, t))
        self._resolve_thread = th
        # 保住仍在跑的线程引用（PySide6 不会替运行中的 QThread 兜住 Python 引用）
        self._resolve_threads = [t for t in getattr(self, '_resolve_threads', []) if t.isRunning()]
        self._resolve_threads.append(th)
        th.start()

    def _on_resolve_done(self, candidates, thread):
        """异步查询完成回调(在主线程执行)；只写发起这次查询的那一行"""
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
            if not code:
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

            name = name_item.text().strip() if name_item else code

            target = None
            target_text = target_item.text().strip() if target_item else ''
            if target_text:
                target = _finite_float(target_text)
                if target is None or target <= 0:
                    errors.append(f'{row_label}：目标价「{target_text}」必须是大于 0 的数字')
                    continue

            target_pct = None
            target_pct_text = pct_target_item.text().strip() if pct_target_item else ''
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
            position = pos_combo.currentText() if pos_combo else ''
            note = note_item.text().strip() if note_item else ''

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
        # Alpaca：只同步开关状态。凭证由勾选时的弹窗加密写入（api_key_enc/secret_enc），
        # 这里不能重建整个 alpaca 段，否则会把密文凭证字段覆盖丢失
        if not isinstance(self.config.get('alpaca'), dict):
            self.config['alpaca'] = {}
        self.config['alpaca']['enabled'] = self.us_enable_check.isChecked()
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
        self._move_to_bottom_right()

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
        self.setStyleSheet(f'FloatingWindow {{ background: transparent; }}')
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
        if event.button() == Qt.LeftButton:
            if self.container.underMouse() or self.childAt(event.pos()) is None:
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                event.accept()

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._drag_offset is not None and event.buttons() & Qt.LeftButton:
            # 钳制在屏幕内：拖出边界后既看不见也点不到（双击关闭也够不着），
            # 而托盘「显示」只是 show()，窗口等于找不回
            self.move(self._clamp_into_screen(event.globalPosition().toPoint() - self._drag_offset))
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
        QTimer.singleShot(0, self._move_to_bottom_right)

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

        menu = QMenu()
        show_action = QAction('显示悬浮窗', menu)
        show_action.triggered.connect(self.show)
        quit_action = QAction('退出', menu)
        quit_action.triggered.connect(self.close)
        menu.addAction(show_action)
        menu.addSeparator()
        menu.addAction(quit_action)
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

        # 300 而不是 280：卡片单行含更新时间需要 292，280 会让它一上线就被裁掉
        self.resize(300, total_h)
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
        self.source_label.setStyleSheet(f'color: {get_color("text_dim")}; font-size: 8px;')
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
            if not old.wait(2000):
                # 旧线程还卡在一次取数里。此时直接 start_monitor() 会被它的
                # isRunning() 守卫挡掉，新线程永远建不起来 —— 行情从此永久停更。
                print('[Monitor] 旧取数线程 2 秒内未退出，等它真正结束后自动重启')
                old.finished.connect(self._restart_monitor)
        self._rebuild_cards()
        if was_running:
            # 没等到退出时已挂 finished→_restart_monitor，由它负责重启
            if old.isFinished():
                self.start_monitor()
        else:
            # 线程早已死掉/还没启动过（状态红点）：只重建卡片的话，用户改完设置
            # 看到的是新股票列表配旧行情，且要再等 5 秒自愈才动。立即拉起。
            self._restart_monitor()

    def _apply_alpaca_config(self):
        """把 Alpaca 配置注入数据层，并按监控列表启停 WebSocket 线程

        启动与「设置保存」两条路径都经过这里，保证凭证/订阅列表变更即时生效。
        """
        alc = self.config.get('alpaca')
        if not isinstance(alc, dict):
            alc = {}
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

    def stop_monitor(self):
        if self.worker:
            self.worker.stop()
            if not self.worker.wait(2000):
                # 线程还在跑时不能丢引用：QThread 对象被 GC 会在运行中析构，Qt 直接 abort
                print('[Monitor] 取数线程 2 秒内未退出，保留引用直到其自行结束')
            else:
                self.worker = None
        alpaca_stream.stop()   # 停实时流线程（daemon，随进程退出也会自己结束）
        self.status_dot.setStyleSheet(f'color: {COLOR_FLAT}; font-size: 9px;')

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
        elif self._kline_tooltip.size_key != size_key if hasattr(self._kline_tooltip, 'size_key') else True:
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
        code = data.get('code', '')
        price = data.get('price')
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
        total = len(snapshot)
        disabled = [
            str(info.get('label') or name)
            for name, info in snapshot.items()
            if not info.get('available')
        ]
        available = total - len(disabled)
        self.source_label.setText(f'源 {available}/{total}')
        if not disabled:
            self.source_label.setStyleSheet(
                f'color: {get_color("text_dim")}; font-size: 8px;'
            )
            self.source_label.setToolTip('A 股数据源全部可用')
            return
        color = COLOR_ALERT if available == 0 else COLOR_FLAT
        self.source_label.setStyleSheet(f'color: {color}; font-size: 8px;')
        self.source_label.setToolTip(
            '临时屏蔽: ' + '、'.join(disabled) + '\n屏蔽 300 秒后自动恢复'
        )

    def closeEvent(self, event):
        # 先落关闭标记：worker.finished 的自愈回调据此不再重建线程
        self._shutting_down = True
        if getattr(self, '_theme_timer', None) is not None:
            self._theme_timer.stop()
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

