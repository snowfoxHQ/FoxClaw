"""BM25 压测/回归共用查询生成器。"""
from __future__ import annotations

import random


def gen_queries(n=100, seed=99, *, topics_en, topics_cn, actions):
    rng = random.Random(seed)
    queries = []
    for _ in range(n):
        k = rng.randint(1, 3)
        terms = [rng.choice(topics_en) for _ in range(k)]
        if rng.random() < 0.3:
            terms.append(rng.choice(topics_cn))
        if rng.random() < 0.4:
            terms.append(rng.choice(actions))
        queries.append(" ".join(terms))
    return queries
