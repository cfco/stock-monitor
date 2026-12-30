"""双主题配色与颜色代理（K线图 / 卡片 / 主窗口共用）。"""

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
