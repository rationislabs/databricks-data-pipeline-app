"""The deterministic scorers in evals/scorers.py, on hand-made outputs (no model, no MLflow run)."""

from evals import scorers

Q = {"question": "3 cheapest hours in Austria tomorrow, under 23 ct?", "today": "2026-12-14"}
STEP = {
    "tool": "best_window",
    "args": {"country": "at", "day": "2026-12-15", "hours": 3},
    "result": {
        "start": "02:00",
        "end": "05:00",
        "avg_ct_kwh": 22.1,
        "avg_renewable_share": 57.4,
        "hours": [{"hour": "02:00", "ct_kwh": 22.59, "renewable_share": 58.7}],
    },
}


def out(answer, steps=(STEP,), stopped=None):
    return {"answer": answer, "steps": list(steps), "stopped": stopped}


def value(feedback):
    return getattr(feedback, "value", feedback)


def test_window_correct():
    exp = {"start": "02:00", "end": "05:00"}
    assert value(scorers.window_correct(out("Run it 02:00–05:00."), exp)) is True
    assert value(scorers.window_correct(out("Run it 2:00-5:00."), exp)) is True
    assert value(scorers.window_correct(out("Run it 23:00–02:00."), exp)) is False
    assert scorers.window_correct(out("No prices yet."), {"missing": "prices"}) is None


def test_one_hour_window_may_name_only_its_start():
    exp = {"start": "01:00", "end": "02:00"}
    assert value(scorers.window_correct(out("The greenest hour is 01:00."), exp)) is True
    three = {"start": "01:00", "end": "04:00"}
    assert value(scorers.window_correct(out("Start at 01:00."), three)) is False


def test_midnight_end():
    exp = {"start": "23:00", "end": "24:00"}
    assert value(scorers.window_correct(out("23:00–00:00"), exp)) is True
    assert value(scorers.window_correct(out("from 23:00 until midnight"), exp)) is True


def test_numbers_from_tools():
    ok = out("02:00–05:00, 22.1 ct/kWh wholesale on average, 57.4% renewable; 3 hours under 23.")
    assert value(scorers.numbers_from_tools(Q, ok)) is True
    assert value(scorers.numbers_from_tools(Q, out("02:00–05:00 at about 22 ct."))) is True
    bad = scorers.numbers_from_tools(Q, out("02:00–05:00, 19.5 ct/kWh."))
    assert value(bad) is False and "19.5" in bad.rationale
    assert value(scorers.numbers_from_tools(Q, out("About 21 ct.", steps=()))) is False


def test_unicode_dates_and_apostrophes():
    # gpt-oss writes non-breaking hyphens in dates and curly apostrophes
    assert value(scorers.numbers_from_tools(Q, out("No data for Austria on 2026\u201112\u201120.")))
    prices = {"missing": "prices"}
    assert value(scorers.says_missing(out("The auction hasn\u2019t published them yet."), prices))
    country = {"missing": "country"}
    assert value(scorers.says_missing(out("France isn\u2019t covered by my data."), country))
    assert value(scorers.says_missing(out("France is not one of these countries."), country))


def test_more_ways_to_say_it_and_stopped_runs():
    data = {"missing": "data"}
    assert value(scorers.says_missing(out("There is no day-ahead data available for it."), data))
    assert (
        scorers.numbers_from_tools(Q, out("I could not finish within 60 s.", stopped="time_limit"))
        is None
    )


def test_numbers_in_a_tool_error_count():
    step = {"tool": "best_window", "args": {}, "result": {"error": "the cheapest hour costs 20.92"}}
    answer = "No 3-hour window: the cheapest hour costs 20.92 ct/kWh."
    assert value(scorers.numbers_from_tools(Q, out(answer, steps=[step]))) is True


def test_says_missing():
    assert value(scorers.says_missing(out("Prices are not published yet."), {"missing": "prices"}))
    assert not value(scorers.says_missing(out("02:00–05:00."), {"missing": "prices"}))
    assert value(scorers.says_missing(out("There is no forecast for it."), {"missing": "forecast"}))
    assert value(
        scorers.says_missing(out("I only cover these 7 countries."), {"missing": "country"})
    )
    assert value(scorers.says_missing(out("No window fits that cap."), {"missing": "window"}))
    assert value(
        scorers.says_missing(out("I only answer electricity questions."), {"missing": "scope"})
    )
    assert scorers.says_missing(out("x"), {"start": "02:00"}) is None


def test_used_a_tool_and_finished():
    assert value(scorers.used_a_tool(out("x"), {})) is True
    assert value(scorers.used_a_tool(out("x", steps=()), {})) is False
    assert scorers.used_a_tool(out("x", steps=()), {"missing": "scope"}) is None
    assert scorers.used_a_tool(out("x", steps=()), {"missing": "country"}) is None
    assert value(scorers.finished(out("x"))) is True
    assert value(scorers.finished(out("x", stopped="step_limit"))) is False


def test_scorers_list():
    names = [s.name for s in scorers.SCORERS]
    assert names[:5] == [
        "window_correct",
        "numbers_from_tools",
        "says_missing",
        "used_a_tool",
        "finished",
    ]
    assert len(names) == 6  # plus one LLM judge
