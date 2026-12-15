from datetime import date, datetime

import pytest
import transforms

from tests.conftest import EC, bronze


@pytest.fixture(scope="module")
def silver(spark):
    power = transforms.silver_power(
        bronze(
            spark,
            EC / "power_at_2026-10-07.json",
            EC / "power_ch_2026-10-07.json",
            EC / "power_at_2026-03.json",
        )
    ).filter("value IS NOT NULL")
    price = transforms.silver_price(
        bronze(spark, EC / "price_AT_2026-10-07.json", EC / "price_CH_2026-10-07.json")
    )
    forecast = transforms.silver_forecast(bronze(spark, EC / "forecast/at/2026-12-14T1534Z.json"))
    return power.cache(), price.cache(), forecast.cache()


def test_mix_daily_mwh(silver):
    power, _, _ = silver
    row = (
        transforms.mix_daily(power)
        .filter("country = 'at' AND local_date = '2026-10-07' AND series = 'solar'")
        .first()
    )
    assert row.mwh == pytest.approx(22119.0)
    assert transforms.mix_daily(power).filter("series = 'load'").count() == 0  # generation only


def test_mix_hourly_local_hours_on_dst_day(silver):
    power, _, _ = silver
    hours = transforms.mix_hourly(power).filter("country = 'at' AND local_date = '2026-03-29'")
    assert hours.select("local_hour").distinct().count() == 23


def test_price_vs_renewables_hourly_and_ch(silver):
    power, price, _ = silver
    pvr = transforms.price_vs_renewables(power, price).filter(
        "local_date = '2026-10-07' AND local_hour = 12"
    )
    at = pvr.filter("country = 'at'").first()
    assert at.zone == "AT" and at.hour_utc == datetime(2026, 10, 7, 10, 0)
    assert at.renewable_share == pytest.approx(97.4) and at.eur_mwh == pytest.approx(108.8725)
    ch = pvr.filter("country = 'ch'").first()
    assert ch.renewable_share == pytest.approx(49.8) and ch.eur_mwh == pytest.approx(168.21)


def test_price_missing_stays_null(silver):
    power, price, _ = silver
    march = transforms.price_vs_renewables(power, price).filter("local_date = '2026-03-10'")
    assert march.count() == 24 and march.filter("eur_mwh IS NULL").count() == 24


def test_green_hours_ranks(silver):
    power, price, _ = silver
    g = transforms.green_hours(transforms.price_vs_renewables(power, price)).filter(
        "country = 'at' AND local_date = '2026-10-07'"
    )
    assert g.count() == 24
    assert g.filter("rank_green = 1").first().local_hour == 12
    cheapest = g.orderBy("rank_cheap").first()
    assert cheapest.eur_mwh == min(r.eur_mwh for r in g.collect())


def test_freshness(silver):
    power, price, forecast = silver
    rows = {
        (r.endpoint, r.area): r.latest_ts
        for r in transforms.freshness(power, price, forecast).collect()
    }
    assert rows == {
        ("power", "at"): datetime(2026, 10, 7, 21, 45),
        ("power", "ch"): datetime(2026, 10, 7, 21, 0),
        ("price", "AT"): datetime(2026, 10, 7, 21, 45),
        ("price", "CH"): datetime(2026, 10, 7, 21, 0),
        ("forecast", "at"): datetime(2026, 12, 14, 15, 34),
    }


DEC = EC / "forecast"
PRICE_COLS = (
    "zone string, timezone string, minutes int, ts_utc timestamp, local_date date, eur_mwh double"
)


@pytest.fixture(scope="module")
def december(spark):
    from pyspark.sql import functions as F  # noqa: F401

    forecast = transforms.silver_forecast(
        bronze(spark, DEC / "at/2026-12-14T1534Z.json", DEC / "de/2026-12-14T1534Z.json")
    )
    price = transforms.silver_price(
        bronze(
            spark,
            EC / "price_AT_2026-12-14_2026-12-15.json",
            EC / "price_DE-LU_2026-12-14_2026-12-15.json",
        )
    )
    return forecast.cache(), price.cache()


