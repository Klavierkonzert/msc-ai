from dataclasses import dataclass
import warnings

import numpy as np
import pandas as pd
import statsmodels.api as sm
import statsmodels.gam.smooth_basis as sb
from statsmodels.gam.api import GLMGam
from statsmodels.tsa.stattools import kpss

from ..utils import regime_mask, resolve_regime_cols

MINUTES_PER_SLOT = 15
SLOTS_PER_DAY = 24 * 60 // MINUTES_PER_SLOT


############################# Structure of calls #######################################
#
# BaseDecomposer.fit_decompose(df)  -- Template workflow: fit(df) -> _decompose_fitted(df) -> _finalize(...)
#   ├── Shared prep:
#   │     ├── _time_features()        # Normalized t_norm, annual year_phase, local wall-clock slot index
#   │     ├── _daily_role_bases()     # Centered cyclic cubic spline basis (0..slots_per_day) masked by regime_mask
#   │     └── _resolve_baseline()     # Slow envelope (reuses detrended_col or centered rolling_window_days agg)
#   │
#   ├── 1. GAMDecomposer(BaseDecomposer)             # Penalized GLMGam (L2 loss: trend B-spline + annual/daily cyclic)
#   │        └── RobustGAMDecomposer(GAMDecomposer)  # Swaps _solve() for penalized Huber IRLS (MAD scale + HuberT)
#   │
#   └── 2. RLMDecomposer(BaseDecomposer)             # Pure sm.RLM (HuberT): 21d MA multiplicative log-fit (default)
#         │                                          # or unpenalized additive B-spline + annual Fourier harmonics
#         ▼
#   df: + fitted components, y_fitted, resid & df.attrs (model_r2, kpss_stat, kpss_crit_5pct, kpss_p)
#         │
#         └──> plots.py: plot_datasets_decomposition(), plot_datasets_week_decomposition()
##########################################################################################


def _infer_slot_spec(df: pd.DataFrame, default_minutes: int = MINUTES_PER_SLOT) -> tuple[int, int]:
    """Infer ``(minutes_per_slot, slots_per_day)`` from ``df.index``, falling back to ``default_minutes``."""
    diffs = df.index.to_series().diff()
    pos = diffs[diffs > pd.Timedelta(0)]
    step_min = int(round(pos.median().total_seconds() / 60.0)) if len(pos) else default_minutes
    if step_min <= 0 or 1440 % step_min != 0:
        raise ValueError(f"Unsupported sampling interval {step_min} min; must evenly divide 1440 min/day.")
    return step_min, 1440 // step_min

