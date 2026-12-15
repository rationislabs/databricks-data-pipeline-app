from datetime import date

from queries import HOURS

from evals import build_fixture
from evals.fixture import FIXTURE, FixtureQueries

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


def test_the_eval_fixture_matches_the_pipeline(spark):
    assert build_fixture.build(spark).to_csv(index=False) == FIXTURE.read_text()


def test_fixture_queries_answer_like_queries():
    q = FixtureQueries()
    df = q.hours("at", date(2026, 12, 15))
    assert list(df.columns) == COLUMNS
    assert all(f" {c}," in HOURS or f" {c}\n" in HOURS for c in COLUMNS)
    assert len(df) == 24 and df["local_date"].iloc[0] == date(2026, 12, 15)
    assert int(df.loc[df["rank_cheap"] == 1, "local_hour"].iloc[0]) == 23
    assert q.hours("si", date(2026, 12, 15)).empty


def test_the_fixture_covers_the_cases_the_evals_need():
    q = FixtureQueries()
    de = q.hours("de", date(2026, 12, 15))
    assert de["prices_published"].all() and not de["forecast_available"].any()
    at = q.hours("at", date(2026, 12, 16))
    assert at["forecast_available"].all() and not at["prices_published"].any()


def test_fixture_queries_want_a_date_like_queries():
    import pytest

    with pytest.raises(TypeError):
        FixtureQueries().hours("at", "2026-12-15")
