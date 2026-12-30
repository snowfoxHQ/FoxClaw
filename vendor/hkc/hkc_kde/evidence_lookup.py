"""按内容哈希查找已写入的文件 Evidence。"""
from __future__ import annotations


def find_evidence_by_content_hash(store, content_hash: str):
    if not content_hash:
        return None
    from hkc_core.models.enums import KUType
    for ku in store.query_by_type(
        KUType.EVIDENCE, status="active", limit=10_000_000
    ):
        if (getattr(ku, "extra", None) or {}).get("content_hash") == content_hash:
            return ku
    return None
