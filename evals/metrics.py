"""Statistics for the benchmark: confidence intervals, paired significance, agreement. Pure functions."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass


def rate(numerator: int | float, denominator: int | float) -> float | None:
    """A ratio, or None when the denominator is empty (reported as n/a rather than a fake 0% or 100%)."""
    return None if denominator == 0 else numerator / denominator


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile (numpy's default method)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    position = (len(ordered) - 1) * pct / 100.0
    low, high = math.floor(position), math.ceil(position)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def wilson_ci(successes: int, n: int, *, z: float = 1.959964) -> tuple[float, float]:
    """Wilson score interval for a binomial proportion (95% by default). Unlike a percentile bootstrap or the
    normal approximation it stays informative at 0% and 100%: 100/100 passes is [96.3%, 100%], not [100%, 100%]."""
    if n == 0:
        return (0.0, 1.0)  # no evidence either way
    p = successes / n
    denominator = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denominator
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator
    return (max(0.0, centre - margin), min(1.0, centre + margin))


@dataclass(frozen=True)
class McNemarResult:
    only_a: int  # A correct, B wrong
    only_b: int  # B correct, A wrong
    p_value: float


def mcnemar_exact(a: Sequence[bool], b: Sequence[bool]) -> McNemarResult:
    """Exact (binomial) McNemar test on paired per-case outcomes - the right test for two systems
    evaluated on the same cases. Two-sided; p=1.0 when there are no discordant pairs."""
    if len(a) != len(b):
        raise ValueError("paired outcomes must have equal length")
    only_a = sum(1 for x, y in zip(a, b, strict=True) if x and not y)
    only_b = sum(1 for x, y in zip(a, b, strict=True) if y and not x)
    n = only_a + only_b
    if n == 0:
        return McNemarResult(only_a, only_b, 1.0)
    k = min(only_a, only_b)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2**n
    return McNemarResult(only_a, only_b, min(1.0, 2 * tail))


@dataclass(frozen=True)
class PRF:
    precision: float | None
    recall: float | None
    f1: float | None
    tp: int
    fp: int
    fn: int
    tn: int


def precision_recall_f1(predicted: Sequence[bool], actual: Sequence[bool]) -> PRF:
    tp = sum(1 for p, a in zip(predicted, actual, strict=True) if p and a)
    fp = sum(1 for p, a in zip(predicted, actual, strict=True) if p and not a)
    fn = sum(1 for p, a in zip(predicted, actual, strict=True) if a and not p)
    tn = sum(1 for p, a in zip(predicted, actual, strict=True) if not p and not a)
    precision = rate(tp, tp + fp)
    recall = rate(tp, tp + fn)
    f1 = None
    if precision is not None and recall is not None:
        f1 = 0.0 if precision + recall == 0 else 2 * precision * recall / (precision + recall)
    return PRF(precision, recall, f1, tp, fp, fn, tn)


def cohen_kappa(rater_a: Sequence[object], rater_b: Sequence[object]) -> float:
    """Cohen's kappa for two raters over the same items (nominal labels)."""
    if len(rater_a) != len(rater_b) or not rater_a:
        raise ValueError("kappa needs two equally long, non-empty label sequences")
    labels = sorted({*map(str, rater_a), *map(str, rater_b)})
    n = len(rater_a)
    observed = sum(1 for x, y in zip(rater_a, rater_b, strict=True) if str(x) == str(y)) / n
    expected = sum(
        (sum(1 for x in rater_a if str(x) == label) / n) * (sum(1 for y in rater_b if str(y) == label) / n)
        for label in labels
    )
    if expected == 1.0:
        return 1.0  # both raters used one identical label throughout: perfect (degenerate) agreement
    return (observed - expected) / (1 - expected)


def weighted_kappa(
    rater_a: Sequence[int], rater_b: Sequence[int], *, categories: Sequence[int], weights: str = "linear"
) -> float:
    """Weighted kappa for ordinal scales (1-5 rubric): near-misses count as partial agreement."""
    if len(rater_a) != len(rater_b) or not rater_a:
        raise ValueError("kappa needs two equally long, non-empty label sequences")
    index = {category: i for i, category in enumerate(categories)}
    k = len(categories)
    n = len(rater_a)
    observed = [[0.0] * k for _ in range(k)]
    for x, y in zip(rater_a, rater_b, strict=True):
        observed[index[x]][index[y]] += 1 / n
    row = [sum(observed[i]) for i in range(k)]
    col = [sum(observed[i][j] for i in range(k)) for j in range(k)]

    def weight(i: int, j: int) -> float:
        distance = abs(i - j) / (k - 1)
        return distance if weights == "linear" else distance**2

    observed_disagreement = sum(weight(i, j) * observed[i][j] for i in range(k) for j in range(k))
    expected_disagreement = sum(weight(i, j) * row[i] * col[j] for i in range(k) for j in range(k))
    if expected_disagreement == 0:
        return 1.0
    return 1 - observed_disagreement / expected_disagreement


def confusion_matrix(
    rater_a: Sequence[object], rater_b: Sequence[object], labels: Sequence[object]
) -> list[list[int]]:
    """rows = rater A (human), columns = rater B (judge)."""
    position = {str(label): i for i, label in enumerate(labels)}
    matrix = [[0] * len(labels) for _ in labels]
    for x, y in zip(rater_a, rater_b, strict=True):
        matrix[position[str(x)]][position[str(y)]] += 1
    return matrix
