"""K 线悬浮图：纵轴计算与绘制控件。"""

import math

from price_alert import format_price, price_decimals
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QWidget
from ui_theme import COLOR_DOWN, COLOR_UP, get_color

# ============================================================
# K线悬浮图（鼠标悬停显示1分钟K线）
# ============================================================
KLINE_SIZES = {
    'small':  (320, 180),   # 小（默认）
    'medium': (640, 360),   # 中（长宽各×2）
    'large':  (960, 540),   # 大（长宽各×3）
}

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
        close_tick = round(close / tick)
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
    divisions = max(1, round((display_top - display_bottom) / step_ticks))

    axis_min = display_bottom * tick
    axis_max = display_top * tick
    labels = [f'{((display_top - step_ticks * i) * tick):.{decimals}f}'
              for i in range(divisions + 1)]
    return axis_min, axis_max, labels, divisions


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
            gy = round(y0 + h * i / divisions)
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
