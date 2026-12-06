import math

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import numpy as np
import pandas as pd
from sklearn.decomposition import PCA

from ..utils import regime_mask, regime_style, resolve_regime_cols, resolve_week_period
from .clustering import build_daily_profiles, cluster_day_profiles
from .models import (
    BaseDecomposer,
    GAMDecomposer,
    RLMDecomposer,
    RobustGAMDecomposer,
    _infer_slot_spec,
    _local_slot,
    _residual_kpss,
)

####################################################################################################
# clustering.cluster_day_profiles(df,...) for df in datasets
#                                  |
#                                  ▼
######## Plotting PCA of clusters of the daily profiles ##################################################

_DAY_TYPE_STYLES = {
    "Weekday": ("#1f77b4", "o", 14, 0.22),
    "Saturday": ("#ff7f0e", "s", 18, 0.30),
    "Sunday": ("#2ca02c", "^", 18, 0.30),
    "Workday Saturday": ("#9467bd", "D", 40, 0.85),
    "Workday Sunday": ("#e377c2", "P", 55, 0.90),
    "Holiday": ("#d62728", "*", 120, 0.95),
}


def _compute_cluster_closing_hours(df: pd.DataFrame, day_roles: pd.DataFrame,
                                    min_swing_ratio: float = 0.25) -> dict[str, str | None]:
    """Helper for ``plot_clusters_pca()``. Estimate the local closing time (``HH:MM``) for each deduced cluster role.

    Returns ``None`` for flat/non-active regimes whose peak-to-trough swing is below
    ``min_swing_ratio`` of the series-wide daily swing.
    """
    raw_daily = build_daily_profiles(df, df.attrs.get("val_col", "value")).reindex(day_roles.index)
    overall_prof = raw_daily.mean(axis=0).to_numpy()
    overall_swing = float(np.percentile(overall_prof, 85) - np.percentile(overall_prof, 15))

    closing_hours: dict[str, str | None] = {}
    for col in day_roles.columns:
        mask = day_roles[col].to_numpy(dtype=bool)
        if not mask.any():
            closing_hours[col] = None
            continue
        prof = raw_daily.iloc[mask].mean(axis=0).to_numpy()
        low, high = float(np.percentile(prof, 15)), float(np.percentile(prof, 85))
        swing = high - low
        if overall_swing <= 0 or swing < min_swing_ratio * overall_swing:
            closing_hours[col] = None
            continue
        active_slots = np.where(prof >= low + 0.5 * swing)[0]
        close_slot = (int(active_slots[-1]) + 1) % 96
        hour, minute = divmod(close_slot * 15, 60)
        closing_hours[col] = f"{hour:02d}:{minute:02d}"
    return closing_hours


def _scatter_pca_panel(ax: plt.Axes,plot_df: pd.DataFrame,group_col: str,
    styles: dict[object, tuple[str, str, str, int, float]], 
    var_exp: np.ndarray, title: str,show_ylabel: bool = True
) -> None:
    """Plot grouped 2D PCA points and shared axis styling onto ``ax``."""
    for key, (label, color, marker, size, alpha) in styles.items():
        sub = plot_df[plot_df[group_col] == key]
        ax.scatter(sub["PC1"], sub["PC2"], c=color, marker=marker, s=size, alpha=alpha, label=f"{label} ({len(sub)})")

    ax.set_title(title)
    ax.set_xlabel(f"PC1 ({var_exp[0]:.1f}% variance)")
    if show_ylabel:
        ax.set_ylabel(f"PC2 ({var_exp[1]:.1f}% variance)")
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.14), ncol=2, fontsize=8.5, frameon=False)
    ax.grid(True, alpha=0.25)


