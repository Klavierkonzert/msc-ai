import math
import os
import re
import numpy as np
import pandas as pd
import sklearn.cluster._kmeans
from sklearn.cluster import KMeans
from threadpoolctl import threadpool_limits



############################# Structure of calls #######################################
#
# cluster_day_profiles(df, ...)  -- Orchestrates feature prep, KMeans, and attaches is_* cols + df.attrs
#   ├── _prepare_clustering_features()         # Adds local date/slot_96, detrended, optional detrended_norm
#   ├── build_daily_profiles()                 # Pivots df into 96-slot local wall-clock daily vectors
#   ├── _fit_profile_kmeans() ─────> CLUSTERS  # Fit KMeans (optional DOW weights + OpenMP thread cap)
#   ├── _infer_cluster_roles() <────────┤      # Maps clusters to role column specs via dow_per_day -> role_specs
#   │     └── _label_cluster_group()    │      # Registers sorted Saturday/Workday subcluster names in role_specs
#   └── df.assign(**is_...) <───────────┘      # Creates is_* cluster cols + union is_workday/is_saturday/is_sunday cols
#        │
#        ▼  df: + 'is_*' columns & df.attrs["cluster_col", "val_col", "role_cols"]
#        |      + auxiliary columns: 'regime', which summarises 'is_...' columns
#        |                           'detrended_mm', which may be used in further analysis, out of scope of this module.
#        │
#        |
#        ├──>plots.plot_datasets_clusters_pca(datasets) -- Plots an nrows x ncols subfigure grid (each cell = 1x2 PCA via plot_clusters_pca)
#        |          ├── cluster_day_profiles()                     # Auto-clusters any dataset without df.attrs["role_cols"]
#        |          └── plot_clusters_pca(df, axes=cell_axes)      # Plots 2D PCA of cluster roles (left) & calendar roles (right)
#        |              ├── build_daily_profiles()               # Builds daily matrix from df.attrs["cluster_col"]
#        |              ├── _compute_cluster_closing_hours()     # Estimates HH:MM closing time per cluster from raw val_col
#        |              │     └── build_daily_profiles()         # Pivots raw df.attrs["val_col"] into 96-slot daily vectors
#        |              ├── _scatter_pca_panel()                 # Renders one grouped 2D PCA scatter subplot with legend
#        |              └── _apply_symlog_if_skewed()            # Switches skewed axes to linear core [-T, T] + log tails
#        |
#        ▼
#     models.py: GAMDecomposer, RobustGAMDecomposer, RLMDecomposer
##########################################################################################


####################################### Clustering day profiles ##################################################

def build_daily_profiles(df: pd.DataFrame, val_col: str = "detrended") -> pd.DataFrame:
    """Pivot ``val_col`` into 96-slot daily vectors (``slot_96`` 0..95) in local wall-clock time.

    Using local wall-clock time (rather than DST-adjusted standard time) keeps human-scheduled
    ramp-up/ramp-down hours aligned across winter and summer months, preventing an artificial
    1-hour-shifted subcluster split. Any repeated fall-back hour is averaged and the single
    missing spring-forward hour is linearly interpolated across slots.
    """
    return (
        df.pivot_table(index="date", columns="slot_96", values=val_col, aggfunc="mean")
        .reindex(columns=range(96))
        .interpolate(axis=1, limit_direction="both")
        .dropna()
    )


def _label_cluster_group(cluster_ids: list[int], clusters: np.ndarray, prefix: str,
                         role_specs: dict[str, tuple[str, int]]) -> None:
    """Sort ``cluster_ids`` by descending size and register ``col -> (label, cid)`` in ``role_specs``."""
    sorted_ids = sorted(cluster_ids, key=lambda c: int((clusters == c).sum()), reverse=True)
    if len(sorted_ids) == 1:
        role_specs[f"is_{prefix.lower()}"] = (prefix, sorted_ids[0])
    else:
        for i, cid in enumerate(sorted_ids, start=1):
            role_specs[f"is_{prefix.lower()}{i}"] = (f"{prefix} {i}", cid)


