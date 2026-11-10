"""Estimators for the three planned statistics (10 Nov review, statistics lens).

Everything here works on plain Python rows, so it runs before frames exist and
is easy to test. The outlet is the unit of resampling: a few outlets dominate
each language, and row-level standard errors were about 4 times too small.

- ``outlet_bootstrap``: pooled and equal-outlet shares with outlet-bootstrap intervals
- ``rogan_gladen``: frame prevalence corrected for the matcher's measured error
- ``onset_threshold``, ``day_of_share``: robust onsets instead of the raw first date
- ``kaplan_meier``: time to first use of a frame per outlet, censored at its last day
- ``benjamini_hochberg``: false discovery control for exploratory cells
"""
from __future__ import annotations

import datetime as dt
import math
import random
import statistics as S
from collections import defaultdict
from typing import Callable, Iterable, Sequence


def outlet_bootstrap(rows: Iterable[dict], pred: Callable[[dict], bool], outlet_key: str = "source_name",
                     reps: int = 2000, seed: int = 7, alpha: float = 0.05) -> dict:
    """Share of rows where ``pred`` holds, pooled and with every outlet weighted
    equally, each with a percentile interval from resampling outlets."""
    by: dict[str, list[bool]] = defaultdict(list)
    for r in rows:
        by[r[outlet_key]].append(bool(pred(r)))
    outlets = list(by.values())
    if not outlets:
        return {"outlets": 0}

    def pooled(os):
        n = sum(len(o) for o in os)
        return sum(sum(o) for o in os) / n if n else float("nan")

    def equal(os):
        return S.fmean(sum(o) / len(o) for o in os)

    rnd = random.Random(seed)
    sp, se = [], []
    for _ in range(reps):
        pick = [outlets[rnd.randrange(len(outlets))] for _ in outlets]
        sp.append(pooled(pick))
        se.append(equal(pick))
    sp.sort()
    se.sort()
    lo, hi = int(alpha / 2 * reps), int((1 - alpha / 2) * reps) - 1
    hhi = sum((len(o) / sum(len(x) for x in outlets)) ** 2 for o in outlets)
    return {"outlets": len(outlets), "effective_outlets": round(1 / hhi, 1), "rows": sum(len(o) for o in outlets),
            "pooled": pooled(outlets), "pooled_ci": (sp[lo], sp[hi]),
            "equal_outlet": equal(outlets), "equal_outlet_ci": (se[lo], se[hi])}


def rogan_gladen(observed: float, sensitivity: float, specificity: float) -> float:
    """True prevalence from an observed share and the matcher's sensitivity (recall)
    and specificity (1 - false positive rate), clipped to [0, 1]."""
    denom = sensitivity + specificity - 1
    if denom <= 0:
        raise ValueError("sensitivity + specificity must exceed 1")
    return min(1.0, max(0.0, (observed + specificity - 1) / denom))


def daily_counts(days: Iterable[dt.date], start: dt.date, end: dt.date) -> list[int]:
    c: dict[dt.date, int] = defaultdict(int)
    for d in days:
        c[d] += 1
    return [c[start + dt.timedelta(i)] for i in range((end - start).days + 1)]


def onset_threshold(counts: Sequence[float], start: dt.date, baseline_days: int = 14, window: int = 3,
                    k: float = 2.0, min_count: float = 3) -> dt.date | None:
    """First day the rolling ``window``-day count exceeds the mean of the first
    ``baseline_days`` plus ``k`` standard deviations (and at least ``min_count``).
    Apply the same rule to news and social series."""
    if len(counts) < baseline_days + window:
        return None
    base = [sum(counts[i:i + window]) for i in range(baseline_days - window + 1)]
    cut = max(min_count, S.fmean(base) + k * (S.pstdev(base) if len(base) > 1 else 0))
    for i in range(baseline_days, len(counts) - window + 1):
        if sum(counts[i:i + window]) > cut:
            return start + dt.timedelta(i)
    return None


def day_of_share(counts: Sequence[float], start: dt.date, share: float = 0.1) -> dt.date | None:
    """Day the cumulative count reaches ``share`` of the window total (T10 for 0.1)."""
    total = sum(counts)
    if not total:
        return None
    run = 0.0
    for i, c in enumerate(counts):
        run += c
        if run >= share * total:
            return start + dt.timedelta(i)
    return None


def kaplan_meier(durations: Sequence[float], observed: Sequence[bool]) -> list[tuple[float, float]]:
    """Survival curve [(time, S(t))] for time to first frame use per outlet.
    ``observed`` is False for outlets that never used the frame (censored at
    their last day of coverage)."""
    pairs = sorted(zip(durations, observed))
    at_risk, s, out = len(pairs), 1.0, []
    i = 0
    while i < len(pairs):
        t = pairs[i][0]
        events = sum(1 for d, e in pairs if d == t and e)
        n_t = sum(1 for d, _ in pairs if d == t)
        if events:
            s *= 1 - events / at_risk
            out.append((t, s))
        at_risk -= n_t
        i += n_t
    return out


def benjamini_hochberg(pvalues: Sequence[float], q: float = 0.05) -> list[bool]:
    """Which hypotheses are rejected at false discovery rate ``q``."""
    m = len(pvalues)
    order = sorted(range(m), key=lambda i: pvalues[i])
    k = 0
    for rank, i in enumerate(order, 1):
        if pvalues[i] <= rank / m * q:
            k = rank
    keep = set(order[:k])
    return [i in keep for i in range(m)]


def wilson(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson interval for a proportion, e.g. precision on a validation sample."""
    if n == 0:
        return (0.0, 1.0)
    p = successes / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return ((c - h) / d, (c + h) / d)
