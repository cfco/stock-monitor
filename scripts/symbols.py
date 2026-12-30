"""美股代码识别与归一（GUI 与卡片共用的单一判定入口）。"""

import re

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
