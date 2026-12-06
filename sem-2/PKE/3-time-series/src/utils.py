import re
from typing import Optional, Sequence

import numpy as np
import pandas as pd

######################## REGIME UTILS ########################

REGIME_COLORS = {
    "workday": ("Workday", "#1f77b4"),
    "workday1": ("Workday 1", "#1f77b4"),
    "workday2": ("Workday 2", "#17becf"),
    "weekday": ("Weekday", "#1f77b4"),
    "saturday": ("Saturday", "#ff7f0e"),
    "saturday1": ("Saturday 1", "#ff7f0e"),
    "saturday2": ("Saturday 2", "#fdae6b"),
    "sunday": ("Sunday", "#2ca02c"),
    "weekend": ("Weekend", "#2ca02c"),
    "weekend1": ("Weekend 1", "#2ca02c"),
    "weekend2": ("Weekend 2", "#98df8a"),
}
_EXTRA_REGIME_COLORS = ("#9467bd", "#8c564b", "#e377c2", "#7f7f7f", "#bcbd22", "#d62728")


def resolve_regime_cols(df: pd.DataFrame, regime_cols: Optional[Sequence[str]] = None) -> list[str]:
    """Return active regimes: explicit ``regime_cols``, ``df['regime']`` values if present, else ``is_*`` columns."""
    if regime_cols is not None:
        return list(regime_cols)
    if "regime" in df.columns:
        vals = df["regime"].dropna().unique().tolist()
        key = lambda s: (0 if s.startswith(("workday", "weekday")) else 1 if s.startswith("saturday") else 2 if s.startswith(("sunday", "weekend")) else 3, s)
        return sorted((str(v) for v in vals), key=key)
    workday_col = next((c for c in ("is_workday", "is_weekday") if c in df.columns), None)
    if workday_col is None:
        raise ValueError("DataFrame must contain 'regime' or 'is_workday'/'is_weekday' from clustering.")
    if "is_weekend" in df.columns:
        return [workday_col, "is_weekend"]
    if "is_saturday" in df.columns and "is_sunday" in df.columns:
        return [workday_col, "is_saturday", "is_sunday"]
    raise ValueError("DataFrame must contain either 'is_weekend' or both 'is_saturday' and 'is_sunday'.")


def regime_mask(df: pd.DataFrame, role: str) -> np.ndarray:
    """Boolean mask for a regime name (from boolean column ``df[role]`` or ``df['regime'] == role``)."""
    return df[role].to_numpy(dtype=bool) if role in df.columns else (df["regime"] == role).to_numpy(dtype=bool)


def regime_style(role: str, idx: int = 0) -> tuple[str, str]:
    """Return ``(label, color)`` for a regime key or ``is_*`` column name."""
    key = role.removeprefix("is_")
    default_label = re.sub(r"([a-zA-Z])(\d+)$", r"\1 \2", key).replace("_", " ").title()
    return REGIME_COLORS.get(key, (default_label, _EXTRA_REGIME_COLORS[idx % len(_EXTRA_REGIME_COLORS)]))


######################## DATE UTILS ########################


def closest_weekday(date: pd.Timestamp, target_dayofweek: int = 0) -> pd.Timestamp:
    """Return the date closest to ``date`` (within +-3 days) with ``dayofweek == target_dayofweek``."""
    diff = (target_dayofweek - date.dayofweek) % 7
    if diff > 3:
        diff -= 7
    return date + pd.Timedelta(days=diff)


def resolve_week_period(
    datasets: Sequence[pd.DataFrame],
    period: Optional[str | pd.Timestamp | tuple[str | pd.Timestamp, ...]] = None,
    random_state: Optional[int] = None,
) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Resolve a ``[start, end)`` period (defaulting to a random overlapping Mon-Mon week).

    If ``period`` is a string/Timestamp, returns ``(start, start + 7 days)``. If it is a
    1- or 2-element tuple, uses ``period[0]`` and optional ``period[1]``. When ``None``, picks
    a random Monday-to-Monday week from the overlapping range across ``datasets``.
    """
    if period is not None:
        if isinstance(period, (str, pd.Timestamp)):
            start = pd.Timestamp(period)
            return start, start + pd.Timedelta(days=7)
        start = pd.Timestamp(period[0])
        end = pd.Timestamp(period[1]) if len(period) > 1 and period[1] is not None else start + pd.Timedelta(days=7)
        return start, end

    earliest = max(df.index.min() for df in datasets).ceil("D")
    latest = min(df.index.max() for df in datasets).floor("D")
    max_start = latest - pd.Timedelta(days=7)
    first_monday = earliest + pd.Timedelta(days=(-earliest.dayofweek) % 7)
    last_monday = max_start - pd.Timedelta(days=max_start.dayofweek)
    if last_monday < first_monday:
        raise ValueError(f"Overlapping range ({earliest.date()} to {latest.date()}) does not contain a full Mon-Mon week.")
    offset_days = int(np.random.default_rng(random_state).integers(0, (max_start - earliest).days + 1))
    candidate = earliest + pd.Timedelta(days=offset_days)
    week_start = min(max(closest_weekday(candidate, target_dayofweek=0), first_monday), last_monday)
    return week_start, week_start + pd.Timedelta(days=7)