def _prepare_clustering_features(df: pd.DataFrame, val_col: str, normalize_amplitude: bool,
                                 rolling_window_days: int) -> tuple[pd.DataFrame, str]:
    """Add local wall-clock time keys, rolling (median) baseline, and detrended (optionally scaled) features."""
    df = df.copy()
    # Keep physical DatetimeIndex for uniform rolling windows, but restore local wall-clock time for daily slots
    local_ts = pd.DatetimeIndex(df.index + pd.to_timedelta(df["is_summer_time"].astype(int), unit="h")
                                                 if "is_summer_time" in df.columns else df.index)
    df["date"] = local_ts.normalize()
    df["slot_96"] = local_ts.hour * 4 + local_ts.minute // 15

    rolling = df[val_col].rolling(window=rolling_window_days * 96, center=True)
    df["detrended_mm"] = df[val_col] - rolling.median().bfill().ffill()
    cluster_col = "detrended_mm"
    if normalize_amplitude:
        amp = (rolling.quantile(0.9) - rolling.quantile(0.1)).bfill().ffill().clip(lower=1e-6)
        df["detrended_mm_norm"] = df["detrended_mm"] / amp
        cluster_col = "detrended_mm_norm"
    else:
        df = df.drop(columns=["detrended_mm_norm"], errors="ignore")
    return df, cluster_col


#### The core function-wrapper ###
def _fit_profile_kmeans(daily_profiles: pd.DataFrame, dow_per_day: np.ndarray,
                        n_clusters: int, balance_dow: bool,
                        n_init: int, random_state: int) -> np.ndarray:
    """Fit KMeans on daily profiles with optional day-group weighting and MKL thread cap."""
    sample_weight = None
    if balance_dow:
        day_group = np.where(dow_per_day < 5, 0, dow_per_day)
        group_counts = pd.Series(day_group).map(pd.Series(day_group).value_counts()).to_numpy()
        sample_weight = 1.0 / group_counts

    km = KMeans(n_clusters=n_clusters, n_init=n_init, random_state=random_state)
    chunk_size = getattr(sklearn.cluster._kmeans, "CHUNK_SIZE", None)
    if chunk_size:
        # Cap OpenMP threads to active chunks to prevent Windows MKL/vcomp memory leaks
        n_threads = min(math.ceil(len(daily_profiles) / chunk_size), os.cpu_count() or 1)
        with threadpool_limits(limits=n_threads, user_api="openmp"):
            return km.fit_predict(daily_profiles.values, sample_weight=sample_weight)
    return km.fit_predict(daily_profiles.values, sample_weight=sample_weight)

# Helper function which infers each cluster's label (Sunday, Workday,etc)
def _infer_cluster_roles(clusters: np.ndarray, dow_per_day: np.ndarray, n_clusters: int) -> dict[str, tuple[str, int]]:
    """Map deduced role columns (``is_weekend`` when no Saturday cluster emerges, else ``is_sunday``/``is_saturday*``/``is_workday*``)."""
    sundays = clusters[dow_per_day == 6]
    nonwork_cluster = int(pd.Series(sundays if len(sundays) else clusters).mode()[0])
    remaining = [c for c in range(n_clusters) if c != nonwork_cluster]

    sat_ids = []
    if n_clusters > 2:
        n_sat = max(int((dow_per_day == 5).sum()), 1)
        n_wd = max(int((dow_per_day < 5).sum()), 1)
        sat_ids = [
            c for c in remaining
            if ((clusters == c) & (dow_per_day == 5)).sum() / n_sat
            > ((clusters == c) & (dow_per_day < 5)).sum() / n_wd
        ]
        if len(sat_ids) == len(remaining):
            # Keep the cluster with highest weekday share as Workday
            wd_best = max(sat_ids, key=lambda c: int(((clusters == c) & (dow_per_day < 5)).sum()))
            sat_ids.remove(wd_best)

    # Split into mixed Weekend 1/2 if all non-workday weekend clusters have >=1/3 Sat and >=1/3 Sun; else standard Sunday/Saturday/Weekend
    def _is_mixed_weekend(cid: int) -> bool:
        m = clusters == cid
        n = max(int(m.sum()), 1)
        return (m & (dow_per_day == 5)).sum() >= n / 3 and (m & (dow_per_day == 6)).sum() >= n / 3

    role_specs: dict[str, tuple[str, int]] = {}
    if sat_ids and all(_is_mixed_weekend(c) for c in (nonwork_cluster, *sat_ids)):
        _label_cluster_group([nonwork_cluster, *sat_ids], clusters, "Weekend", role_specs)
    elif sat_ids:
        role_specs["is_sunday"] = ("Sunday", nonwork_cluster)
        _label_cluster_group(sat_ids, clusters, "Saturday", role_specs)
    else:
        role_specs["is_weekend"] = ("Weekend", nonwork_cluster)
    workday_ids = [c for c in remaining if c not in sat_ids]
    if workday_ids:
        _label_cluster_group(workday_ids, clusters, "Workday", role_specs)
    return role_specs


