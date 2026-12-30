"""本轮审查修复的回归用例：托盘菜单、设置页校验/线程收尾、兜底源健康、时间戳、
代理、资产冷却、CLI 涨跌幅、US 状态灯、屏幕采样区域、LRU、版本一致性等。"""
import json
import os
import re
import sys
import threading
import time
import types

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
_SCRIPTS = os.path.join(_ROOT, 'scripts')
for _p in (_ROOT, _SCRIPTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import alpaca_history as H
import alpaca_stream as S
import price_alert as pa
import version
from PySide6.QtCore import QPoint, QRect, QThread, Signal
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtWidgets import QApplication, QLabel, QWidget

import floating_window as fw


@pytest.fixture(scope='module')
def qapp():
    return QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 托盘菜单
def test_tray_menu_is_parented_and_referenced(qapp, monkeypatch):
    class _FakeSignal:
        def connect(self, *args, **kwargs):
            pass

    class _FakeTray:
        def __init__(self, icon, parent):
            self.icon = icon
            self.parent = parent
            self.menu = None
            self.activated = _FakeSignal()

        def setToolTip(self, _text):
            pass

        def setContextMenu(self, menu):
            self.menu = menu

        def show(self):
            pass

    monkeypatch.setattr(fw, 'QSystemTrayIcon', _FakeTray)
    win = QWidget()
    win._tray_icon = None
    win._create_tray_pixmap = types.MethodType(fw.FloatingWindow._create_tray_pixmap, win)
    win._on_tray_activated = lambda reason: None

    fw.FloatingWindow._build_tray_icon(win)

    assert win._tray_menu is not None
    assert win._tray_menu.parent() is win
    assert win._tray_icon.menu is win._tray_menu
    assert win._tray_icon.parent is win
    win._tray_menu.deleteLater()
    win.deleteLater()


# ---------------------------------------------------------------- 设置页保存校验
def _no_network_resolve(monkeypatch):
    monkeypatch.setattr(fw, 'search_stocks_by_name', lambda q: [])
    monkeypatch.setattr(fw.alpaca_history, 'search_symbols_by_name', lambda q, limit=20: [])


def test_save_blocks_row_with_name_but_no_code(qapp, monkeypatch):
    _no_network_resolve(monkeypatch)
    dlg = fw.SettingsDialog({'interval': 5, 'source': 'auto', 'theme': 'dark',
                             'kline_size': 'small', 'alerts': []})
    dlg._add_row()
    dlg.table.item(0, 1).setText('茅台')
    warnings = []
    monkeypatch.setattr(fw.QMessageBox, 'warning', lambda *a, **k: warnings.append(a))
    saved = []
    monkeypatch.setattr(fw, 'save_config', lambda c: saved.append(c) or True)

    dlg._save_and_close()

    assert saved == []
    assert warnings and '缺少代码' in warnings[0][2]
    dlg.done(0)


def test_save_ignores_fully_blank_row_and_keeps_valid_rows(qapp, monkeypatch):
    _no_network_resolve(monkeypatch)
    dlg = fw.SettingsDialog({'interval': 5, 'source': 'auto', 'theme': 'dark',
                             'kline_size': 'small',
                             'alerts': [{'code': 'sh601398', 'name': '工商银行'}]})
    dlg._add_row()                      # 空白行：不应报错也不应保存
    warnings = []
    monkeypatch.setattr(fw.QMessageBox, 'warning', lambda *a, **k: warnings.append(a))
    saved = []
    monkeypatch.setattr(fw, 'save_config', lambda c: saved.append(c) or True)

    dlg._save_and_close()

    assert warnings == []
    assert [a['code'] for a in saved[0]['alerts']] == ['sh601398']
    dlg.done(0)


def test_resolve_generations_cleaned_on_delete_row(qapp):
    dlg = fw.SettingsDialog({'alerts': [{'code': 'sh601398', 'name': '工商银行'}]})
    code_item = dlg.table.item(0, 0)
    name_item = dlg.table.item(0, 1)
    dlg._resolve_generations[id(code_item)] = 3
    dlg._resolve_generations[id(name_item)] = 2

    dlg._delete_row(dlg.table.cellWidget(0, 8))

    assert id(code_item) not in dlg._resolve_generations
    assert id(name_item) not in dlg._resolve_generations
    dlg.done(0)


# ---------------------------------------------------------------- 解析线程生命周期
def test_closing_dialog_discards_pending_resolve(qapp, monkeypatch):
    started = threading.Event()
    finished = threading.Event()
    called = []

    class SlowResolve(QThread):
        finished_resolve = Signal(list)

        def __init__(self, text, debounce=0.0):
            super().__init__()
            self.input_text = text
            self._debounce = debounce

        def cancel(self):
            pass

        def run(self):
            started.set()
            time.sleep(0.15)
            self.finished_resolve.emit([('sh600519', '贵州茅台')])
            finished.set()

    monkeypatch.setattr(fw, '_StockResolveThread', SlowResolve)
    monkeypatch.setattr(fw.SettingsDialog, '_on_resolve_done',
                        lambda self, cands, thread: called.append(cands))
    dlg = fw.SettingsDialog({'alerts': []})
    dlg._add_row()
    dlg.table.item(0, 0).setText('sh600519')
    assert started.wait(2), '解析线程应已启动'

    dlg.done(0)
    dlg.deleteLater()

    deadline = time.time() + 2
    while time.time() < deadline and not finished.is_set():
        qapp.processEvents()
        time.sleep(0.01)
    deadline = time.time() + 2
    while time.time() < deadline and fw._live_resolve_threads:
        qapp.processEvents()
        time.sleep(0.01)
    qapp.processEvents()

    assert finished.is_set()
    assert called == []                       # 已断开信号，不再回调已关闭的对话框
    assert fw._live_resolve_threads == []


# ---------------------------------------------------------------- 兜底源健康
def _valid_rec(code, price=9.05):
    return {'name': '测试', 'code': code, 'price': price, 'yest_close': 9.06,
            'open': 9.07, 'high': 9.09, 'low': 9.03, 'change_pct': -0.11}


def _reset_sources():
    for source in pa.A_SHARE_SOURCES:
        pa._source_recover(source)
    pa._a_share_cursor = 0


def test_persistently_missing_code_does_not_ban_fallback(monkeypatch):
    _reset_sources()
    try:
        wscn_idx = pa.A_SHARE_SOURCES.index('wscn')
        monkeypatch.setattr(pa, 'get_quotes_wscn_batch',
                            lambda codes: {'sh601398': _valid_rec('sh601398')})
        monkeypatch.setattr(pa, 'get_quotes_tencent_batch', lambda codes: {})
        monkeypatch.setattr(pa, 'get_quotes_tencent_sqt_batch', lambda codes: {})
        for _ in range(8):
            pa._a_share_cursor = wscn_idx
            pa.get_quotes_batch(['sh601398', 'sz000001'])
        assert pa.SOURCE_FAIL_COUNTS['tencent'] <= 1     # 停牌股不把腾讯误熔断
        assert pa._source_available('tencent') is True

        # 主源整体失败时，兜底源失败仍要计数（熔断机制不能失效）
        before = pa.SOURCE_FAIL_COUNTS.get('tencent', 0)
        monkeypatch.setattr(pa, 'get_quotes_wscn_batch', lambda codes: {})
        for _ in range(2):
            pa._a_share_cursor = wscn_idx
            pa.get_quotes_batch(['sh601398', 'sz000001'])
        assert pa.SOURCE_FAIL_COUNTS['tencent'] == before + 2
    finally:
        _reset_sources()


# ---------------------------------------------------------------- 时间戳
def test_epoch_seconds_rejects_dirty_values():
    assert pa._epoch_seconds(0) is None
    assert pa._epoch_seconds(-5) is None
    assert pa._epoch_seconds(1e20) is None
    assert pa._epoch_seconds('abc') is None
    assert pa._epoch_seconds(1795052004) == 1795052004
    assert pa._epoch_seconds(1795052004000) == 1795052004


def test_quote_is_stale_treats_invalid_timestamp_as_stale():
    assert pa.quote_is_stale({'quote_ts': 0}) is True
    assert pa.quote_is_stale({'quote_ts': -1}) is True
    assert pa.quote_is_stale({'quote_ts': 1e20}) is True
    assert pa.quote_is_stale({'quote_ts': 'garbage'}) is True
    assert pa.quote_is_stale({'price': 10.0}) is False


def test_worker_survives_dirty_quote_timestamps(qapp, monkeypatch):
    worker = fw.QuoteWorker({
        'interval': 1, 'source': 'auto', 'alerts': [{'code': 'sh600000'}],
    })
    worker.running = True
    worker._first_loop = False
    monkeypatch.setattr(fw.time, 'sleep', lambda *_a, **_k: None)
    for name in ('_fetch_a_share_klines', '_fetch_us_klines', '_fetch_kline_period'):
        monkeypatch.setattr(worker, name, lambda *a, **k: None)
    monkeypatch.setattr(fw.alpaca_history, 'in_us_data_window', lambda *a: False)
    monkeypatch.setattr(fw, 'is_a_share_trading_time', lambda *a: True)
    timestamps = [1e20, -1, time.time() * 1000]          # 越界 / 负数 / 毫秒
    state = {'i': 0}

    def fake_quotes(codes, source='auto'):
        ts = timestamps[min(state['i'], len(timestamps) - 1)]
        state['i'] += 1
        return {'sh600000': {'price': 10.0, 'change_pct': 1.0, 'quote_ts': ts}}

    monkeypatch.setattr(fw, 'get_quotes_batch', fake_quotes)
    payloads, rounds = [], []

    def on_batch(_ts):
        rounds.append(1)
        if len(rounds) >= 3:
            worker.running = False

    worker.quote_updated.connect(payloads.append)
    worker.batch_done.connect(on_batch)

    worker._run_loop()                                   # 不抛异常

    assert len(payloads) == 3
    assert all(re.fullmatch(r'\d{2}:\d{2}:\d{2}', p['last_update']) for p in payloads)
    assert payloads[0]['stale'] is True and payloads[1]['stale'] is True
    assert payloads[2]['stale'] is False                 # 毫秒时间戳被正确归一为新鲜


# ---------------------------------------------------------------- 美股分时根数
def test_us_kline_prefetch_requests_full_session(monkeypatch):
    worker = fw.QuoteWorker({'interval': 1, 'alerts': []})
    captured = {}
    done = threading.Event()

    def fake_get_kline(code, period, count):
        captured.update(code=code, period=period, count=count)
        done.set()
        return [{'time': '09:30', 'open': 1.0, 'high': 1.0, 'low': 1.0,
                 'close': 1.0, 'volume': 0.0}]

    monkeypatch.setattr(fw.alpaca_history, 'get_kline', fake_get_kline)
    thread = threading.Thread(target=worker._fetch_us_klines, args=(['AAPL'],), daemon=True)
    thread.start()
    assert done.wait(2)
    thread.join(2)

    assert captured == {'code': 'AAPL', 'period': '1min', 'count': 1000}
    deadline = time.time() + 2
    while time.time() < deadline and worker._kline_get('AAPL') is None:
        time.sleep(0.01)
    assert worker._kline_get('AAPL')[1]


# ---------------------------------------------------------------- WS 昨收门禁 / 状态 / 代理
def test_ws_quote_without_prev_close_is_dropped_and_requests_backfill(monkeypatch):
    monkeypatch.setattr(H, '_prev_close', {})
    requested = []
    monkeypatch.setattr(S, '_request_prev_close', lambda syms: requested.extend(syms))
    S._quotes.pop('ZNEW', None)
    try:
        th = S._AlpacaStreamThread()
        th._handle_item({'T': 'q', 'S': 'ZNEW', 'bp': 10.0, 'ap': 10.1,
                         't': '2026-10-29T09:28:00Z'})
        assert S._read_quote('ZNEW') is None
        assert requested == ['ZNEW']

        H._set_prev_close('ZNEW', 10.0)
        th._handle_item({'T': 'q', 'S': 'ZNEW', 'bp': 10.0, 'ap': 10.1,
                         't': '2026-10-29T09:28:01Z'})
        assert S._read_quote('ZNEW')['price'] == pytest.approx(10.05)
    finally:
        S._quotes.pop('ZNEW', None)


def test_stream_status_reports_auth_error_and_connected(monkeypatch):
    th = S._AlpacaStreamThread()
    th._ws_url = S.STREAM_URL
    th._ws = types.SimpleNamespace(send=lambda payload: None)
    monkeypatch.setattr(S, '_request_prev_close', lambda syms: None)
    try:
        th._handle_item({'T': 'error', 'code': 40110000, 'msg': 'unauthorized'})
        status = S.get_status()
        assert status['state'] == 'error'
        assert '认证失败' in status['message']

        th._handle_item({'T': 'success', 'msg': 'authenticated'})
        status = S.get_status()
        assert status['state'] == 'connected'
        assert '日盘' in status['message']
    finally:
        S._set_status('idle', '未启用')


def test_proxy_config_and_direct_websocket(monkeypatch):
    old_host, old_port = H.PROXY_HOST, H.PROXY_PORT
    monkeypatch.delenv(H.PROXY_ENV_VAR, raising=False)
    try:
        assert H.parse_proxy('direct') == ('', 0)
        assert H.parse_proxy('127.0.0.1:7891') == ('127.0.0.1', 7891)
        monkeypatch.setenv(H.PROXY_ENV_VAR, '10.0.0.1:8888')
        assert H.parse_proxy('') == ('10.0.0.1', 8888)
        monkeypatch.setenv(H.PROXY_ENV_VAR, 'direct')
        assert H.parse_proxy('') == ('', 0)

        H.configure_proxy('direct')
        assert H.PROXY_HOST == '' and H.PROXY_PORT == 0

        seen = {}
        previous = S.websocket.getdefaulttimeout()

        class App:
            def __init__(self, *args, **kwargs):
                pass

            def run_forever(self, **kwargs):
                seen.update(kwargs)
                raise TimeoutError('stop')

            def close(self, **kwargs):
                pass

        monkeypatch.setattr(S.websocket, 'WebSocketApp', App)
        th = S._AlpacaStreamThread()
        with pytest.raises(TimeoutError, match='stop'):
            th._run_once(['AAPL'])
        assert 'http_proxy_host' not in seen            # 直连模式不传代理参数
        assert S.websocket.getdefaulttimeout() == previous
    finally:
        H.configure_proxy(f'{old_host}:{old_port}')


def test_assets_failure_uses_cooldown(monkeypatch):
    monkeypatch.setattr(H, 'has_credentials', lambda: True)
    monkeypatch.setattr(H, '_assets_cache', {})
    monkeypatch.setattr(H, '_assets_loaded', False)
    monkeypatch.setattr(H, '_assets_ts', 0.0)
    monkeypatch.setattr(H, '_assets_failed_at', 0.0)
    calls = []
    monkeypatch.setattr(H, '_http_get', lambda *a, **k: calls.append(1) or None)

    assert H.get_symbol_name('AAPL') == ''
    first = len(calls)
    assert first == 2                                # paper + live 各试一次
    assert H.get_symbol_name('AAPL') == ''
    assert len(calls) == first                       # 冷却期内不再重试
    assert H.search_symbols_by_name('apple') == []
    assert len(calls) == first


# ---------------------------------------------------------------- CLI
def test_check_multi_honors_config_source_and_pct_alerts(monkeypatch, tmp_path):
    class StopLoop(Exception):
        pass

    config = tmp_path / 'cfg.json'
    log = tmp_path / 'alerts.log'
    config.write_text(json.dumps({
        'interval': 1, 'source': 'auto', 'log': str(log),
        'alerts': [
            {'code': 'sh600000', 'name': '浦发银行', 'target': None,
             'target_pct': 3, 'pct_dir': 'both'},
        ],
    }, ensure_ascii=False), encoding='utf-8')
    seen_sources = []

    def fake_quote(code, source='tdx', host=None):
        seen_sources.append(source)
        return {'name': code, 'price': 10.0, 'change_pct': 4.0, 'quote_ts': time.time()}

    def fake_sleep(_seconds):
        raise StopLoop

    monkeypatch.setattr(pa, 'get_quote', fake_quote)
    monkeypatch.setattr(pa, 'is_a_share_trading_time', lambda *a: True)
    monkeypatch.setattr(pa, 'quote_is_stale', lambda *a, **k: False)
    monkeypatch.setattr(pa.time, 'sleep', fake_sleep)
    try:
        pa.check_multi(str(config), source=None, notify='log')
    except StopLoop:
        pass

    assert seen_sources == ['auto']
    lines = [line for line in log.read_text(encoding='utf-8').splitlines()
             if '*** ALERT ***' in line]
    assert len(lines) == 1
    assert '浦发银行' in lines[0] and '涨幅' in lines[0]


# ---------------------------------------------------------------- 版本一致性
def test_version_is_consistent():
    with open(os.path.join(_ROOT, 'pyproject.toml'), encoding='utf-8') as f:
        pyproject = f.read()
    match = re.search(r'^version = "([^"]+)"', pyproject, re.M)
    assert match and match.group(1) == version.VERSION
    assert fw.VERSION == version.VERSION == pa.VERSION
    with open(os.path.join(_ROOT, 'README.md'), encoding='utf-8') as f:
        readme = f.read()
    assert f'v{version.VERSION}' in readme.splitlines()[0]
    with open(os.path.join(_ROOT, 'CHANGELOG.md'), encoding='utf-8') as f:
        changelog = f.read()
    assert f'## [{version.VERSION}]' in changelog


# ---------------------------------------------------------------- 界面小项
def test_update_us_status_reflects_stream_state(qapp, monkeypatch):
    win = types.SimpleNamespace(
        us_status_label=QLabel('US'),
        config={'alpaca': {'enabled': True}, 'alerts': [{'code': 'AAPL'}]},
    )
    monkeypatch.setattr(fw.alpaca_stream, 'get_status',
                        lambda: {'state': 'error', 'message': '认证失败(40110000)'})
    fw.FloatingWindow._update_us_status(win)
    assert not win.us_status_label.isHidden()
    assert fw.COLOR_ALERT in win.us_status_label.styleSheet()
    assert '认证失败' in win.us_status_label.toolTip()

    monkeypatch.setattr(fw.alpaca_stream, 'get_status',
                        lambda: {'state': 'connected', 'message': '实时流已连接'})
    fw.FloatingWindow._update_us_status(win)
    assert fw.COLOR_DOWN in win.us_status_label.styleSheet()

    win.config = {'alpaca': {'enabled': False}, 'alerts': []}
    fw.FloatingWindow._update_us_status(win)
    assert win.us_status_label.isHidden()


def test_render_source_health_keeps_color(qapp):
    win = types.SimpleNamespace(
        source_label=QLabel('源 1/2'),
        _source_health_snapshot={
            'tencent': {'available': False, 'label': '腾讯'},
            'sina': {'available': True, 'label': '新浪'},
        },
    )
    fw.FloatingWindow._render_source_health(win)
    assert fw.COLOR_FLAT in win.source_label.styleSheet()
    assert '腾讯' in win.source_label.toolTip()


def test_parse_window_pos():
    assert fw._parse_window_pos({'window_pos': [12, 34]}) == QPoint(12, 34)
    assert fw._parse_window_pos({'window_pos': ['x', 1]}) is None
    assert fw._parse_window_pos({'window_pos': [1]}) is None
    assert fw._parse_window_pos({}) is None
    assert fw._parse_window_pos(None) is None


def test_screen_detector_grabs_small_region(qapp):
    img = QPixmap(400, 500)
    img.fill(QColor(30, 30, 30))
    grabbed = {}

    class FakeScreen:
        def geometry(self):
            return QRect(0, 0, 1920, 1080)

        def grabWindow(self, wid, x, y, w, h):
            grabbed.update(x=x, y=y, w=w, h=h)
            return img

    class FakeWindow:
        def screen(self):
            return FakeScreen()

        def geometry(self):
            return QRect(100, 100, 300, 400)

    detector = fw._ScreenColorDetector(FakeWindow())
    assert detector.detect() == 'dark'
    assert grabbed == {'x': 60, 'y': 60, 'w': 380, 'h': 480}   # 只抓窗口周边区域


def test_kline_cache_is_lru_bounded():
    worker = fw.QuoteWorker({'interval': 1, 'alerts': []})
    for i in range(601):
        worker._kline_put(f'k{i}', [i])
    assert len(worker.kline_cache) == 600
    assert 'k0' not in worker.kline_cache

    worker._kline_get('k1')                  # 命中即刷新为最近使用
    worker._kline_put('k601', [601])
    assert 'k1' in worker.kline_cache
    assert 'k2' not in worker.kline_cache


def test_proxy_change_triggers_reconnect(monkeypatch):
    old_host, old_port = H.PROXY_HOST, H.PROXY_PORT
    try:
        H.configure_proxy('127.0.0.1:7890')
        th = S._AlpacaStreamThread()
        closed = []
        th._ws = types.SimpleNamespace(close=lambda **kwargs: closed.append(kwargs))
        th.credentials_changed()                 # 凭证/代理都没变 → 不重连
        assert closed == []
        H.configure_proxy('127.0.0.1:7891')
        th.credentials_changed()
        assert len(closed) == 1
    finally:
        H.configure_proxy(f'{old_host}:{old_port}')


def test_daily_bars_chunked_by_symbol_count(monkeypatch):
    calls = []

    def fake_http_get(path, params=None, **kwargs):
        calls.append(params)
        return {'bars': {sym: [{'c': 1.0}] for sym in params['symbols'].split(',')}}

    monkeypatch.setattr(H, '_http_get', fake_http_get)
    codes = [f'S{i:02d}' for i in range(40)]
    bars, failed = H._fetch_daily_bars(codes)
    assert len(calls) == 2
    assert all(call['limit'] == 1000 for call in calls)
    assert len(calls[0]['symbols'].split(',')) == 31
    assert len(calls[1]['symbols'].split(',')) == 9
    assert set(bars) == set(codes) and not failed


def test_settings_saves_and_clears_proxy(qapp, monkeypatch):
    _no_network_resolve(monkeypatch)
    saved = []
    monkeypatch.setattr(fw, 'save_config', lambda c: saved.append(c) or True)
    monkeypatch.setattr(fw.QMessageBox, 'warning', lambda *a, **k: None)
    dlg = fw.SettingsDialog({'interval': 5, 'alerts': []})
    dlg.alpaca_proxy_edit.setText('127.0.0.1:7891')
    dlg._save_and_close()
    assert saved[-1]['alpaca']['proxy'] == '127.0.0.1:7891'
    dlg.done(0)

    dlg2 = fw.SettingsDialog({'interval': 5, 'alerts': [],
                              'alpaca': {'enabled': False, 'proxy': 'direct'}})
    dlg2.alpaca_proxy_edit.setText('')
    dlg2._save_and_close()
    assert 'proxy' not in saved[-1]['alpaca']
    dlg2.done(0)


def test_resolve_thread_cancel_skips_network(qapp, monkeypatch):
    calls = []
    monkeypatch.setattr(fw, 'search_stocks_by_name',
                        lambda q: calls.append(q) or [('sh600519', '贵州茅台')])
    th = fw._StockResolveThread('茅台', debounce=0.2)
    got = []
    th.finished_resolve.connect(got.extend)
    th.start()
    th.cancel()
    assert th.wait(2000)
    qapp.processEvents()
    assert got == [] and calls == []


def test_snapshot_skips_two_sided_quote_without_reference(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(H, '_creds', {'key': 'k', 'secret': 's'})
    monkeypatch.setattr(H, '_snap_cache', {})
    monkeypatch.setattr(H, '_snap_ts', 0.0)
    monkeypatch.setattr(H, '_snap_fresh_ts', {})
    monkeypatch.setattr(H, '_snap_retry_after', {})
    monkeypatch.setattr(H, '_prev_close', {})
    monkeypatch.setattr(H, 'time', types.SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(H, 'in_us_data_window', lambda *args: True)
    monkeypatch.setattr(H, '_fetch_daily_bars', lambda codes: ({}, set()))
    monkeypatch.setattr(H, '_fetch_latest_quotes', lambda codes: (
        {code: {'bp': 10.0, 'ap': 12.0,
                't': '1970-01-01T00:16:40Z'} for code in codes}, set()))

    assert H.latest_snapshot_batch(['AAPL'], force=True) == {}
    assert H._snap_retry_after['AAPL'] > clock[0]


def test_version_docstrings_match():
    assert f'v{version.VERSION}' in (pa.__doc__ or '')
    assert f'v{version.VERSION}' in (fw.__doc__ or '')