def _apply_symlog_if_skewed(ax_left: plt.Axes, ax_right: plt.Axes,
    values: np.ndarray,axis: str,  outlier_ratio: float = 2.0, linscale: float = 1.8) -> str:
    """Switch ``axis`` to symmetric log (linear core ``[-T, T]``, log tails) when extreme outliers exist."""
    p01, p99 = np.percentile(values, [1, 99])
    core = max(abs(float(p01)), abs(float(p99)), 1e-6)
    vmin, vmax = float(values.min()), float(values.max())
    if max(abs(vmin), abs(vmax)) <= outlier_ratio * core:
        return ""

    # Round threshold neatly up so the 1%..99% main mass stays strictly on the linear scale
    step = 10 ** math.floor(math.log10(core)) / 2
    linthresh = math.ceil((core * 1.05) / step) * step

    # Build explicit linear ticks inside [-linthresh, linthresh] plus tidy outer ticks
    lin_ticks = np.linspace(-linthresh, linthresh, 5)
    outer_ticks = []
    for sign, bound in ((-1, vmin), (1, vmax)):
        if sign * bound > linthresh:
            exp = 0
            while True:
                for mult in (1, 2, 5):
                    val = mult * (10 ** exp)
                    if linthresh < val <= abs(bound) * 1.15:
                        outer_ticks.append(sign * val)
                if 10 ** exp > abs(bound):
                    break
                exp += 1
    ticks = sorted({round(float(t), 6) for t in (*lin_ticks, *outer_ticks) if vmin - linthresh * 0.25 <= t <= vmax + linthresh * 0.25})

    target_axis = ax_left.xaxis if axis == "x" else ax_left.yaxis
    if axis == "x":
        ax_left.set_xscale("symlog", linthresh=linthresh, linscale=linscale)
    else:
        ax_left.set_yscale("symlog", linthresh=linthresh, linscale=linscale)
    target_axis.set_major_locator(mticker.FixedLocator(ticks))
    target_axis.set_major_formatter(mticker.FuncFormatter(lambda x, _: f"{x:g}"))

    for ax in (ax_left, ax_right):
        for bound in (-linthresh, linthresh):
            if (bound < 0 and vmin < bound) or (bound > 0 and vmax > bound):
                (ax.axvline if axis == "x" else ax.axhline)(bound, color="gray", ls="--", lw=0.8, alpha=0.45)

    return f" [linear ≤ {linthresh:g}, log beyond]"


