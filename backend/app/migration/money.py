"""金额解析：旧 JSON 里金额可能是数字、字符串或带货币符号/千分位的文本。

统一用 :class:`decimal.Decimal` 转成「分」的整数，避免浮点误差；
同时保留原始文本，回执与证据里的「原金额」始终可回查。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

_CURRENCY_CHARS = "¥￥$€£元,， \t"


def parse_amount(value: Any) -> tuple[int | None, str]:
    """返回 ``(金额分, 原始文本)``；无法解析时 ``(None, 规范化文本)``。"""
    if value is None or value == "":
        return None, ""
    if isinstance(value, bool):  # bool 是 int 子类，业务金额不可能是布尔
        return None, str(value)
    if isinstance(value, int):
        return value * 100, str(value)
    if isinstance(value, float):
        # 旧库种子里的 12.5 / 25.0 这类浮点：用 Decimal 从 str 还原，避免 12.5*100 误差
        text = format(value, "f")
        try:
            cents = int((Decimal(text) * 100).quantize(Decimal("1")))
            return cents, text
        except InvalidOperation:
            return None, str(value)
    text = str(value).strip()
    cleaned = text.strip(_CURRENCY_CHARS)
    if cleaned in ("", "-", "."):
        return None, text
    try:
        amount = Decimal(cleaned)
    except InvalidOperation:
        # 容忍「300元」这类已被 strip 部分处理后仍含杂字符的情况
        digits = "".join(ch for ch in cleaned if ch.isdigit() or ch in ".-")
        try:
            amount = Decimal(digits)
        except InvalidOperation:
            return None, text
    cents = int((amount * 100).quantize(Decimal("1")))
    return cents, text


def format_cents(cents: int | None) -> str:
    if cents is None:
        return ""
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"
