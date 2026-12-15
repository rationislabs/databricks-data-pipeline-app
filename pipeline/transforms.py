"""Everything the pipeline computes, as plain PySpark functions over DataFrames, so it runs
on a local Spark session in the tests. pipeline.py only wires these to Databricks."""

from __future__ import annotations

from model import KIND, LOCAL_TZ, PRICE_SERIES, RENEWABLE_SHARE, ZONE_OF
from pyspark.sql import Column, DataFrame, Window
from pyspark.sql import functions as F

_DATA = "data array<struct<timestamp: string, values: map<string, double>>>"
POWER_SCHEMA = f"country string, timezone string, interval_minutes int, {_DATA}"
PRICE_SCHEMA = f"bidding_zone string, timezone string, interval_minutes int, {_DATA}"
FORECAST_SCHEMA = "unix_seconds array<bigint>, ren_share array<double>"
# forecast/<country>/<fetched at, UTC>.json: ingest names the snapshot files this way
_FORECAST_PATH = r"/forecast/([a-z]+)/(\d{4}-\d{2}-\d{2}T\d{4}Z)\.json$"


def _lookup(mapping: dict[str, str], col: str) -> Column:
    return F.create_map(*[F.lit(x) for kv in mapping.items() for x in kv])[F.col(col)]


def bronze_columns(files: DataFrame) -> DataFrame:
    """One row per file version: the raw JSON text, its path and modification time.
    `files` is a whole-text read (Auto Loader `text` + `wholetext`, or spark.read.text)."""
    return files.select(
        F.col("value").alias("payload"),
        F.col("_metadata.file_path").alias("file_path"),
        F.col("_metadata.file_modification_time").alias("file_mtime"),
    )


def _values(bronze: DataFrame, schema: str, area: str) -> DataFrame:
    """(area, timezone, minutes, ts_local, series, value, file_mtime), one row per value."""
    j = bronze.select(F.from_json("payload", schema).alias("j"), "file_mtime")
    points = j.select(
        F.col(f"j.{area}").alias("area"),
        F.col("j.timezone").alias("timezone"),
        F.col("j.interval_minutes").alias("minutes"),
        F.explode("j.data").alias("d"),
        "file_mtime",
    )
    return points.select(
        "area",
        "timezone",
        "minutes",
        F.col("d.timestamp").alias("ts_local"),
        F.explode("d.values").alias("series", "value"),
        "file_mtime",
    )


def _times(df: DataFrame) -> DataFrame:
    """ts_utc from the offset in each timestamp; local_date in the area's own time zone."""
    ts = F.try_to_timestamp(F.col("ts_local"))  # null, not an error, under ANSI (Spark 4)
    return df.withColumn("ts_utc", ts).withColumn(
        "local_date", F.to_date(F.from_utc_timestamp(ts, F.col("timezone")))
    )


def latest(df: DataFrame, keys: list[str], order: str = "file_mtime") -> DataFrame:
    """One row per key: the one from the most recently written file wins (or the newest `order`)."""
    w = Window.partitionBy(*keys).orderBy(F.col(order).desc())
    return df.withColumn("_n", F.row_number().over(w)).filter("_n = 1").drop("_n", "file_mtime")


def silver_power(bronze: DataFrame) -> DataFrame:
    rows = _times(_values(bronze, POWER_SCHEMA, "country")).withColumnRenamed("area", "country")
    rows = rows.withColumn("kind", _lookup(KIND, "series"))  # null for an unknown series
    return latest(rows, ["country", "series", "ts_utc"]).select(
        "country", "timezone", "minutes", "ts_utc", "local_date", "series", "kind", "value"
    )


def silver_price(bronze: DataFrame) -> DataFrame:
    rows = _times(_values(bronze, PRICE_SCHEMA, "bidding_zone")).withColumnRenamed("area", "zone")
    rows = rows.filter(F.col("series") == PRICE_SERIES).withColumnRenamed("value", "eur_mwh")
    return latest(rows, ["zone", "ts_utc"]).select(
        "zone", "timezone", "minutes", "ts_utc", "local_date", "eur_mwh"
    )


def silver_forecast(bronze: DataFrame) -> DataFrame:
    """One row per country and quarter-hour of the renewable-share forecast (share of load);
    the newest snapshot wins. Country and fetch time come from the file name."""
    j = bronze.select(
        F.from_json("payload", FORECAST_SCHEMA).alias("j"),
        F.regexp_extract("file_path", _FORECAST_PATH, 1).alias("country"),
        F.to_timestamp(
            F.regexp_extract("file_path", _FORECAST_PATH, 2), "yyyy-MM-dd'T'HHmm'Z'"
        ).alias("fetched_at"),
        "file_mtime",
    )
    rows = j.select(
        "country",
        "fetched_at",
        "file_mtime",
        F.explode(F.arrays_zip("j.unix_seconds", "j.ren_share")).alias("p"),
    ).select(
        "country",
        F.lit(LOCAL_TZ).alias("timezone"),
        "fetched_at",
        F.timestamp_seconds("p.unix_seconds").alias("ts_utc"),
        F.col("p.ren_share").alias("ren_share"),
        "file_mtime",
    )
    rows = rows.withColumn("local_date", F.to_date(F.from_utc_timestamp("ts_utc", F.lit(LOCAL_TZ))))
    return latest(rows, ["country", "ts_utc"], order="fetched_at").select(
        "country", "timezone", "fetched_at", "ts_utc", "local_date", "ren_share"
    )


