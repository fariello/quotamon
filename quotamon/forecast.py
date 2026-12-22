"""Shared 4-hour pooled fixed-effects OLS burn-rate forecasting helpers.

Both the terminal dashboard (``quotamon.cli``) and the background collector
baseline forecaster (``quotamon.collector``) import these functions so their
4-hour burn-rate math stays identical across quota reset boundaries.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Optional, Union

RECENT_BURN_WINDOW_SECS = 4 * 3600.0

# Compatible with Python 3.9 at runtime (no PEP 604 union outside annotations).
ForecastPoint = Union[
    tuple[float, float],
    tuple[float, float, Optional[float]],
]


def ols_burn_rate_pct_per_hr(points: Sequence[ForecastPoint]) -> float | None:
    """Compute ordinary least-squares burn rate (%/hr, >= 0) over (ts, pct) points."""
    if len(points) < 2:
        return None
    span = points[-1][0] - points[0][0]
    if span < 60.0:
        return None
    n = float(len(points))
    mean_t = sum(p[0] for p in points) / n
    mean_y = sum(p[1] for p in points) / n
    denom = sum((p[0] - mean_t) ** 2 for p in points)
    if denom <= 1e-9:
        return None
    slope_pct_per_sec = sum((p[0] - mean_t) * (p[1] - mean_y) for p in points) / denom
    return max(0.0, -slope_pct_per_sec * 3600.0)


def pooled_ols_burn_rate_pct_per_hr(
    segments: Sequence[Sequence[ForecastPoint]],
    cutoff_ts: float | None = None,
) -> tuple[float | None, float]:
    """Compute pooled fixed-effects OLS burn rate (%/hr, >= 0) across segments.

    Each contiguous segment (between resets) is centered on its own mean (t, y)
    so a quota reset within the window contributes zero discontinuity bias while
    all pre- and post-reset samples in the window inform the slope.
    """
    num = 0.0
    denom = 0.0
    total_span = 0.0
    for seg in segments:
        pts = [p for p in seg if p[0] >= cutoff_ts] if cutoff_ts is not None else seg
        if len(pts) < 2:
            continue
        span = pts[-1][0] - pts[0][0]
        if span < 60.0:
            continue
        n = float(len(pts))
        mean_t = sum(p[0] for p in pts) / n
        mean_y = sum(p[1] for p in pts) / n
        num += sum((p[0] - mean_t) * (p[1] - mean_y) for p in pts)
        denom += sum((p[0] - mean_t) ** 2 for p in pts)
        total_span += span
    if denom <= 1e-9:
        return None, 0.0
    return max(0.0, -(num / denom) * 3600.0), total_span
