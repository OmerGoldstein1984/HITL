"""Enrichment: find similar resolved tickets with TF-IDF cosine similarity.

Plain Python, no numpy. The index is built from a history loader and rebuilt lazily
when the history size changes (for example after `triage seed`).

    enricher = Enricher.from_store(engine)          # history from SQLite
    enricher = Enricher(lambda: history_list)       # any loader (tests, evals)
    similar = enricher.similar(ticket, k=3)         # -> list[SimilarTicket]
"""

from __future__ import annotations

import math
import re
import threading
from collections import Counter
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Final

from triage_hitl.agent.triage import SimilarTicket
from triage_hitl.models import Ticket

if TYPE_CHECKING:
    from sqlalchemy import Engine

    from triage_hitl.store import HistoryTicket

__all__ = ["Enricher", "HistoryLoader", "tokenize"]

HistoryLoader = Callable[[], Sequence["HistoryTicket"]]
"""Returns every resolved ticket to search over."""

_TOKEN: Final = re.compile(r"[a-z0-9]+")
_MIN_TOKEN_LEN: Final = 2
_STOPWORD_TEXT: Final = """
    a an and are as at be been but by can could did do does for from had has have he her
    his how i if in into is it its me my no not of on or our she so than that the their
    them then there these they this to too us was we were what when where which who why
    will with would you your yes hi hello please thanks thank just also any all get got
"""
_STOPWORDS: Final = frozenset(_STOPWORD_TEXT.split())

Vector = dict[str, float]


def tokenize(text: str) -> list[str]:
    """Lowercase word tokens, without stopwords and tokens shorter than 2 characters."""
    return [
        t for t in _TOKEN.findall(text.lower()) if len(t) >= _MIN_TOKEN_LEN and t not in _STOPWORDS
    ]


def _doc_text(subject: str, body: str) -> str:
    return f"{subject}\n{body}"


def _normalize(weights: Vector) -> Vector:
    norm = math.sqrt(sum(w * w for w in weights.values()))
    return {t: w / norm for t, w in weights.items()} if norm else {}


class _Index:
    def __init__(self, history: Sequence[HistoryTicket]) -> None:
        self.items = list(history)
        counts = [Counter(tokenize(_doc_text(h.subject, h.body))) for h in self.items]
        df: Counter[str] = Counter()
        for c in counts:
            df.update(c.keys())
        n = len(self.items)
        # Smoothed idf (as in scikit-learn): log((1 + n) / (1 + df)) + 1.
        self.idf = {t: math.log((1 + n) / (1 + d)) + 1.0 for t, d in df.items()}
        self.vectors = [self.vectorize(c) for c in counts]

    def vectorize(self, counts: Counter[str]) -> Vector:
        return _normalize({t: tf * self.idf[t] for t, tf in counts.items() if t in self.idf})


class Enricher:
    """Top-k similar resolved tickets for a new ticket. Thread-safe."""

    def __init__(
        self,
        history_loader: HistoryLoader,
        history_counter: Callable[[], int] | None = None,
    ) -> None:
        """`history_counter` is a cheap size check; without it the loader runs on
        every lookup to detect changes."""
        self._load = history_loader
        self._count = history_counter
        self._index: _Index | None = None
        self._lock = threading.Lock()

    @classmethod
    def from_store(cls, engine: Engine) -> Enricher:
        from triage_hitl.store import count_history, list_history

        return cls(lambda: list_history(engine), lambda: count_history(engine))

    def _current_index(self) -> _Index:
        with self._lock:
            if self._count is not None:
                size = self._count()
                if self._index is None or len(self._index.items) != size:
                    self._index = _Index(self._load())
            else:
                history = self._load()
                if self._index is None or len(self._index.items) != len(history):
                    self._index = _Index(history)
            return self._index

    def similar(self, ticket: Ticket, k: int = 3, min_score: float = 0.1) -> list[SimilarTicket]:
        """Up to `k` past tickets with cosine similarity >= `min_score`, best first.
        A history entry with the same id as `ticket` is skipped."""
        index = self._current_index()
        if not index.items or k <= 0:
            return []
        query = index.vectorize(Counter(tokenize(_doc_text(ticket.subject, ticket.body))))
        if not query:
            return []
        scored: list[tuple[float, int]] = []
        for i, vec in enumerate(index.vectors):
            if index.items[i].id == ticket.id:
                continue
            score = sum(w * vec.get(t, 0.0) for t, w in query.items())
            if score >= min_score:
                scored.append((score, i))
        scored.sort(key=lambda s: (-s[0], index.items[s[1]].id))
        return [
            SimilarTicket(
                ticket_id=h.id,
                subject=h.subject,
                severity=h.severity,
                category=h.category,
                team=h.team,
                resolution_summary=h.resolution_summary,
                score=round(min(score, 1.0), 4),
            )
            for score, i in scored[:k]
            for h in (index.items[i],)
        ]