def plot_clusters_pca(df: pd.DataFrame, random_state: int = 42,
                      axes: np.ndarray | tuple[plt.Axes, plt.Axes] | None = None) -> None:
    """Visualize daily profile clusters (from ``regime`` or ``is_*`` columns) and calendar roles in 2D PCA space.

    Calendar roles (Weekday, Saturday, Sunday, Holiday, Workday Saturday/Sunday) are deduced
    directly from ``daily_profiles.index.day_of_week`` combined with the active regimes.
    When ``axes`` is provided (a 2-element sequence), draws into those subplots without creating
    a new figure or calling ``plt.show()``. Axes automatically use ``symlog`` (linear main mass,
    log outlier tails) when extreme outliers are present.
    """
    daily_profiles = build_daily_profiles(df, df.attrs.get("cluster_col", "detrended_mm"))

    dow = daily_profiles.index.day_of_week
    pca = PCA(n_components=2, random_state=random_state)
    coords_2d = pca.fit_transform(daily_profiles.values)
    var_exp = pca.explained_variance_ratio_ * 100

    fallback_cols = list(df.attrs["role_cols"]) if ("regime" not in df.columns and "role_cols" in df.attrs) else None
    regimes = resolve_regime_cols(df, fallback_cols)
    day_roles = (
        pd.DataFrame({r: regime_mask(df, r) for r in regimes}, index=df.index)
        .groupby(df["date"])
        .first()
        .reindex(daily_profiles.index)
        .fillna(False)
    )
    wd_cols = [r for r in regimes if r.removeprefix("is_").startswith(("workday", "weekday"))]
    is_wd_cluster = day_roles[wd_cols].any(axis=1).to_numpy(dtype=bool) if wd_cols else np.zeros(len(dow), dtype=bool)
    wknd_cols = [r for r in regimes if r.removeprefix("is_").startswith("weekend")]
    if wknd_cols:
        is_holiday = (dow < 5) & day_roles[wknd_cols].any(axis=1).to_numpy(dtype=bool)
    else:
        sun_cols = [r for r in regimes if r.removeprefix("is_").startswith("sunday")]
        is_holiday = (dow < 6) & (day_roles[sun_cols].any(axis=1).to_numpy(dtype=bool) if sun_cols else False)

    plot_df = pd.DataFrame(
        {
            "PC1": coords_2d[:, 0],
            "PC2": coords_2d[:, 1],
            "role_col": day_roles.idxmax(axis=1).where(day_roles.any(axis=1), ""),
            "day_type": np.select(
                [is_holiday, (dow == 5) & is_wd_cluster, (dow == 6) & is_wd_cluster, dow == 5, dow == 6],
                ["Holiday", "Workday Saturday", "Workday Sunday", "Saturday", "Sunday"],
                default="Weekday",
            ),
        },
        index=daily_profiles.index,
    )
    closing_hours = _compute_cluster_closing_hours(df, day_roles)
    cluster_styles = {}
    centroids_2d: dict[str, tuple[float, float, str, str]] = {}
    for idx, col in enumerate(regimes):
        role, color = regime_style(col, idx)
        ch = closing_hours[col]
        ch_tag = f"closes {ch}" if ch is not None else "flat"
        cluster_styles[col] = (role, color, "o", 20, 0.5)
        mask = day_roles[col].to_numpy(dtype=bool)
        if mask.any():
            cx, cy = coords_2d[mask].mean(axis=0)
            centroids_2d[col] = (float(cx), float(cy), f"{role}\n{ch_tag}", color)
    day_styles = {name: (name, *style) for name, style in _DAY_TYPE_STYLES.items()}

    own_fig = axes is None
    if own_fig:
        fig, axes = plt.subplots(1, 2, figsize=(14, 6), dpi=120, sharex=True, sharey=True)
    else:
        axes[1].sharex(axes[0])
        axes[1].sharey(axes[0])
        axes[1].tick_params(labelleft=False)

    ds_name = df.attrs.get("name", "Series")
    _scatter_pca_panel(axes[0], plot_df, "role_col", cluster_styles, var_exp,
                        f"{ds_name} — KMeans (k={len(regimes)}) Clusters in 2D PCA Space")
    active_cols = list(centroids_2d.keys())
    for col, (cx, cy, label_txt, color) in centroids_2d.items():
        axes[0].scatter(cx, cy, c=color, marker="X", s=140, edgecolors="black", linewidths=1.2, zorder=5)
        # Offset away from nearest neighboring centroid to avoid label collisions
        others = [o for o in active_cols if o != col]
        nearest = min(others, key=lambda o: float(np.hypot(centroids_2d[o][0] - cx, centroids_2d[o][1] - cy))) if others else col
        place_above = (not others) or (centroids_2d[nearest][1] <= cy)
        axes[0].annotate(label_txt, xy=(cx, cy), xytext=(0, 12 if place_above else -13),
                        textcoords="offset points", ha="center", va="bottom" if place_above else "top",
                        fontsize=8, fontweight="bold",
                        bbox={"boxstyle": "round,pad=0.25", "facecolor": "white", "edgecolor": color, "alpha": 0.88},
                        zorder=6)

    _scatter_pca_panel(axes[1], plot_df, "day_type", day_styles, var_exp,
                        f"{ds_name} — Holidays & Workday Weekends vs. Calendar", show_ylabel=False)

    x_note = _apply_symlog_if_skewed(axes[0], axes[1], coords_2d[:, 0], "x")
    y_note = _apply_symlog_if_skewed(axes[0], axes[1], coords_2d[:, 1], "y")
    if x_note:
        axes[0].set_xlabel(f"PC1 ({var_exp[0]:.1f}% variance){x_note}")
        axes[1].set_xlabel(f"PC1 ({var_exp[0]:.1f}% variance){x_note}")
    if y_note:
        axes[0].set_ylabel(f"PC2 ({var_exp[1]:.1f}% variance){y_note}")
    axes[0].margins(x=0.08, y=0.14)

    if own_fig:
        fig.tight_layout()
        plt.show()


def plot_datasets_clusters_pca(datasets: list[pd.DataFrame], random_state: int = 42, **cluster_kwargs) -> None:
    """Plot 2D PCA cluster and calendar-role panels across datasets in a ``ceil(sqrt(n)) x floor(sqrt(n))`` grid.

    Each grid cell is a ``1 x 2`` subfigure rendered by ``plot_clusters_pca``. Falls back to
    ``ceil(n / nrows)`` columns when ``ceil(sqrt(n)) * floor(sqrt(n)) < n`` (e.g. ``n = 3, 5, 7``).
    Reuses precomputed ``is_*`` clusters when already present on a DataFrame, otherwise runs
    ``cluster_day_profiles(df, random_state=random_state, **cluster_kwargs)`` first.
    """
    if not datasets:
        raise ValueError("No datasets to plot")

    n = len(datasets)
    nrows = math.ceil(math.sqrt(n))
    ncols = max(math.floor(math.sqrt(n)), math.ceil(n / nrows))

    fig = plt.figure(figsize=(13 * ncols, 6 * nrows), dpi=120, layout="constrained")
    subfigs = fig.subfigures(nrows, ncols, squeeze=False, wspace=0.05, hspace=0.08)
    for subfig, ds in zip(subfigs.flat, datasets):
        clustered = ds if ("regime" in ds.columns or "role_cols" in ds.attrs) else cluster_day_profiles(ds, random_state=random_state, **cluster_kwargs)
        cell_axes = subfig.subplots(1, 2, sharex=True, sharey=True)
        plot_clusters_pca(clustered, random_state=random_state, axes=cell_axes)

    plt.show()


