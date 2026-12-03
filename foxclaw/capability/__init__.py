"""
foxclaw.capability —— 全系统共享的能力层(Capability Plane)。

把"重、且应当全进程共享一份"的能力收敛到这里,避免各模块各自加载:
  · EmbeddingService:sentence-transformers 文本向量,按模型名缓存,全进程只加载一次
    （模型共享，只加载一次）

(后续 v2 的 LLMRouter 也应上浮到这一层,与 EmbeddingService 并列。)
"""
from .embedding_service import get_text_embedder, embedding_stats

__all__ = ["get_text_embedder", "embedding_stats"]
