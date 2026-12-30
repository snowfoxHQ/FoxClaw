"""判断值是否包含需要按不可信外部文本处理的字符串。"""
from __future__ import annotations


def has_external_text(value) -> bool:
    if isinstance(value, str):
        return bool(value)
    if isinstance(value, dict):
        return any(has_external_text(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(has_external_text(v) for v in value)
    return False