####################################################################################################
# models.(GAMDecomposer | RobustGAMDecomposer | RLMDecomposer).fit_decompose(df)
#                                  |
#                                  ▼
######## Plotting Decomposition Diagnostics & Weekly Overlays ######################################
def _infer_decomp_cols(df: pd.DataFrame, val_col: str | None = None) -> dict[str, object]:
    """Infer decomposition column names and mode (additive vs multiplicative) from ``df``."""
    base_col = df.attrs.get("baseline_col", "baseline_mm" if "baseline_mm" in df.columns else "baseline")
    t_col = df.attrs.get("trend_col", "trend")
    a_col = df.attrs.get("annual_col", "seasonal_annual")
    d_col = df.attrs.get("daily_col", "seasonal_daily")
    return {
        "val_col": val_col or df.attrs.get("val_col", "value"),
        "resid_col": df.attrs.get("resid_col", "resid"),
        "baseline_col": base_col,
        "trend_col": t_col,
        "annual_col": a_col,
        "daily_col": d_col,
        "is_mult": {base_col, "diurnal_multiplier"}.issubset(df.columns),
    }


def _plot_diurnal_panel(ax: plt.Axes, df: pd.DataFrame, name: str, is_mult: bool, daily_col: str, include_range: bool = False) -> None:
    """Plot learned regime diurnal curves onto ``ax``."""
    step_min, slots_per_day = _infer_slot_spec(df)
    slot, hours = _local_slot(df, minutes_per_slot=step_min), np.arange(slots_per_day) * (step_min / 60.0)
    for idx, col in enumerate(resolve_regime_cols(df, df.attrs.get("regime_cols"))):
        label, color = regime_style(col, idx)
        mask = regime_mask(df, col)
        curve = df.loc[mask, daily_col].groupby(slot[mask]).mean().reindex(range(slots_per_day))
        if include_range:
            suffix = "x" if is_mult else ""
            label = f"{label} ({curve.min():.2f}..{curve.max():.2f}{suffix})"
        ax.plot(hours, curve, color=color, lw=2.0, label=label)
    ax.axhline(1.0 if is_mult else 0.0, color="gray", ls=":", lw=0.9)
    ax.set_title(f"{name} - Learned Diurnal {'Multipliers' if is_mult else 'Effects'}")
    ax.set_xlabel("Local Hour")
    if is_mult:
        ax.set_ylabel("Multiplier (× Baseline)")
    ax.set_xticks(range(0, 25, 4))
    ax.legend(fontsize=8.5)
    ax.grid(True, alpha=0.25)


def _resolve_decomposed(datasets: list[pd.DataFrame], val_col: str, method: str | BaseDecomposer) -> list[pd.DataFrame]:
    if not datasets:
        raise ValueError("No datasets to plot")
    if isinstance(method, BaseDecomposer):
        fit_fn = method.fit_decompose
    else:
        builders = {
            "gam": lambda: GAMDecomposer(val_col=val_col),
            "robust_gam": lambda: RobustGAMDecomposer(val_col=val_col),
            "gam_mean": lambda: GAMDecomposer(val_col=val_col, use_rolling_baseline=True),
            "rlm": lambda: RLMDecomposer(val_col=val_col, use_rolling_baseline=False, daily_dof=24),
            "rlm_mean": lambda: RLMDecomposer(val_col=val_col),
            "rlm_median": lambda: RLMDecomposer(val_col=val_col, detrended_col="detrended_mm", baseline_col="baseline_mm", baseline_agg="median", rolling_window_days=14),
        }
        factory = builders.get(method.lower())
        if factory is None:
            raise ValueError(f"Unknown method {method!r}; expected one of {tuple(builders)}.")
        fit_fn = lambda ds: factory().fit_decompose(ds)

    out = []
    for ds in datasets:
        c = _infer_decomp_cols(ds, val_col)
        is_done = c["resid_col"] in ds.columns and (
            {c["trend_col"], c["annual_col"], c["daily_col"]}.issubset(ds.columns) or c["is_mult"]
        )
        out.append(ds if is_done else fit_fn(ds))
    return out


