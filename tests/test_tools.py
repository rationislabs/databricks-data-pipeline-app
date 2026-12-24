"""The agent's tools (app/tools.py) over the frozen fixture: 2026-12-14 and 12-15 complete for at,
12-15 de without a forecast, 12-16 at with a forecast but no prices yet."""

from datetime import date

import agent
import pytest
import tools

from evals.fixture import FixtureQueries
from tests.agent_fakes import FakeModel, reply

Q = FixtureQueries()
TOMORROW = "2026-12-15"


def test_every_schema_has_its_function():
    assert agent.tool_problems(tools) == []
    assert {t["function"]["name"] for t in tools.TOOLS} == {
        "day_hours",
        "best_window",
        "compare_countries",
    }


def test_best_window_cheapest_three_hours():
    w = tools.best_window(Q, "at", TOMORROW, hours=3)
    assert (w["start"], w["end"]) == ("02:00", "05:00")
    assert w["avg_ct_kwh"] == 22.1
    assert [h["hour"] for h in w["hours"]] == ["02:00", "03:00", "04:00"]
    assert [h["ct_kwh"] for h in w["hours"]] == [22.59, 21.1, 22.61]


def test_best_window_greenest_three_hours():
    w = tools.best_window(Q, "at", TOMORROW, hours=3, by="green")
    assert (w["start"], w["end"]) == ("01:00", "04:00")
    assert w["avg_renewable_share"] == 58.5


def test_country_name_and_case_are_accepted():
    assert tools.best_window(Q, "Austria", TOMORROW)["start"] == "23:00"
    assert tools.best_window(Q, "AT", TOMORROW)["start"] == "23:00"


def test_price_cap():
    assert tools.best_window(Q, "at", TOMORROW, max_ct_kwh=21)["start"] == "23:00"
    with pytest.raises(agent.ToolError, match="20.92"):  # says what the cheapest hour costs
        tools.best_window(Q, "at", TOMORROW, max_ct_kwh=20)


def test_time_bounds():
    w = tools.best_window(Q, "at", TOMORROW, start_after=6, end_by=18)
    assert (w["start"], w["end"], w["avg_ct_kwh"]) == ("13:00", "14:00", 23.33)
    with pytest.raises(agent.ToolError, match="no window"):
        tools.best_window(Q, "at", TOMORROW, hours=4, start_after=20, end_by=23)


def test_prices_not_published_yet():
    with pytest.raises(agent.ToolError, match="not published"):
        tools.best_window(Q, "at", "2026-12-16")
    assert tools.best_window(Q, "at", "2026-12-16", by="green")["avg_ct_kwh"] is None


def test_no_forecast():
    with pytest.raises(agent.ToolError, match="forecast"):
        tools.best_window(Q, "de", TOMORROW, by="green")
    w = tools.best_window(Q, "de", TOMORROW)
    assert (w["start"], w["avg_renewable_share"]) == ("00:00", None)
    assert "forecast" in w["note"]


def test_unknown_country_lists_the_covered_ones():
    with pytest.raises(agent.ToolError, match="at .Austria."):
        tools.best_window(Q, "fr", TOMORROW)


def test_known_country_without_rows():
    with pytest.raises(agent.ToolError, match="no data for Switzerland"):
        tools.best_window(Q, "ch", TOMORROW)


def test_bad_arguments():
    with pytest.raises(agent.ToolError, match="YYYY-MM-DD"):
        tools.day_hours(Q, "at", "tomorrow")
    with pytest.raises(agent.ToolError, match="hours"):
        tools.best_window(Q, "at", TOMORROW, hours=0)
    with pytest.raises(agent.ToolError, match="by"):
        tools.best_window(Q, "at", TOMORROW, by="fast")


def test_numbers_sent_as_text_or_floats():
    w = tools.best_window(Q, "at", TOMORROW, hours="3", max_ct_kwh="23", start_after=0.0)
    assert w["start"] == "02:00"


def test_day_hours():
    d = tools.day_hours(Q, "de", TOMORROW)
    assert (d["prices_published"], d["forecast_available"]) == (True, False)
    assert len(d["hours"]) == 24
    assert d["hours"][0] == {"hour": "00:00", "ct_kwh": 12.94, "renewable_share": None}


def test_compare_countries():
    c = tools.compare_countries(Q, ["at", "de", "ch"], TOMORROW)
    assert [r["country"] for r in c] == ["Germany", "Austria", "ch"]  # best first, failures last
    assert c[0]["avg_ct_kwh"] == 12.94
    assert "no data" in c[2]["error"]


def test_the_agent_runs_the_real_tools():
    model = FakeModel(
        [
            reply(calls=[("best_window", {"country": "at", "day": TOMORROW, "hours": 3})]),
            reply("02:00–05:00, 22.1 ct/kWh on average."),
        ]
    )
    a = agent.ask(
        "3 cheapest hours in Austria tomorrow?",
        client=model,
        tools=tools,
        q=Q,
        system="Today is {today}.",
        today=date(2026, 12, 14),
    )
    assert a.steps[0].result["start"] == "02:00"
    assert a.stopped is None
