"""python -m evals.build_fixture: rebuild evals/fixture/tomorrow_hours.csv with the pipeline's
own transforms over real Energy-Charts responses of 2026-12-14 (tests/fixtures). Two `today`s:
2026-12-14 (tomorrow has prices; DE has no forecast) and 2026-12-15 (the day after has a
forecast but no prices yet, as before the auction)."""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))

import transforms  # noqa: E402

from evals.fixture import FIXTURE  # noqa: E402

EC = ROOT / "tests" / "fixtures" / "energy_charts"
FORECASTS = [EC / "forecast/at/2026-12-14T1534Z.json", EC / "forecast/de/2026-12-14T1534Z.json"]
PRICES = [EC / "price_AT_2026-12-14_2026-12-15.json", EC / "price_DE-LU_2026-12-14_2026-12-15.json"]
TODAYS = (date(2026, 12, 14), date(2026, 12, 15))


def _bronze(spark, paths):
    files = spark.read.option("wholetext", "true").text([str(p) for p in paths])
    return transforms.bronze_columns(files)


def build(spark) -> pd.DataFrame:
    from pyspark.sql import functions as F

    forecast = transforms.silver_forecast(_bronze(spark, FORECASTS))
    price = transforms.silver_price(_bronze(spark, PRICES))
    # collect, not toPandas: PySpark 4.2 warns about pandas 3 and falls back from Arrow there
    frames = [
        pd.DataFrame(
            [r.asDict() for r in transforms.tomorrow_hours(forecast, price, F.lit(t)).collect()]
        )
        for t in TODAYS
    ]
    df = pd.concat(frames).drop_duplicates(subset=["country", "hour_utc"])
    return df.sort_values(["country", "hour_utc"]).reset_index(drop=True)


def main() -> None:
    import os
    import time

    os.environ["TZ"] = "UTC"  # as in the tests: collected timestamps mean UTC
    time.tzset()
    from pyspark.sql import SparkSession

    spark = (
        SparkSession.builder.master("local[1]")
        .config("spark.sql.session.timeZone", "UTC")
        .config("spark.ui.enabled", "false")
        .getOrCreate()
    )
    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE.write_text(build(spark).to_csv(index=False))
    spark.stop()
    print(f"wrote {FIXTURE}")


if __name__ == "__main__":
    main()
