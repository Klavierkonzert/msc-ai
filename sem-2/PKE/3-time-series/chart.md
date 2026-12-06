```mermaid
flowchart TD
    InitData["<a href='./data/'>Raw Series y(t)</a>"] --> Preproc["Preprocess: Adjust DST & Add <code>'is_summer_time'</code>:<br><a href='./src/data.py'><code>datasets = data.read_datasets(preprocess=True)</code></a>"]

    Preproc --> EDA["<a href='./notebooks/01_eda.ipynb'><b>EDA</b></a>: <a href='./src/visualisations.py'><code>visualisations.py</code></a><br>Visualise distributions, time-series, diurnal profiles, zoomed weekly series"]

    Preproc --> DecompositionPipeline["<b><a href='./notebooks/02_decomposition.ipynb'><code>decomposition</code></a> pipeline</b> (<a href='./src/decomposition/'><code>src/decomposition/</code></a>)"]

    DecompositionPipeline --> ClusteringPipeline["<a href='./src/decomposition/clustering.py'><code>decomposition.clustering</code></a> pipeline<br><code>cluster_day_profiles()</code>"]
    ClusteringPipeline --> Prep["Clustering Prep: Centered 14d Median MM & (q90 - q10) Scale"]
    Prep --> Slots["96-Slot Local Wall-Clock Daily Profiles (Base96)"]
    Slots --> Clustering["DOW Clustering via KMeans (Extra scalar features omitted)"]

    Clustering --> Workdays["Workday / Workday 1..k"]
    Clustering --> Saturdays["Saturday (distinct or Workday / Sunday-like)"]
    Clustering --> MixedWknd["Weekend / Weekend 1..k (>=1/3 Sat & >=1/3 Sun)"]
    Clustering --> Holidays["Sunday / Holidays"]

    Workdays --> Regime["Unified 'regime' Column (optional <a href='./src/decomposition/clustering.py'><code>unite_regimes()</code></a>)"]
    Saturdays --> Regime
    MixedWknd --> Regime
    Holidays --> Regime

    DecompositionPipeline --> Models["<a href='./src/decomposition/models.py'><code><b>models.py</b></code></a>:<br>Decomposition Models<br>(<code>BaseDecomposer</code>)"]
    Regime --> Models

    Regime --> ClusterDiag["Diagnostics:<br><a href='./src/decomposition/plots.py'><code>decomposition.plots</code></a>.<br><code>plot_datasets_clusters_pca(datasets)</code>"]

    Models --> GAM["<a href='./src/decomposition/models.py'><code>GAMDecomposer</code></a> (GLMGam L2) / <a href='./src/decomposition/models.py'><code>RobustGAMDecomposer</code></a> (Huber IRLS)<br><br>Additive model:<br>T(t) + S<sub>annual</sub>(t) + S<sub>daily</sub>(t | regime) + R(t)"]
    Models --> RLM["<a href='./src/decomposition/models.py'><code>RLMDecomposer</code></a> (sm.RLM HuberT)<br><br>Multiplicative model:<br>MA(21d) * exp(log S<sub>daily</sub> | regime)"]

    GAM --> Diag["Diagnostics<br><a href='./src/decomposition/plots.py'><code>decomposition/plots.py</code></a>"]
    RLM --> Diag

    Diag --> TrendSeasonErrorDiag["<a href='./src/decomposition/plots.py'><code>plot_datasets_decomposition()</code></a><br>KPSS, R2, Diurnal Curves, PCA & Weekly Overlays"]
    Diag --> WeeklyProfilesDiag["Fitted Weekly profiles<br><a href='./src/decomposition/plots.py'><code>plot_datasets_week_decomposition()</code></a>"]
```
