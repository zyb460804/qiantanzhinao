"""展示文本净化 —— 全站唯一实现（原 catalog.py 私有函数提升为公共工具）。

QA 2026-10-10 轮 B-F01 修复：catalog/费用/语音之外的 10 个写入口（POS 客户名/
备注、员工名、报损/赊账/分账备注、设备名、支付渠道、反馈、SKU 别名）此前
未净化，XSS/CSV 注入串原样落库。为避免 staff.py ↔ catalog.py 循环导入
（staff 与 catalog 互相引用权限符号），净化函数下沉到 core 层供各路由共用。

RA-13：零宽/双向控制字符 —— 肉眼不可见，可夹带伪装与混淆（「白\\u200b菜」
与「白菜」显示全同但字节不同）。净化时先剥，再做 NFKC 归一化。
  \\u200b\\u200c\\u200d  零宽空格/非连接符/连接符
  \\u2060              词连接符（同族零宽）
  \\ufeff              零宽不换行空格（BOM）
  \\u200e\\u200f        LRM/RLM 方向标记
  \\u202a-\\u202e       双向格式覆盖
  \\u2066-\\u2069       双向隔离符
"""

import re as _re
import unicodedata as _ud


_INVISIBLE_CHARS = str.maketrans(
    "",
    "",
    "\u200b\u200c\u200d\u2060\ufeff\u200e\u200f"
    "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069",
)

_DISPLAY_NAME_BAD_CHARS = str.maketrans("", "", "<>\"'`")


def sanitize_display_name(raw) -> str:
    """剥离名称中的脚本/标签字符并压平空白；全空则返回空串由调用方拒绝。

    净化链 = 剥零宽/双向控制字符 → NFKC 归一化 → 剥 <> " ' `。
    NFKC 把全角 ＜ ＞ ＂ ＇ 折叠为 ASCII（随即被坏字符表剥除），堵住
    「＜svg onload=…＞」借全角尖括号绕过净化的口子。注意 NFKC 也会把
    全角数字/字母折叠为半角（１２３→123、ＡＢＣ→ABC）——只影响新写入
    的展示文本（净化只在创建/更新入口调用），历史数据不做回写清洗。
    """
    name = str(raw or "").translate(_INVISIBLE_CHARS)
    name = _ud.normalize("NFKC", name).translate(_DISPLAY_NAME_BAD_CHARS)
    return _re.sub(r"\s+", " ", name).strip()