def cluster_day_profiles(df: pd.DataFrame, n_clusters: int = 4,
                        val_col: str = "value", normalize_amplitude: bool = True,
                        rolling_window_days: int = 14, balance_dow: bool = False,
                        n_init: int = 30, random_state: int = 42,
                    ) -> pd.DataFrame:
    """Cluster daily 96-slot detrended profiles and attach per-cluster boolean columns (``is_*``) to ``df``.

    Args:
        df: DataFrame with a 15-minute DatetimeIndex and ``val_col``. If ``is_summer_time``
            is present (added by ``_adjust_dst_offset``), ``date`` and ``slot_96``
            are restored to local wall-clock time for clustering while preserving the uniform
            physical ``DatetimeIndex`` for rolling windows and spline/rolling decomposition.
        n_clusters: Number of clusters onto which daily profiles are mapped:
                    - 5 and more - supports subclustering of both workdays and Saturdays; Sunday as usual.
                    - 4: Default - 2 Workday/Saturday regimes, Saturdays, and Sundays.
                    - 3: Workdays, Saturdays and Sundays.
                    - 2: Workdays and Weekends (``is_workday``, ``is_weekend``; Saturdays map by load shape).
        val_col: Name of the value column to analyze.
        normalize_amplitude: If True, divide ``detrended_mm`` by the centered rolling amplitude
            (90th - 10th percentile) so KMeans clusters by daily schedule shape rather than
            seasonal peak magnitude (exposing Saturday closing-hour regimes at ``k=4``).
        rolling_window_days: Centered rolling window length in days for baseline median and
            amplitude normalization (default 14 days = 1344 slots so holiday weeks don't collapse quantiles).
        balance_dow: If True, weight samples inversely by day-group frequency (Mon-Fri vs.
            Sat vs. Sun) during KMeans fitting so rare day types are not overshadowed by weekdays.
        n_init: Number of KMeans centroid seed restarts.
        random_state: Random seed for reproducibility.
    """
    if n_clusters < 2:
        raise ValueError(f"n_clusters must be at least 2, got {n_clusters}")
    if rolling_window_days < 1:
        raise ValueError(f"rolling_window_days must be at least 1, got {rolling_window_days}")

    df, cluster_col = _prepare_clustering_features(df, val_col, normalize_amplitude, rolling_window_days)
    daily_profiles = build_daily_profiles(df, cluster_col)
    dow_per_day = daily_profiles.index.day_of_week

    clusters = _fit_profile_kmeans(daily_profiles, dow_per_day, n_clusters, balance_dow, n_init, random_state)
    role_specs = _infer_cluster_roles(clusters, dow_per_day, n_clusters)

    stale_role_cols = [
        c for c in df.columns
        if c == "regime" or c.startswith(("is_weekend", "is_sunday", "is_saturday", "is_workday"))
    ]
    cid_to_regime = {cid: col.removeprefix("is_") for col, (_, cid) in role_specs.items()}
    day_regimes = pd.Series([cid_to_regime[int(c)] for c in clusters], index=daily_profiles.index)
    df = df.drop(columns=stale_role_cols).assign(**{
        col: df["date"].isin(daily_profiles.index[clusters == cid])
        for col, (_, cid) in role_specs.items()
    })
    for base in ("is_workday", "is_weekend", "is_saturday", "is_sunday"):
        subcols = [c for c in role_specs if c.startswith(base) and c != base]
        if subcols:
            df[base] = df[subcols].any(axis=1)
    df["regime"] = df["date"].map(day_regimes)
    df.attrs.setdefault("name", "Series")
    df.attrs.update(
        cluster_col=cluster_col,
        val_col=val_col,
        role_cols={col: label for col, (label, _) in role_specs.items()},
    )
    return df


def unite_regimes(df: pd.DataFrame, regime1: str, regime2: str, regime_col: str = "regime",
                    inplace:bool=False) -> pd.DataFrame|None:
    """Merge ``regime2`` into ``regime1`` in ``df[regime_col]``, collapsing to umbrella name when no other variants remain.
    If inplace=True, performs the operation in-place and returns None, otherwise returns a new DataFrame. """
    if regime_col not in df.columns:
        raise ValueError(f"Column {regime_col!r} not found in DataFrame.")
    r1, r2 = regime1.removeprefix("is_"), regime2.removeprefix("is_")
    base1, base2 = re.sub(r"\d+$", "", r1), re.sub(r"\d+$", "", r2)

    existing = set(df[regime_col].dropna().astype(str).unique())
    others_same_base = {v for v in existing if re.sub(r"\d+$", "", v) == base1} - {r1, r2}
    target = base1 if (base1 and base1 == base2 and not others_same_base) else r1
    mask = df[regime_col].isin([r1, r2] if target != r1 else [r2])

    target_df = df if inplace else df.copy()
    target_df[regime_col] = target_df[regime_col].where(~mask, target)
    return None if inplace else target_df