def hours(december, today):
    from pyspark.sql import functions as F

    forecast, price = december
    return transforms.tomorrow_hours(forecast, price, F.lit(today))


def test_tomorrow_in_austria_has_both_and_they_disagree(december):
    t = hours(december, date(2026, 12, 14)).filter("country = 'at' AND local_date = '2026-12-15'")
    assert t.count() == 24
    assert t.filter("rank_green = 1").first().local_hour == 1  # 58.825 %
    cheap = t.filter("rank_cheap = 1").first()
    assert cheap.local_hour == 23 and cheap.eur_mwh == pytest.approx(209.2275)
    assert cheap.ct_kwh == pytest.approx(20.92275) and cheap.zone == "AT"
    assert t.filter("prices_published AND forecast_available").count() == 24


def test_germany_tomorrow_has_prices_but_no_forecast(december):
    t = hours(december, date(2026, 12, 14)).filter("country = 'de' AND local_date = '2026-12-15'")
    assert t.count() == 24
    assert t.filter("rank_green IS NULL AND renewable_share IS NULL").count() == 24
    assert t.filter("NOT forecast_available AND prices_published").count() == 24
    assert t.filter("rank_cheap = 1").first().local_hour == 0  # 129.355 €/MWh


def test_before_the_auction_the_forecast_stands_alone(december):
    t = hours(december, date(2026, 12, 15)).filter("country = 'at' AND local_date = '2026-12-16'")
    assert t.count() == 24
    assert t.filter("eur_mwh IS NULL AND rank_cheap IS NULL AND NOT prices_published").count() == 24
    ranks = [r.rank_green for r in t.collect()]
    assert None not in ranks and min(ranks) == 1  # real data: some hours tie


def test_yesterday_through_the_day_after_tomorrow(december):
    # wider than "today and tomorrow": after midnight the table still answers for the new
    # tomorrow, and the AT forecast for the day after tomorrow is there, as in the eval fixture
    days = hours(december, date(2026, 12, 15)).select("local_date").distinct().collect()
    assert {r.local_date for r in days} == {
        date(2026, 12, 14),
        date(2026, 12, 15),
        date(2026, 12, 16),
    }
    days = hours(december, date(2026, 12, 17)).select("local_date").distinct().collect()
    assert {r.local_date for r in days} == {date(2026, 12, 16)}


def test_a_23_hour_day(spark):
    from datetime import timedelta

    from pyspark.sql import functions as F

    start = datetime(2027, 3, 27, 23, 0)
    rows = [
        ("at", "Europe/Vienna", start, start + timedelta(minutes=15 * i), None, float(i))
        for i in range(92)
    ]
    fc = spark.createDataFrame(
        rows,
        "country string, timezone string, fetched_at timestamp, ts_utc timestamp, "
        "local_date date, ren_share double",
    )
    no_price = spark.createDataFrame([], PRICE_COLS)
    t = transforms.tomorrow_hours(fc, no_price, F.lit(date(2027, 3, 27))).filter(
        "local_date = '2027-03-28'"
    )
    assert t.count() == 23 and sorted(r.rank_green for r in t.collect()) == list(range(1, 24))
    assert {r.forecast_hours for r in t.collect()} == {23}


def test_a_partly_forecast_day_says_how_much(spark):
    from datetime import timedelta

    from pyspark.sql import functions as F

    start = datetime(2026, 12, 15, 5, 0)  # 06:00 local; six hours of forecast only
    rows = [
        ("cz", "Europe/Vienna", start, start + timedelta(minutes=15 * i), None, 50.0)
        for i in range(24)
    ]
    fc = spark.createDataFrame(
        rows,
        "country string, timezone string, fetched_at timestamp, ts_utc timestamp, "
        "local_date date, ren_share double",
    )
    t = transforms.tomorrow_hours(
        fc, spark.createDataFrame([], PRICE_COLS), F.lit(date(2026, 12, 14))
    )
    r = t.filter("local_date = '2026-12-15'").first()
    assert r.forecast_available and r.forecast_hours == 6
