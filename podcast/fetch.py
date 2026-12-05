"""新聞資料結構與標題相似度比對（用於統整重複新聞）。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class NewsItem:
    source: str
    section: str
    kind: str
    title: str
    summary: str
    link: str
    published: datetime


@dataclass
class Story:
    """統整後的一則新聞（可能包含多篇相關報導）"""
    title: str
    summary: str
    kind: str                     # 分類代號，例如 policy、stock
    published: datetime
    items: list[NewsItem] = field(default_factory=list)


def norm(title: str) -> str:
    return re.sub(r"[\W_]+", "", title).lower()


def _bigrams(s: str) -> set[str]:
    return {s[i:i + 2] for i in range(len(s) - 1)} or {s}


def similar(a: str, b: str) -> float:
    A, B = _bigrams(a), _bigrams(b)
    return len(A & B) / min(len(A), len(B))
