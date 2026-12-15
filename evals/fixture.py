"""The frozen gold.tomorrow_hours the evaluations run on: same answers as Queries.hours, from a
CSV in the repo, so a score changes only when the agent changes."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd

FIXTURE = Path(__file__).parent / "fixture" / "tomorrow_hours.csv"
COLUMNS = [
    "local_date",
    "local_hour",
    "renewable_share",
    "eur_mwh",
    "ct_kwh",
    "rank_green",
    "rank_cheap",
    "prices_published",
    "forecast_available",
    "forecast_hours",
]


class FixtureQueries:
    def __init__(self, path: Path = FIXTURE) -> None:
        df = pd.read_csv(path, dtype={"rank_green": "Int64", "rank_cheap": "Int64"})
        df["local_date"] = pd.to_datetime(df["local_date"]).dt.date
        self._df = df

    def hours(self, country: str, day: date) -> pd.DataFrame:
        if not isinstance(day, date):  # Queries fails on a string too: same bug, same signal
            raise TypeError(f"day must be a datetime.date, not {day!r}")
        df = self._df
        rows = df[(df["country"] == country) & (df["local_date"] == day)]
        return rows.sort_values("hour_utc")[COLUMNS].reset_index(drop=True)
