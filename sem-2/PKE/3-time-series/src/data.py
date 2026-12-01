from pathlib import Path
import numpy as np
import pandas as pd


def _adjust_dst_offset(df: pd.DataFrame) -> pd.DataFrame:
    """Adjust for DST offset by removing one hour for summer time. Adds `is_summer_time` column."""
    diffs = df.index.to_series().diff()
    is_dst_change = (diffs == pd.Timedelta(minutes=75)).to_numpy()
    is_dst_reset = (diffs == pd.Timedelta(minutes=-45)).to_numpy()

    # Running sum turns +1/-1 transition rows into a per-row 0/1 summer-time state (disambiguates repeated fall-back hours by row order)
    summer_state = np.cumsum(is_dst_change.astype(int) - is_dst_reset.astype(int))
    if summer_state.min() < 0:
        summer_state -= summer_state.min()
    if summer_state.max() > 1:
        raise ValueError("Mismatch in DST transitions: consecutive shifts without reset")

    df["is_summer_time"] = summer_state.astype(bool)
    df.index = df.index - pd.to_timedelta(df["is_summer_time"].astype(int), unit="h")

    if df.index.has_duplicates:
        dups = df.index[df.index.duplicated()].to_numpy()
        raise ValueError(f"Duplicates in timestamp after DST adjustment: {dups}")
    return df

def preprocess_dataset(df: pd.DataFrame):
    df = _adjust_dst_offset(df)
    return df

def read_datasets(dir: str = "./data/", ext: str = ".csv.gz", preprocess: bool = True) -> list[pd.DataFrame]:
    """Read all time series files with the given extension from ``dir``."""
    if ext not in (".csv", ".csv.gz"):
        raise ValueError(f"Extension not supported: {ext}")

    data_dir = Path(dir)
    files = sorted(data_dir.glob(f"*{ext}"))
    if not files:
        raise FileNotFoundError(f"No '{ext}' files found in {data_dir.resolve()}")

    datasets: list[pd.DataFrame] = []
    for file in files:
        df = pd.read_csv(file, header=None, names=["timestamp", "value"])
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        df = df.set_index("timestamp")
        if preprocess:
            df = preprocess_dataset(df)
        df.attrs["name"] = file.name.removesuffix(ext)
        datasets.append(df)
    return datasets