def _local(df: DataFrame, ts: str = "hour_utc") -> DataFrame:
    local = F.from_utc_timestamp(F.col(ts), F.col("timezone"))
    return df.withColumn("local_date", F.to_date(local)).withColumn("local_hour", F.hour(local))


def mix_hourly(power: DataFrame) -> DataFrame:
    gen = power.filter(F.col("kind") == "generation")
    hourly = gen.groupBy(
        "country", "timezone", F.date_trunc("hour", "ts_utc").alias("hour_utc"), "series"
    ).agg(F.avg("value").alias("mw"))
    return _local(hourly)


def mix_daily(power: DataFrame) -> DataFrame:
    """Energy per source and local day: MWh = Σ MW × interval hours."""
    gen = power.filter(F.col("kind") == "generation")
    return gen.groupBy("country", "local_date", "series").agg(
        F.sum(F.col("value") * F.col("minutes") / 60).alias("mwh")
    )


def price_vs_renewables(power: DataFrame, price: DataFrame) -> DataFrame:
    """Hourly renewable share per country with its zone's hourly price (null if missing)."""
    share = (
        power.filter(F.col("series") == RENEWABLE_SHARE)
        .groupBy("country", "timezone", F.date_trunc("hour", "ts_utc").alias("hour_utc"))
        .agg(F.avg("value").alias("renewable_share"))
        .withColumn("zone", _lookup(ZONE_OF, "country"))
    )
    hourly_price = price.groupBy("zone", F.date_trunc("hour", "ts_utc").alias("hour_utc")).agg(
        F.avg("eur_mwh").alias("eur_mwh")
    )
    return _local(share.join(hourly_price, ["zone", "hour_utc"], "left")).select(
        "country", "zone", "hour_utc", "local_date", "local_hour", "renewable_share", "eur_mwh"
    )


def green_hours(pvr: DataFrame) -> DataFrame:
    """Each hour of a local day ranked by renewable share (1 = greenest) and price (1 = cheapest)."""
    day = Window.partitionBy("country", "local_date")
    return pvr.withColumn(
        "rank_green", F.rank().over(day.orderBy(F.col("renewable_share").desc_nulls_last()))
    ).withColumn("rank_cheap", F.rank().over(day.orderBy(F.col("eur_mwh").asc_nulls_last())))


def tomorrow_hours(forecast: DataFrame, price: DataFrame, today: Column) -> DataFrame:
    """Yesterday through the day after tomorrow per country and hour (so "tomorrow" still
    answers after midnight, before the next refresh): forecast renewable share and wholesale price
    (€/MWh and ct/kWh), either side null when missing, ranked per day (1 = greenest, 1 =
    cheapest; null where the value is null), per-day flags for what exists, and how many hours of
    the day have a forecast (a forecast fetched mid-day can cover only part of a day)."""
    share = forecast.groupBy("country", F.date_trunc("hour", "ts_utc").alias("hour_utc")).agg(
        F.avg("ren_share").alias("renewable_share")
    )
    country_of = {zone: country for country, zone in ZONE_OF.items()}
    hourly_price = price.groupBy(
        _lookup(country_of, "zone").alias("country"),
        F.date_trunc("hour", "ts_utc").alias("hour_utc"),
    ).agg(F.avg("eur_mwh").alias("eur_mwh"))
    rows = (
        share.join(hourly_price, ["country", "hour_utc"], "full")
        .withColumn("zone", _lookup(ZONE_OF, "country"))
        .withColumn("timezone", F.lit(LOCAL_TZ))
    )
    window = F.col("local_date").between(F.date_sub(today, 1), F.date_add(today, 2))
    rows = _local(rows).filter(window)
    day = Window.partitionBy("country", "local_date")

    def rank(value: str, order: Column) -> Column:
        return F.when(F.col(value).isNotNull(), F.rank().over(day.orderBy(order)))

    return rows.select(
        "country",
        "zone",
        "hour_utc",
        "local_date",
        "local_hour",
        "renewable_share",
        "eur_mwh",
        (F.col("eur_mwh") / 10).alias("ct_kwh"),
        rank("renewable_share", F.col("renewable_share").desc_nulls_last()).alias("rank_green"),
        rank("eur_mwh", F.col("eur_mwh").asc_nulls_last()).alias("rank_cheap"),
        (F.count("eur_mwh").over(day) > 0).alias("prices_published"),
        (F.count("renewable_share").over(day) > 0).alias("forecast_available"),
        F.count("renewable_share").over(day).alias("forecast_hours"),  # < 23: a partial day
    )


def freshness(power: DataFrame, price: DataFrame, forecast: DataFrame) -> DataFrame:
    """The newest timestamp per (endpoint, area); for the forecast, when it was last fetched.
    Age is computed when queried."""
    p = power.groupBy(F.col("country").alias("area")).agg(F.max("ts_utc").alias("latest_ts"))
    q = price.groupBy(F.col("zone").alias("area")).agg(F.max("ts_utc").alias("latest_ts"))
    f = forecast.groupBy(F.col("country").alias("area")).agg(F.max("fetched_at").alias("latest_ts"))
    return (
        p.withColumn("endpoint", F.lit("power"))
        .unionByName(q.withColumn("endpoint", F.lit("price")))
        .unionByName(f.withColumn("endpoint", F.lit("forecast")))
        .select("endpoint", "area", "latest_ts")
    )