def plot_decomposition(df: pd.DataFrame, val_col: str | None = None, axes: np.ndarray | None = None) -> None:
    """Plot decomposition trend/baseline, learned regime diurnal curves, and ``resid`` with KPSS check."""
    own_fig = axes is None
    if own_fig:
        fig, axes = plt.subplots(1, 3, figsize=(16, 4.2), dpi=120)

    c = _infer_decomp_cols(df, val_col)
    val_col, resid_col, baseline_col = c["val_col"], c["resid_col"], c["baseline_col"]
    trend_col, annual_col, daily_col_attr, is_mult = c["trend_col"], c["annual_col"], c["daily_col"], c["is_mult"]
    name, model_name = df.attrs.get("name", "Series"), df.attrs.get("model_name", "Decomp")
    r2 = df.attrs.get("model_r2", 1.0 - df[resid_col].var() / max(df[val_col].var(), 1e-12))

    if is_mult:
        agg_word = "Average" if df.attrs.get("baseline_agg") == "mean" else "Median"
        axes[0].plot(df.index, df[baseline_col], color="#1f77b4", lw=1.2, label=f"Moving {agg_word} Baseline")
        axes[0].set_title(f"{name} ({model_name}) - {agg_word} Baseline")
    else:
        axes[0].plot(df.index, df[trend_col] + df[annual_col], color="#1f77b4", lw=1.2, label="Trend + Annual")
        axes[0].plot(df.index, df[trend_col], color="black", ls="--", lw=1.5, label="Trend")
        axes[0].set_title(f"{name} ({model_name}) - Trend & Annual")
    axes[0].set_ylabel("Value")
    axes[0].legend(fontsize=8.5)
    axes[0].grid(True, alpha=0.25)
    axes[0].tick_params(axis="x", rotation=25)

    _plot_diurnal_panel(axes[1], df, name, is_mult, "diurnal_multiplier" if is_mult else daily_col_attr)

    resid = df[resid_col]
    k_stat, k_crit, k_p = (
        (df.attrs["kpss_stat"], df.attrs["kpss_crit_5pct"], df.attrs["kpss_p"])
        if {"kpss_stat", "kpss_crit_5pct", "kpss_p"}.issubset(df.attrs)
        else _residual_kpss(resid.to_numpy())
    )
    axes[2].plot(df.index, resid, color="#555555", lw=0.35, alpha=0.8)
    axes[2].axhline(0.0, color="crimson", ls="--", lw=0.9)
    axes[2].set_title(f"{name} - Residuals (R²={r2:.3f}, std={resid.std():.2f}, KPSS={k_stat:.2f} [5%={k_crit:.2f}, p={k_p:.2f}])", fontsize=10)
    axes[2].grid(True, alpha=0.25)
    axes[2].tick_params(axis="x", rotation=25)

    if own_fig:
        fig.tight_layout()
        plt.show()


def plot_datasets_decomposition(datasets: list[pd.DataFrame], val_col: str = "value", method: str | BaseDecomposer = "gam") -> None:
    """Plot ``N x 3`` decomposition diagnostics; ``method`` can be a :class:`BaseDecomposer` or name in ``{'gam', 'robust_gam', 'gam_mean', 'rlm', 'rlm_mean', 'rlm_median'}``."""
    resolved = _resolve_decomposed(datasets, val_col, method)
    fig, axes = plt.subplots(len(resolved), 3, figsize=(16, 3.8 * len(resolved)), dpi=120, squeeze=False)
    for row_axes, dec in zip(axes, resolved):
        plot_decomposition(dec, val_col=val_col, axes=row_axes)
    fig.tight_layout()
    plt.show()


