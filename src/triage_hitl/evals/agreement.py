"""Inter-rater agreement: pure functions, stdlib only.

Raters are aligned sequences of labels (one label per item). Every function returns
`None` when the statistic is undefined (no items, mismatched lengths are a
`ValueError`), so an empty or lopsided run never crashes.

Conventions for degenerate cases:

- Cohen's kappa when the expected agreement is 1 (both raters always use the same
  single class): observed agreement is then also 1, and kappa is reported as 1.0
  (perfect agreement), not NaN.
- Weighted kappa with one category, or zero expected weighted disagreement: same rule.
- Fleiss' kappa ignores items with fewer than two ratings; it allows a different
  number of ratings per item (invalid judge outputs are dropped).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Hashable, Sequence
from itertools import combinations
from typing import Literal

__all__ = [
    "Weights",
    "cohen_kappa",
    "fleiss_kappa",
    "item_agreement",
    "majority_vote",
    "mean_pairwise",
    "pairs_without_none",
    "percent_agreement",
    "weighted_kappa",
]

Weights = Literal["linear", "quadratic"]


def _check(a: Sequence[object], b: Sequence[object]) -> None:
    if len(a) != len(b):
        raise ValueError(f"rater sequences differ in length ({len(a)} vs {len(b)})")


def pairs_without_none[T](a: Sequence[T | None], b: Sequence[T | None]) -> tuple[list[T], list[T]]:
    """Keep only the items both raters labeled (None = missing / invalid)."""
    _check(a, b)
    kept = [(x, y) for x, y in zip(a, b, strict=True) if x is not None and y is not None]
    return [x for x, _ in kept], [y for _, y in kept]


def percent_agreement[H: Hashable](a: Sequence[H], b: Sequence[H]) -> float | None:
    """Share of items where both raters gave the same label."""
    _check(a, b)
    if not a:
        return None
    return sum(x == y for x, y in zip(a, b, strict=True)) / len(a)


def cohen_kappa[H: Hashable](a: Sequence[H], b: Sequence[H]) -> float | None:
    """Unweighted Cohen's kappa: (p_o - p_e) / (1 - p_e)."""
    _check(a, b)
    n = len(a)
    if n == 0:
        return None
    p_o = sum(x == y for x, y in zip(a, b, strict=True)) / n
    ca, cb = Counter(a), Counter(b)
    p_e = sum(ca[k] * cb[k] for k in ca) / (n * n)
    if p_e >= 1.0:
        return 1.0 if p_o >= 1.0 else 0.0
    return (p_o - p_e) / (1.0 - p_e)


def weighted_kappa[H: Hashable](
    a: Sequence[H],
    b: Sequence[H],
    categories: Sequence[H],
    weights: Weights = "quadratic",
) -> float | None:
    """Weighted Cohen's kappa for ordinal labels: 1 - sum(w*O) / sum(w*E).

    `categories` gives the order. Disagreement weight between positions i and j is
    |i-j|/(k-1) (linear) or its square (quadratic). Labels not in `categories` raise.
    """
    _check(a, b)
    n = len(a)
    if n == 0:
        return None
    index = {c: i for i, c in enumerate(categories)}
    if len(index) != len(categories):
        raise ValueError("categories must be unique")
    unknown = {x for x in (*a, *b) if x not in index}
    if unknown:
        raise ValueError(f"labels not in categories: {sorted(map(str, unknown))}")
    k = len(categories)
    if k < 2:
        return 1.0

    def weight(i: int, j: int) -> float:
        d = abs(i - j) / (k - 1)
        return d * d if weights == "quadratic" else d

    observed = [[0.0] * k for _ in range(k)]
    for x, y in zip(a, b, strict=True):
        observed[index[x]][index[y]] += 1.0
    rows = [sum(r) for r in observed]
    cols = [sum(observed[i][j] for i in range(k)) for j in range(k)]
    num = sum(weight(i, j) * observed[i][j] for i in range(k) for j in range(k)) / n
    den = sum(weight(i, j) * rows[i] * cols[j] for i in range(k) for j in range(k)) / (n * n)
    if den <= 0.0:
        return 1.0 if num <= 0.0 else 0.0
    return 1.0 - num / den


def majority_vote[H: Hashable](votes: Sequence[H | None]) -> H | None:
    """Most common non-missing vote; None if there are no votes or the top is tied."""
    counts = Counter(v for v in votes if v is not None)
    if not counts:
        return None
    ranked = counts.most_common()
    if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
        return None
    return ranked[0][0]


def item_agreement[H: Hashable](votes: Sequence[H | None]) -> float | None:
    """Share of agreeing rater pairs on one item (Fleiss' P_i); None if < 2 votes."""
    valid = [v for v in votes if v is not None]
    n = len(valid)
    if n < 2:
        return None
    same = sum(c * (c - 1) for c in Counter(valid).values())
    return same / (n * (n - 1))


def fleiss_kappa[H: Hashable](items: Sequence[Sequence[H | None]]) -> float | None:
    """Fleiss' kappa over items, each a list of rater labels (None = missing).

    Items with fewer than two ratings are skipped; ratings per item may vary.
    """
    per_item: list[float] = []
    totals: Counter[H] = Counter()
    for votes in items:
        valid = [v for v in votes if v is not None]
        p_i = item_agreement(valid)
        if p_i is None:
            continue
        per_item.append(p_i)
        totals.update(valid)
    if not per_item:
        return None
    p_bar = sum(per_item) / len(per_item)
    n_ratings = sum(totals.values())
    p_e = sum((c / n_ratings) ** 2 for c in totals.values())
    if p_e >= 1.0:
        return 1.0 if p_bar >= 1.0 else 0.0
    return (p_bar - p_e) / (1.0 - p_e)


def mean_pairwise[H: Hashable](
    raters: Sequence[Sequence[H | None]],
    stat: Literal["kappa", "agreement"] = "kappa",
) -> float | None:
    """Mean Cohen's kappa (or percent agreement) over all rater pairs.

    Each pair is compared on the items both labeled. Undefined pairs are skipped.
    """
    values: list[float] = []
    for r1, r2 in combinations(raters, 2):
        x, y = pairs_without_none(r1, r2)
        value = cohen_kappa(x, y) if stat == "kappa" else percent_agreement(x, y)
        if value is not None:
            values.append(value)
    return sum(values) / len(values) if values else None
