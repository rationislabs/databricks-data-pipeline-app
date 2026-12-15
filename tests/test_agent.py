from datetime import date

import agent
import httpx
import numpy as np
import openai
import pytest

from evals.fixture import FixtureQueries
from tests.agent_fakes import FakeModel, example_tools, reply

TODAY = date(2026, 12, 14)
CHEAPEST = ("cheapest_hour", {"country": "at", "day": "2026-12-15"})


def ask(model, **kw):
    kw = {"system": "Today is {today}.", "today": TODAY, **kw}
    return agent.ask(
        "When is power cheapest tomorrow?",
        client=model,
        tools=example_tools,
        q=FixtureQueries(),
        **kw,
    )


def test_tool_call_then_answer():
    model = FakeModel([reply(calls=[CHEAPEST]), reply("23:00, 20.9 ct/kWh.")])
    a = ask(model)
    assert a.text == "23:00, 20.9 ct/kWh." and a.stopped is None
    assert a.steps[0].tool == "cheapest_hour" and a.steps[0].result["local_hour"] == 23
    tool_msg = model.calls[1]["messages"][-1]
    assert tool_msg["role"] == "tool" and tool_msg["tool_call_id"] == "call_0"
    assert agent.json.loads(tool_msg["content"])["local_hour"] == 23
    assert model.calls[0]["tools"] == example_tools.TOOLS
    assert model.calls[0]["model"] == agent.MODEL


def test_today_reaches_the_system_prompt():
    model = FakeModel([reply("ok")])
    ask(model)
    assert model.calls[0]["messages"][0] == {"role": "system", "content": "Today is 2026-12-14."}
    assert model.calls[0]["messages"][1]["content"] == "When is power cheapest tomorrow?"


def test_unknown_tool_and_bad_json_are_errors_the_model_sees():
    model = FakeModel([reply(calls=[("nope", {}), ("cheapest_hour", "{oops")]), reply("sorry")])
    a = ask(model)
    assert a.text == "sorry" and len(a.steps) == 2
    assert a.steps[0].result == {"error": "unknown tool nope"}
    assert a.steps[1].result["error"].startswith("arguments are not valid JSON")


def test_tool_error_message_reaches_the_model():
    model = FakeModel(
        [reply(calls=[("cheapest_hour", {"country": "at", "day": "2026-12-16"})]), reply("not yet")]
    )
    a = ask(model)
    assert a.steps[0].result == {"error": "no prices for at on 2026-12-16"}
    assert "no prices" in model.calls[1]["messages"][-1]["content"]


def test_a_crashing_tool_is_reported_not_raised():
    model = FakeModel([reply(calls=[("cheapest_hour", {"country": "at"})]), reply("hm")])
    a = ask(model)
    assert a.steps[0].result["error"].startswith("tool failed: TypeError")


def test_step_limit():
    model = FakeModel([reply(calls=[CHEAPEST])])
    a = ask(model, max_steps=3)
    assert a.stopped == "step_limit" and len(model.calls) == 3 and len(a.steps) == 3
    assert "3 steps" in a.text


def test_time_limit(clock):
    model = FakeModel([reply(calls=[CHEAPEST])], clock=clock, cost=40.0)
    a = ask(model, time_limit_s=60.0, clock=clock)
    assert a.stopped == "time_limit" and len(model.calls) == 2
    assert model.calls[1]["timeout"] == pytest.approx(20.0)


def _request():
    return httpx.Request("POST", "https://example.invalid/serving-endpoints/chat/completions")


def test_rate_limit_and_endpoint_down():
    limited = openai.RateLimitError(
        "quota", response=httpx.Response(429, request=_request()), body=None
    )
    assert ask(FakeModel([limited])).text == agent.RATE_LIMITED
    down = openai.APIConnectionError(request=_request())
    a = ask(FakeModel([down]))
    assert (a.text, a.stopped) == (agent.MODEL_DOWN, "model_error")


