"""行情卡片与屏幕颜色采样检测器。"""

from price_alert import check_pct_alert, check_price_alert, format_price
from PySide6.QtCore import QEvent, QRect, Qt, QTimer
from PySide6.QtGui import QCursor, QFontMetrics
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QSizePolicy
from symbols import is_us_symbol
from ui_theme import COLOR_DOWN, COLOR_FLAT, COLOR_TRIGGERED, COLOR_UP, get_color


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
            screen_geo = screen.geometry()
            win_geo = self.window.geometry()
            margin = 40
            region = QRect(
                win_geo.left() - margin, win_geo.top() - margin,
                win_geo.width() + margin * 2, win_geo.height() + margin * 2,
            ).intersected(screen_geo)
            if region.isEmpty():
                return 'dark'
            # 只抓窗口周边一小块（约 380×500），不再整屏截图（4K 下每次 ~30MB）
            pixmap = screen.grabWindow(
                0, region.x(), region.y(), region.width(), region.height())
            img = pixmap.toImage()
            if img.isNull() or img.width() <= 0 or img.height() <= 0:
                return 'dark'
            samples = []
            for _ in range(200):
                side = random.choice(['top', 'bottom', 'left', 'right'])
                if side == 'top':
                    x = random.randint(win_geo.left(), max(win_geo.left(), win_geo.right()))
                    y = random.randint(win_geo.top() - 30, win_geo.top() - 5)
                elif side == 'bottom':
                    x = random.randint(win_geo.left(), max(win_geo.left(), win_geo.right()))
                    y = random.randint(win_geo.bottom() + 5, win_geo.bottom() + 30)
                elif side == 'left':
                    x = random.randint(win_geo.left() - 30, win_geo.left() - 5)
                    y = random.randint(win_geo.top(), max(win_geo.top(), win_geo.bottom()))
                else:
                    x = random.randint(win_geo.right() + 5, win_geo.right() + 30)
                    y = random.randint(win_geo.top(), max(win_geo.top(), win_geo.bottom()))
                if not region.contains(x, y):
                    continue
                px, py = x - region.x(), y - region.y()
                if 0 <= px < img.width() and 0 <= py < img.height():
                    samples.append(img.pixelColor(px, py).lightness())
            if not samples:
                return 'dark'
            avg = sum(samples) / len(samples)
            return 'light' if avg > 128 else 'dark'
        except Exception:
            return 'dark'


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
            '#quoteCard { border: none; }'
            'QLabel { background: transparent; color: #000000; }'
        )
        self.update()

    def paintEvent(self, event):
        """重写paintEvent确保触发时整个卡片背景完全覆盖"""
        if self._triggered:
            from PySide6.QtCore import QRectF
            from PySide6.QtGui import QBrush, QColor, QPainter, QPen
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
        pct_dir = data.get('pct_dir', 'both')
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
            pct_hit, _ = check_pct_alert(change_pct, target_pct, pct_dir)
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