def _local_slot(df: pd.DataFrame, slot_col: str | None = None, minutes_per_slot: int | None = None) -> np.ndarray:
    """Return local wall-clock slot indices ``0 .. slots_per_day - 1``."""
    if minutes_per_slot is None:
        minutes_per_slot, slots_per_day = _infer_slot_spec(df)
    else:
        slots_per_day = 1440 // minutes_per_slot
    col = slot_col or f"slot_{slots_per_day}"
    if col in df.columns:
        return df[col].to_numpy(dtype=int)
    local_ts = pd.DatetimeIndex(df.index + pd.to_timedelta(df["is_summer_time"].astype(int), unit="h")
                                if "is_summer_time" in df.columns else df.index)
    return ((local_ts.hour * 60 + local_ts.minute) // minutes_per_slot).to_numpy(dtype=int)


def _residual_kpss(resid: np.ndarray) -> tuple[float, float, float]:
    """Compute level-stationarity KPSS statistic, 5% critical value, and p-value."""
    clean = resid[np.isfinite(resid)]
    if len(clean) < 4 or np.allclose(clean, clean[0]):
        return float("nan"), float("nan"), float("nan")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        stat, pval, _, crit = kpss(clean, regression="c", nlags="auto")
    return float(stat), float(crit["5%"]), float(pval)


@dataclass
class BaseDecomposer:
    """Shared schema, rolling-baseline detrending, and ``fit``/``decompose`` workflow."""

    val_col: str = "value"
    detrended_col: str | None = None
    baseline_col: str = "baseline"
    slot_col: str | None = None
    regime_cols: list[str] | None = None
    ###### Decomposition components #####
    trend_col: str = "trend"            #
    annual_col: str = "seasonal_annual" #
    daily_col: str = "seasonal_daily"   #
    fitted_col: str = "y_fitted"        #
    resid_col: str = "resid"            #
    #####################################
    daily_dof: int = 28
    rolling_window_days: int = 21
    baseline_agg: str = "mean"
    use_rolling_baseline: bool = True

    def __post_init__(self) -> None:
        if self.baseline_agg not in ("mean", "median"):
            raise ValueError(f"Unsupported baseline_agg {self.baseline_agg!r}; expected 'mean' or 'median'.")
        self.roles_: list[str] | None = None
        self.result_ = None
        self.params_: np.ndarray | None = None
        self.diurnal_profiles_: pd.DataFrame | None = None
        self._daily_spline: sb.UnivariateCubicCyclicSplines | None = None
        self._minutes_per_slot: int = MINUTES_PER_SLOT
        self._slots_per_day: int = SLOTS_PER_DAY
        self._t_start: pd.Timestamp | None = None
        self._t_span: float = 1.0

    @property
    def _rolling_mode(self) -> bool:
        return self.use_rolling_baseline or (self.detrended_col is not None)

    def _time_features(self, df: pd.DataFrame, record_bounds: bool = False) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        if record_bounds or self._t_start is None:
            self._t_start = df.index[0]
            self._t_span = max(float((df.index[-1] - df.index[0]).total_seconds()), 1.0)
            self._minutes_per_slot, self._slots_per_day = _infer_slot_spec(df)
            self._daily_spline = None
        t_norm = np.clip((df.index - self._t_start).total_seconds().to_numpy() / self._t_span, 0.0, 1.0)
        slot = _local_slot(df, self.slot_col, self._minutes_per_slot)
        year_days = np.where(df.index.is_leap_year, 366.0, 365.0)
        return t_norm, (df.index.dayofyear.to_numpy() - 1 + slot / self._slots_per_day) / year_days, slot

    def _daily_role_bases(self, df: pd.DataFrame, roles: list[str], slot: np.ndarray) -> tuple[np.ndarray, list[np.ndarray], np.ndarray]:
        """Build centered cyclic daily spline bases masked by regime indicators.

        Lazily initializes a periodic cubic spline over intraday slot knots ``0..slots_per_day``
        (wrapping midnight ``slots_per_day == 0``) and returns ``(grid, masked_bases, cov_der2)``:
        - ``grid``: ``(slots_per_day, k)`` basis matrix evaluated at each intraday slot.
        - ``masked_bases``: list of ``(N, k)`` arrays ``grid[slot] * I_{role, t}``,
          giving each day-type role its own diurnal curve.
        - ``cov_der2``: ``(k, k)`` integrated squared 2nd-derivative penalty matrix.
        """
        n_slots = self._slots_per_day
        if self._daily_spline is None:
            self._daily_spline = sb.UnivariateCubicCyclicSplines(
                np.arange(n_slots + 1, dtype=float), df=min(self.daily_dof, n_slots),
                constraints="center", variable_name="daily",
            )
        grid = self._daily_spline.basis[:n_slots]
        basis = grid[slot]
        return grid, [basis * regime_mask(df, r).astype(float)[:, None] for r in roles], self._daily_spline.cov_der2

    @staticmethod
    def _safe_log_ratio(y: np.ndarray, baseline: np.ndarray, eps:float=1e-6) -> np.ndarray:
        if (y <= 0).any() or (baseline <= 0).any():
            pos = y[y > 0]
            eps = max(float(np.percentile(pos, 0.5)) * 1e-2, eps) if len(pos) else eps
            return np.log(np.maximum(y, eps) / np.maximum(baseline, eps))
        return np.log(y / baseline)

    def detrend(self, df: pd.DataFrame) -> pd.DataFrame:
        """Compute centered rolling baseline (``baseline_agg`` over ``rolling_window_days``) and detrended column."""
        _, slots_per_day = _infer_slot_spec(df)
        rolling = df[self.val_col].rolling(window=self.rolling_window_days * slots_per_day, center=True, min_periods=1)
        baseline = getattr(rolling, self.baseline_agg)().bfill().ffill().to_numpy(dtype=float)
        out = df.copy()
        out[self.baseline_col] = baseline
        out[self.detrended_col or f"detrended_{self.baseline_agg}"] = df[self.val_col].to_numpy(dtype=float) - baseline
        return out

    def _resolve_baseline(self, df: pd.DataFrame) -> np.ndarray:
        """Return the slow-varying macro baseline (trend + seasonal level envelope).

        Used in multiplicative rolling-baseline mode to factor out low-frequency
        drift before modeling intraday shape on ``log(value / baseline)``.
        If ``self.detrended_col`` (e.g. clustering's ``detrended_mm``) is present,
        recovers ``baseline = value - detrended_col``; otherwise computes a
        centered ``rolling_window_days`` rolling mean/median via ``detrend(df)``.
        """
        if self.detrended_col and self.detrended_col in df.columns:
            return df[self.val_col].to_numpy(dtype=float) - df[self.detrended_col].to_numpy(dtype=float)
        return self.detrend(df)[self.baseline_col].to_numpy(dtype=float)

    def _set_profiles(self, roles: list[str], grid: np.ndarray, offsets: np.ndarray, coefs: list[np.ndarray], exp: bool) -> None:
        fn = np.exp if exp else (lambda x: x)
        self.diurnal_profiles_ = pd.DataFrame(
            {r: fn(offsets[i] + grid @ coefs[i]) for i, r in enumerate(roles)},
            index=pd.Index(range(self._slots_per_day), name=self.slot_col or f"slot_{self._slots_per_day}"),
        )

    def _finalize(self, out: pd.DataFrame, y: np.ndarray, y_fitted: np.ndarray, model_name: str) -> pd.DataFrame:
        """Wrapper around additive and multiplicative finalizers."""
        resid = y - y_fitted
        out[self.fitted_col] = y_fitted
        out[self.resid_col] = resid
        r2 = round(float(1.0 - resid.var() / max(y.var(), 1e-12)), 4)
        k_stat, k_crit, k_p = _residual_kpss(resid)
        out.attrs.update(
            model_name=model_name, model_r2=r2, val_col=self.val_col, resid_col=self.resid_col,
            resid_std=float(resid.std()), kpss_stat=k_stat, kpss_crit_5pct=k_crit, kpss_p=k_p,
            regime_cols=(list(self.roles_) if self.regime_cols is not None and self.roles_ is not None else None),
        )
        return out

    def _finalize_additive(self, df: pd.DataFrame, y: np.ndarray, trend: np.ndarray, annual: np.ndarray, daily: np.ndarray, name: str) -> pd.DataFrame:
        out = df.copy()
        out[self.trend_col], out[self.annual_col], out[self.daily_col] = trend, annual, daily
        out.attrs.update(trend_col=self.trend_col, annual_col=self.annual_col, daily_col=self.daily_col)
        return self._finalize(out, y, trend + annual + daily, name)

    def _finalize_multiplicative(self, df: pd.DataFrame, y: np.ndarray, base: np.ndarray, det_log: np.ndarray, log_d: np.ndarray, est: str) -> pd.DataFrame:
        mult = np.exp(log_d)
        out = df.copy()
        out[self.baseline_col], out["detrended_log"], out["log_diurnal"] = base, det_log, log_d
        out["diurnal_multiplier"], out["errors_log"] = mult, det_log - log_d
        agg = "Mean" if self.baseline_agg == "mean" else "Median"
        win = f"{self.rolling_window_days // 7}wk " if self.rolling_window_days % 7 == 0 else ""
        out.attrs.update(baseline_col=self.baseline_col, baseline_agg=self.baseline_agg)
        return self._finalize(out, y, base * mult, f"{est} + {win}{agg}")

    def fit(self, df: pd.DataFrame) -> "BaseDecomposer":
        raise NotImplementedError

    def _decompose_fitted(self, df: pd.DataFrame) -> pd.DataFrame:
        raise NotImplementedError

    def decompose(self, df: pd.DataFrame) -> pd.DataFrame:
        """Apply fitted components (auto-fitting first if needed) and return decomposed DataFrame."""
        return self.fit(df)._decompose_fitted(df) if self.params_ is None else self._decompose_fitted(df)

    def fit_decompose(self, df: pd.DataFrame) -> pd.DataFrame:
        """Fit on ``df`` and return the decomposed DataFrame."""
        return self.fit(df)._decompose_fitted(df)


@dataclass
class GAMDecomposer(BaseDecomposer):
    """Penalized ``GLMGam`` decomposer (additive splines by default, or rolling-baseline diurnal multipliers)."""

    _model_label = "GLMGam"
    daily_dof: int = 32
    use_rolling_baseline: bool = False
    trend_dof: int = 24
    annual_dof: int = 20
    alpha: tuple[float, float, float] = (0.05, 0.05, 0.5)

    def _solve(self, target: np.ndarray, exog: pd.DataFrame, gs: sb.GenericSmoothers, alphas: list[float]) -> tuple[np.ndarray, object]:
        fit = GLMGam(target, exog=exog, smoother=gs, alpha=alphas).fit()
        return fit.params.to_numpy(), fit

    def fit(self, df: pd.DataFrame) -> "GAMDecomposer":
        roles = resolve_regime_cols(df, self.regime_cols)
        y = df[self.val_col].to_numpy(dtype=float)
        t_norm, year_phase, slot = self._time_features(df, record_bounds=True)
        grid, masked_daily, cov = self._daily_role_bases(df, roles, slot)
        daily_sm = [sb.UnivariateGenericSmoother(slot.astype(float), b, None, None, cov, variable_name=r) for r, b in zip(roles, masked_daily)]

        # Uses either MA/MM as baseline (trend+annual seasonality) ...
        if self._rolling_mode:
            target = self._safe_log_ratio(y, self._resolve_baseline(df))
            exog = pd.DataFrame({r: regime_mask(df, r).astype(float) for r in roles}, index=df.index)
            smoothers, x_cols, alphas = daily_sm, [slot] * len(roles), [self.alpha[2]] * len(roles)
        # ... OR UnivariateBSplines + UnivariateCubicCyclicSplines
        else:
            target = y
            self._s_trend = sb.UnivariateBSplines(t_norm, df=self.trend_dof, degree=3, constraints="center", variable_name="trend")
            self._s_annual = sb.UnivariateCubicCyclicSplines(np.linspace(0.0, 1.0, 367), df=self.annual_dof, constraints="center", variable_name="annual")
            s_ann = sb.UnivariateGenericSmoother(year_phase, self._s_annual.transform(year_phase), None, None, self._s_annual.cov_der2, variable_name="annual")
            exog = pd.DataFrame({"const": 1.0, **{r: regime_mask(df, r).astype(float) for r in roles[1:]}}, index=df.index)
            smoothers, x_cols, alphas = [self._s_trend, s_ann, *daily_sm], [t_norm, year_phase] + [slot] * len(roles), [self.alpha[0], self.alpha[1]] + [self.alpha[2]] * len(roles)

        # Model sits here:
        gs = sb.GenericSmoothers(np.column_stack(x_cols), smoothers)
        params, self.result_ = self._solve(target, exog, gs, alphas)
        k_exog = exog.shape[1]
        p_exog, p_sm = params[:k_exog], params[k_exog:]
        self._p_exog = p_exog
        start = 0 if self._rolling_mode else 2
        self._daily_coefs = [p_sm[gs.mask[i]] for i in range(start, len(smoothers))]
        if not self._rolling_mode:
            self._trend_coef, self._annual_coef = p_sm[gs.mask[0]], p_sm[gs.mask[1]]
            self._set_profiles(roles, grid, np.array([0.0, *p_exog[1:]]), self._daily_coefs, exp=False)
        else:
            self._set_profiles(roles, grid, p_exog, self._daily_coefs, exp=True)
        self.params_, self.roles_ = params, roles
        return self

    def _decompose_fitted(self, df: pd.DataFrame) -> pd.DataFrame:
        roles = self.roles_ or resolve_regime_cols(df, self.regime_cols)
        y = df[self.val_col].to_numpy(dtype=float)
        t_norm, year_phase, slot = self._time_features(df)
        _, masked_daily, _ = self._daily_role_bases(df, roles, slot)

        if self._rolling_mode:
            base = self._resolve_baseline(df)
            det_log = self._safe_log_ratio(y, base)
            log_d = sum(regime_mask(df, r) * self._p_exog[i] + masked_daily[i] @ self._daily_coefs[i] for i, r in enumerate(roles))
            return self._finalize_multiplicative(df, y, base, det_log, log_d, self._model_label)

        trend = self._p_exog[0] + self._s_trend.transform(t_norm) @ self._trend_coef
        annual = self._s_annual.transform(year_phase) @ self._annual_coef
        daily = sum((regime_mask(df, r) * self._p_exog[i] if i else 0.0) + masked_daily[i] @ self._daily_coefs[i] for i, r in enumerate(roles))
        return self._finalize_additive(df, y, trend, annual, daily, self._model_label)


@dataclass
class RobustGAMDecomposer(GAMDecomposer):
    """Huber-robust penalized GAM sharing :class:`GAMDecomposer` spline bases and penalties."""

    _model_label = "Robust GAM"
    huber_c: float = 1.345
    maxiter: int = 50
    tol: float = 1e-7

    def _solve(self, target: np.ndarray, exog: pd.DataFrame, gs: sb.GenericSmoothers, alphas: list[float]) -> tuple[np.ndarray, object]:
        """Solve penalized Huber M-estimation via IRLS using ``GLMGam`` design and penalty matrices.

        Minimizes ``sum_t rho_Huber((y_t - X_t beta) / s) + 0.5 * beta^T P beta``,
        where ``X`` and block-diagonal ``P = diag(0, alpha_i Omega_i)`` come from ``GLMGam``.
        Initializes at the L2 ridge GAM solution ``(X^T X + P)^{-1} X^T y``, then iterates
        weighted ridge solves ``beta_new = (X^T W X + P)^{-1} X^T W y`` with MAD scale
        ``s = MAD(r)`` and Huber weights ``w_t = min(1, c / |r_t / s|)`` until convergence.
        """
        gm = GLMGam(target, exog=exog, smoother=gs, alpha=alphas)
        X, P = gm.exog, gm.penal.penalty_matrix(alpha=alphas)
        huber = sm.robust.norms.HuberT(t=self.huber_c)
        beta = np.linalg.solve(X.T @ X + P, X.T @ target)
        for _ in range(self.maxiter):
            resid = target - X @ beta
            scale = max(float(sm.robust.scale.mad(resid)), 1e-8)
            Xw = X * huber.weights(resid / scale)[:, None]
            beta_new = np.linalg.solve(Xw.T @ X + P, Xw.T @ target)
            if np.max(np.abs(beta_new - beta)) / max(float(np.max(np.abs(beta))), 1.0) < self.tol:
                return beta_new, None
            beta = beta_new
        return beta, None


@dataclass
class RLMDecomposer(BaseDecomposer):
    """Pure ``statsmodels.api.RLM`` decomposer (rolling-baseline multipliers by default, or unpenalized additive)."""

    trend_dof: int = 4
    annual_harmonics: int = 2

    def _build_design(self, df: pd.DataFrame, roles: list[str], t_norm: np.ndarray, year_phase: np.ndarray, slot: np.ndarray) -> tuple[np.ndarray, int, int, np.ndarray]:
        """Assemble the unpenalized design matrix ``X`` and return ``(X, k_tr, k_an, grid)``.

        - Rolling-baseline mode (``_rolling_mode=True``): trend and annual drift live in
          ``baseline``, so ``X = [role_indicators | masked_daily_splines]`` (``k_tr=0, k_an=0``)
          models a per-role log-offset plus cyclic daily spline.
        - Additive mode (``_rolling_mode=False``): stacks five blocks left-to-right:
          ``[1 (const) | trend B-splines (k_tr) | annual Fourier sin/cos pairs (k_an) |
          non-reference role offsets (len(roles)-1) | masked_daily_splines]``.
        ``grid`` is the ``(SLOTS_PER_DAY, k_sp)`` slot evaluation matrix for reconstructing profiles.
        """
        grid, masked_daily, _ = self._daily_role_bases(df, roles, slot)
        if self._rolling_mode:
            b_off = np.column_stack([regime_mask(df, r).astype(float) for r in roles])
            return np.hstack([b_off, *masked_daily]), 0, 0, grid
        b_trend = self._s_trend.transform(t_norm)
        angles = 2.0 * np.pi * year_phase
        harmonics = [fn(h * angles) for h in range(1, self.annual_harmonics + 1) for fn in (np.sin, np.cos)]
        b_ann = np.column_stack(harmonics) if harmonics else np.empty((len(df), 0))
        b_off = np.column_stack([regime_mask(df, r).astype(float) for r in roles[1:]]) if len(roles) > 1 else np.empty((len(df), 0))
        return np.hstack([np.ones((len(df), 1)), b_trend, b_ann, b_off, *masked_daily]), b_trend.shape[1], b_ann.shape[1], grid

    def fit(self, df: pd.DataFrame) -> "RLMDecomposer":
        roles = resolve_regime_cols(df, self.regime_cols)
        y = df[self.val_col].to_numpy(dtype=float)
        t_norm, year_phase, slot = self._time_features(df, record_bounds=True)
        if not self._rolling_mode:
            self._s_trend = sb.UnivariateBSplines(t_norm, df=self.trend_dof, degree=3, constraints="center", variable_name="trend")
        target = self._safe_log_ratio(y, self._resolve_baseline(df)) if self._rolling_mode else y

        X, k_tr, k_an, grid = self._build_design(df, roles, t_norm, year_phase, slot)
        self.result_ = sm.RLM(target, X, M=sm.robust.norms.HuberT()).fit()
        self.params_, self.roles_ = self.result_.params, roles
        k_sp = grid.shape[1]
        # Slice fitted params back into blocks; in additive mode center annual/daily components onto trend so residuals stay exact
        if self._rolling_mode:
            n = len(roles)
            coefs = [self.params_[n + i * k_sp : n + (i + 1) * k_sp] for i in range(n)]
            self._set_profiles(roles, grid, self.params_[:n], coefs, exp=True)
        else:
            i_t, i_a, n_off = 1 + k_tr, 1 + k_tr + k_an, len(roles) - 1
            self._ann_shift = float((X[:, i_t:i_a] @ self.params_[i_t:i_a]).mean()) if k_an else 0.0
            self._day_shift = float((X[:, i_a:] @ self.params_[i_a:]).mean())
            coefs = [self.params_[i_a + n_off + i * k_sp : i_a + n_off + (i + 1) * k_sp] for i in range(len(roles))]
            self._set_profiles(roles, grid, np.array([0.0, *self.params_[i_a : i_a + n_off]]) - self._day_shift, coefs, exp=False)
        return self

    def _decompose_fitted(self, df: pd.DataFrame) -> pd.DataFrame:
        roles = self.roles_ or resolve_regime_cols(df, self.regime_cols)
        y = df[self.val_col].to_numpy(dtype=float)
        t_norm, year_phase, slot = self._time_features(df)
        X, k_tr, k_an, _ = self._build_design(df, roles, t_norm, year_phase, slot)
    
        if self._rolling_mode:
            base = self._resolve_baseline(df)
            return self._finalize_multiplicative(df, y, base, self._safe_log_ratio(y, base), X @ self.params_, "RLM")

        i_t, i_a = 1 + k_tr, 1 + k_tr + k_an
        trend = self.params_[0] + X[:, 1:i_t] @ self.params_[1:i_t] + self._ann_shift + self._day_shift
        annual = (X[:, i_t:i_a] @ self.params_[i_t:i_a] if k_an else np.zeros_like(y)) - self._ann_shift
        daily = X[:, i_a:] @ self.params_[i_a:] - self._day_shift
        return self._finalize_additive(df, y, trend, annual, daily, "RLM (Huber)")


# Usage examples:
# GAMDecomposer().fit_decompose(df)
# RobustGAMDecomposer().fit_decompose(df)
# RLMDecomposer().fit_decompose(df)  # 3wk moving-average baseline (auto-detrends if detrended_col is None)
# RLMDecomposer(use_rolling_baseline=False, daily_dof=24).fit_decompose(df)  # unpenalized additive RLM
# RLMDecomposer(detrended_col="detrended_mm", baseline_col="baseline_mm", baseline_agg="median", rolling_window_days=14).fit_decompose(df)