def plot_week_decomposition(df: pd.DataFrame, week_period: str | pd.Timestamp | tuple[str | pd.Timestamp, ...] | None = None,
    val_col: str | None = None, axes: np.ndarray | None = None):
    """Plot a sampled week (actual, fitted, baseline) alongside learned daily regime profiles."""
    own_fig = axes is None
    if own_fig:
        fig, axes = plt.subplots(1, 2, figsize=(16, 3.8), dpi=120, gridspec_kw={"width_ratios": [2.1, 1.0]})

    c = _infer_decomp_cols(df, val_col)
    val_col, resid_col, baseline_col = c["val_col"], c["resid_col"], c["baseline_col"]
    trend_col, annual_col, daily_col_attr, is_mult = c["trend_col"], c["annual_col"], c["daily_col"], c["is_mult"]
    name, model_name = df.attrs.get("name", "Series"), df.attrs.get("model_name", "Decomp")

    wk_start, wk_end = resolve_week_period([df], week_period)
    wk = df.loc[(df.index >= wk_start) & (df.index < wk_end)]
    if wk.empty:
        raise ValueError(f"No rows found in {name} for window [{wk_start:%Y-%m-%d}, {wk_end:%Y-%m-%d}).")

    reg_cols = resolve_regime_cols(df, df.attrs.get("regime_cols"))
    wk_dates = wk["date"] if "date" in wk.columns else pd.DatetimeIndex(wk.index).normalize()
    day_df = pd.DataFrame({r: regime_mask(wk, r) for r in reg_cols}, index=wk.index).assign(_date=wk_dates).groupby("_date")[reg_cols].first()
    labels = {r: regime_style(r, i)[0] for i, r in enumerate(reg_cols)}
    day_labels = {d: labels[r] for d, r in day_df.idxmax(axis=1).items()}

    y_wk = wk[val_col]
    y_fit = wk[val_col] - wk[resid_col]
    base_wk = wk[baseline_col] if is_mult else (wk[trend_col] + wk[annual_col])
    base_lbl = f"Moving {'Average' if df.attrs.get('baseline_agg') == 'mean' else 'Median'} Baseline" if is_mult else "Trend + Annual"
    wk_mae = float((y_wk - y_fit).abs().mean())
    wk_r2 = float(1.0 - wk[resid_col].var() / max(y_wk.var(), 1e-12))

    axes[0].plot(wk.index, y_wk, color="#1f77b4", lw=1.25, alpha=0.85, label="Actual `value`")
    axes[0].plot(wk.index, y_fit, color="crimson", lw=1.5, ls="--", label=f"{model_name} Fitted")
    axes[0].plot(wk.index, base_wk, color="black", lw=1.2, ls=":", label=base_lbl)

    step_min, _ = _infer_slot_spec(df)
    step_td = pd.Timedelta(minutes=step_min)
    ymin, ymax = min(float(y_wk.min()), float(y_fit.min())), max(float(y_wk.max()), float(y_fit.max()))
    span = max(ymax - ymin, 1e-6)
    for d, d_rows in wk.groupby(wk_dates):
        t0, t1 = d_rows.index[0], d_rows.index[-1] + step_td
        if pd.Timestamp(d).dayofweek >= 5:
            axes[0].axvspan(t0, t1, color="gray", alpha=0.08)
        axes[0].text(t0 + (t1 - t0) / 2, ymax + 0.02 * span, f"{d:%a %m-%d}\n{day_labels.get(d, '')}", ha="center", va="bottom", fontsize=7.5)

    axes[0].set_ylim(ymin - 0.05 * span, ymax + 0.34 * span)
    axes[0].set_title(f"{name} - Sample Week {wk_start:%Y-%m-%d} to {(wk_end - step_td):%Y-%m-%d} (Week R²={wk_r2:.3f}, MAE={wk_mae:.2f})", fontsize=10.5, fontweight="bold")
    axes[0].set_ylabel("Value")
    axes[0].xaxis.set_major_locator(mdates.DayLocator())
    axes[0].xaxis.set_major_formatter(mdates.DateFormatter("%a %m-%d"))
    axes[0].legend(loc="upper left", fontsize=8, ncol=3)
    axes[0].grid(True, alpha=0.25)

    _plot_diurnal_panel(axes[1], df, name, is_mult, "diurnal_multiplier" if is_mult else daily_col_attr, include_range=True)

    if own_fig:
        fig.tight_layout()
        plt.show()


def plot_datasets_week_decomposition(datasets: list[pd.DataFrame], week_period: str | pd.Timestamp | tuple[str | pd.Timestamp, ...] | None = None,
                                     val_col: str = "value", method: str | BaseDecomposer = "rlm_mean"):
    """Plot ``N x 2`` grid of sampled weekly fits and learned daily profiles across datasets."""
    resolved = _resolve_decomposed(datasets, val_col, method)
    wk_start, wk_end = resolve_week_period(resolved, week_period)
    fig, axes = plt.subplots(len(resolved), 2, figsize=(16, 3.3 * len(resolved)), dpi=120, gridspec_kw={"width_ratios": [2.1, 1.0]}, squeeze=False)
    for row_axes, dec in zip(axes, resolved):
        plot_week_decomposition(dec, week_period=(wk_start, wk_end), val_col=val_col, axes=row_axes)
    fig.tight_layout()
    plt.show()