def test_to_json_keeps_numbers_numbers():
    value = {"h": np.int64(3), "p": np.float64(1.5), "d": date(2026, 12, 15), "x": float("nan")}
    assert agent.to_json(value) == '{"h": 3, "p": 1.5, "d": "2026-12-15", "x": null}'


def test_to_json_of_rows():
    rows = FixtureQueries().hours("de", date(2026, 12, 15)).head(1)
    out = agent.json.loads(agent.to_json(rows))
    assert out[0]["renewable_share"] is None and out[0]["local_hour"] == 0


def test_a_trace_has_the_agent_model_and_tool_spans(tmp_path):
    import mlflow

    mlflow.set_tracking_uri(f"sqlite:///{tmp_path}/t.db")
    mlflow.tracing.enable()
    try:
        ask(FakeModel([reply(calls=[CHEAPEST]), reply("done")]))
        trace_id = mlflow.get_last_active_trace_id()
        mlflow.flush_trace_async_logging()
        trace = mlflow.get_trace(trace_id)
    finally:
        mlflow.tracing.disable()
    types = [s.span_type for s in trace.data.spans]
    assert types[0] == "AGENT" and "CHAT_MODEL" in types and "TOOL" in types
    tool = next(s for s in trace.data.spans if s.span_type == "TOOL")
    assert tool.name == "cheapest_hour" and tool.inputs == {"country": "at", "day": "2026-12-15"}


def test_setup_tracing_is_off_without_an_experiment():
    from mlflow.tracing.provider import is_tracing_enabled

    agent.setup_tracing({})
    assert not is_tracing_enabled()


def test_to_json_of_a_row_and_an_array():
    rows = FixtureQueries().hours("at", date(2026, 12, 15))
    row = rows.sort_values("rank_cheap").iloc[0]  # a Series, as a hand-written tool returns
    out = agent.json.loads(agent.to_json(row))
    assert out["local_hour"] == 23 and out["local_date"] == "2026-12-15"
    assert agent.to_json(np.array([1, 2])) == "[1, 2]"


def test_a_timeout_is_the_time_limit():
    a = ask(FakeModel([openai.APITimeoutError(request=_request())]))
    assert a.stopped == "time_limit"


def test_model_client_does_not_retry_and_is_not_deprecated(monkeypatch):
    import warnings
    from types import SimpleNamespace

    import databricks.sdk

    config = SimpleNamespace(
        host="https://dbc.example", authenticate=lambda: {"Authorization": "Bearer t0k"}
    )
    monkeypatch.setattr(databricks.sdk, "WorkspaceClient", lambda: SimpleNamespace(config=config))
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        client = agent.model_client()
    assert client.max_retries == 0
    assert str(client.base_url).rstrip("/") == "https://dbc.example/serving-endpoints"
    assert client._custom_headers["Authorization"] == "Bearer t0k"


def test_reasoning_models_content_parts_become_text():
    from types import SimpleNamespace

    parts = [{"type": "reasoning", "summary": []}, {"type": "text", "text": "23:00."}]
    msg = SimpleNamespace(role="assistant", content=parts, tool_calls=None)
    model = FakeModel([SimpleNamespace(choices=[SimpleNamespace(message=msg)])])
    assert ask(model).text == "23:00."


class BrokenTools:
    TOOLS = [
        {"type": "function", "function": {"name": "cheapest_hour", "parameters": {}}},
        {"type": "function", "function": {"name": "greenest_hour", "parameters": {}}},
        {"type": "function"},
    ]
    cheapest_hour = staticmethod(example_tools.cheapest_hour)


def test_tool_problems_are_named_before_the_model_is_called():
    model = FakeModel([reply("never")])
    a = agent.ask("x", client=model, tools=BrokenTools, q=FixtureQueries(), system="", today=TODAY)
    assert a.stopped == "tools" and model.calls == []
    assert "greenest_hour has a schema but no function" in a.text
    assert "TOOLS[2] has no function name" in a.text
    assert agent.tool_problems(example_tools) == []


def test_an_empty_answer_says_so():
    a = ask(FakeModel([reply("")]))
    assert a.text == agent.NO_ANSWER and a.stopped is None
