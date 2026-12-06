# Time Series Analysis

Analysis, regime clustering, and seasonal/trend decomposition of four 15-minute load series (`TS0277`, `TS3423`, `TS3449`, `TS4011`) in [`data/`](./data/). See [`notebooks/01_eda.ipynb`](./notebooks/01_eda.ipynb) and [`notebooks/02_decomposition.ipynb`](./notebooks/02_decomposition.ipynb) for the interactive notebooks, and [`chart.md`](./chart.md) for the pipeline overview.

**Quick Setup ([`pyproject.toml`](./pyproject.toml), Python >= 3.10):**
- **With `uv`:** `uv sync`
- **With `conda` / `pip`:** `conda create -n pke python=3.13 -y && conda run -n pke pip install -e .` (or `pip install -e .` inside an active env)
- Place `TS0277.csv.gz`, `TS3423.csv.gz`, `TS3449.csv.gz`, and `TS4011.csv.gz` inside [`data/`](./data/) before running the notebooks.

## 1. EDA

- **Modules:** [`src/data.py`](./src/data.py), [`src/visualisations.py`](./src/visualisations.py), [`notebooks/01_eda.ipynb`](./notebooks/01_eda.ipynb)
- **Data quality & DST alignment:** All four 15-minute series contain no missing (`NaN`) entries; irregular steps (`+1h15m`, `-45m`) occur solely at Daylight Saving Time transitions. `read_datasets(..., preprocess=True)` normalizes timestamps onto a uniform winter-time scale via `_adjust_dst_offset()` and records `is_summer_time`.
- **Distributions & patterns:** Series exhibit strong right-skewness (`mean >> median` on `TS0277`, `TS3449`, `TS4011`), distinct workday / Saturday / Sunday / holiday load profiles, and structural shifts across years (e.g., `TS3449`'s 2005 shift, `TS0277` Saturday closing-hour changes, `TS4011` early-opening workdays).

## 2. Decomposition

- **Pipeline & notebook:** [`notebooks/02_decomposition.ipynb`](./notebooks/02_decomposition.ipynb), [`src/decomposition/clustering.py`](./src/decomposition/clustering.py), [`src/decomposition/models.py`](./src/decomposition/models.py), [`src/decomposition/plots.py`](./src/decomposition/plots.py), [`src/utils.py`](./src/utils.py)
- **Day-profile clustering:** `cluster_day_profiles()` builds 96-slot local wall-clock daily profiles detrended and scaled by a centered 14-day rolling median and `(q90 - q10)` range, then fits KMeans (`k = [3, 3, 4, 5]`). `unite_regimes()` merges split workday clusters into a unified `"regime"` column while retaining informative splits (`weekend1/2` on `TS3449`, `workday3` on `TS4011`).
- **Models (`BaseDecomposer`):**
  - **`GAMDecomposer` (`GLMGam`, $L_2$):** Additive trend B-spline + cyclic annual spline + regime-conditioned cyclic diurnal splines (`R² = 0.792–0.964`, KPSS-stationary residuals across all 4 series at `p = 0.10`).
  - **`RobustGAMDecomposer`:** Shares the same spline bases and penalties, replacing $L_2$ with Huber IRLS (`huber_c = 1.345`) so outages, holidays, and abrupt surges do not distort learned curves.
  - **`RLMDecomposer` (`sm.RLM` HuberT):** Multiplicative diurnal fit over a 21-day centered moving-average baseline.
- **Diagnostics:** PCA cluster separation (`plot_datasets_clusters_pca`), trend/diurnal/residual + KPSS diagnostics (`plot_datasets_decomposition`), and weekly fitted overlays (`plot_datasets_week_decomposition`).

## 3. Analysis using RNNs (Pending)

- Sequence modeling and forecasting (e.g., on raw series vs. deseasonalized/residual components using clustered `regime` and `is_summer_time` features) — *pending implementation*.
