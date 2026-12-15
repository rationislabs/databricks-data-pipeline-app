"""The agent loop: a workspace Foundation Model endpoint (OpenAI-compatible chat completions)
calls tools until it has an answer. The tools and the system prompt are the user's
(app/tools.py, app/prompt.md); this module only runs them.

The tools contract:
- `tools.TOOLS`: OpenAI-format schemas, {"type": "function", "function": {name, description,
  parameters}}.
- One module-level function per tool, same name, called as `fn(q, **args)`; `q.hours(country,
  day)` gives the rows of gold.tomorrow_hours for one country and day: `country` a lowercase
  code ("at"), `day` a `datetime.date` (not a string), a pandas DataFrame back.
- Return anything `to_json` can write; raise `ToolError("...")` with a message for the model.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from dataclasses import dataclass, field
from datetime import date

import mlflow
import openai
from mlflow.entities import SpanType
from queries import Unavailable

MODEL = "databricks-meta-llama-3-3-70b-instruct"
MAX_STEPS = 6  # model calls per question
TIME_LIMIT_S = 60.0  # per question; also bounds each model call
RATE_LIMITED = "The model is busy or today's quota is used up. Try again later."
MODEL_DOWN = "The model endpoint didn't answer. Try again in a moment."
NO_ANSWER = (
    "The model gave no answer (it may have run out of room). Try again, or ask more narrowly."
)
log = logging.getLogger(__name__)


class ToolError(Exception):
    """Raised by a tool with a message the model can act on."""


@dataclass
class Step:
    tool: str
    args: dict
    result: object  # what the tool returned, or {"error": "..."}


@dataclass
class Answer:
    text: str
    steps: list[Step] = field(default_factory=list)
    stopped: str | None = None  # None, "step_limit", "time_limit", "model_error", "tools"


def _plain(value):
    """What json can write: numpy scalars as numbers, dates as ISO, rows as records, NaN as null."""
    if hasattr(value, "to_dict") and hasattr(value, "columns"):  # a DataFrame
        value = value.astype(object).where(value.notna(), None).to_dict("records")
    elif hasattr(value, "to_dict"):  # a Series: one row
        value = value.to_dict()
    elif hasattr(value, "tolist") and getattr(value, "shape", ()) != ():  # a numpy array
        value = value.tolist()
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    if hasattr(value, "item") and not isinstance(value, str | bytes):  # numpy scalar
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, date):
        return value.isoformat()
    if value is not None and value.__class__.__name__ in ("NAType", "NaTType"):
        return None
    return value


def to_json(value) -> str:
    return json.dumps(_plain(value), allow_nan=False, default=str)


def tool_problems(tools) -> list[str]:
    """Mistakes in tools.TOOLS that would otherwise surface as a crash or a misleading error."""
    problems = []
    for i, t in enumerate(tools.TOOLS):
        name = (t.get("function") or {}).get("name") if isinstance(t, dict) else None
        if not name:
            problems.append(f"TOOLS[{i}] has no function name")
        elif not callable(getattr(tools, name, None)):
            problems.append(f"tool {name} has a schema but no function")
    return problems


def _call(tools, q, name: str, arguments: str):
    fn = getattr(tools, name, None) if name in _names(tools) else None
    if fn is None:
        return {}, {"error": f"unknown tool {name}"}
    try:
        args = json.loads(arguments or "{}")
    except ValueError:
        return {}, {"error": f"arguments are not valid JSON: {arguments}"}
    if not isinstance(args, dict):
        return {}, {"error": f"arguments must be a JSON object: {arguments}"}
    try:
        return args, _plain(fn(q, **args))
    except ToolError as e:
        return args, {"error": str(e)}
    except Unavailable:
        return args, {"error": "data not available: the SQL warehouse did not answer"}
    except Exception as e:  # noqa: BLE001 — the model gets a message, the log the cause
        log.exception("tool %s failed", name)
        return args, {"error": f"tool failed: {type(e).__name__}: {e}"}


def _names(tools) -> set[str]:
    return {t["function"]["name"] for t in tools.TOOLS}


@mlflow.trace(span_type=SpanType.AGENT)
def ask(
    question: str,
    *,
    client,
    tools,
    q,
    system: str,
    today: date,
    model: str = MODEL,
    max_steps: int = MAX_STEPS,
    time_limit_s: float = TIME_LIMIT_S,
    clock=time.monotonic,
) -> Answer:
    messages = [
        {"role": "system", "content": system.replace("{today}", today.isoformat())},
        {"role": "user", "content": question},
    ]
    if problems := tool_problems(tools):
        return Answer("The tools have problems: " + "; ".join(problems) + ".", [], "tools")
    steps: list[Step] = []
    started = clock()
    for _ in range(max_steps):
        remaining = time_limit_s - (clock() - started)
        if remaining <= 0:
            text = f"I could not finish within {time_limit_s:.0f} seconds."
            return Answer(text, steps, "time_limit")
        try:
            with mlflow.start_span(name=model, span_type=SpanType.CHAT_MODEL) as span:
                span.set_inputs({"messages": messages})
                message = (
                    client.chat.completions.create(
                        model=model, messages=messages, tools=tools.TOOLS, timeout=remaining
                    )
                    .choices[0]
                    .message
                )
                span.set_outputs({"content": message.content, "tool_calls": _calls(message)})
        except openai.APITimeoutError:
            text = f"I could not finish within {time_limit_s:.0f} seconds."
            return Answer(text, steps, "time_limit")
        except openai.RateLimitError:
            return Answer(RATE_LIMITED, steps, "model_error")
        except openai.APIError:
            log.exception("model call failed")
            return Answer(MODEL_DOWN, steps, "model_error")
        if not message.tool_calls:
            return Answer(_text(message.content) or NO_ANSWER, steps)
        messages.append(
            {"role": "assistant", "content": message.content, "tool_calls": _calls(message)}
        )
        for call in message.tool_calls:
            with mlflow.start_span(name=call.function.name, span_type=SpanType.TOOL) as span:
                args, result = _call(tools, q, call.function.name, call.function.arguments)
                span.set_inputs(args)
                span.set_outputs(result)
            steps.append(Step(call.function.name, args, result))
            messages.append({"role": "tool", "tool_call_id": call.id, "content": to_json(result)})
    return Answer(f"I could not finish within {max_steps} steps.", steps, "step_limit")


def _text(content) -> str:
    """Reasoning models (gpt-oss) answer with parts; the answer is the text parts."""
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if p.get("type") == "text")
    return content or ""


def _calls(message) -> list[dict]:
    return [
        {
            "id": c.id,
            "type": "function",
            "function": {"name": c.function.name, "arguments": c.function.arguments},
        }
        for c in message.tool_calls or []
    ]


def setup_tracing(env=os.environ) -> None:
    """Traces go to the app's MLflow experiment; without one, tracing is off."""
    experiment = env.get("MLFLOW_EXPERIMENT_ID")
    if not experiment:
        mlflow.tracing.disable()
        return
    mlflow.set_tracking_uri("databricks")
    mlflow.set_experiment(experiment_id=experiment)
    mlflow.tracing.enable()


def model_client():
    """An OpenAI client for the workspace's serving endpoints, as the app's own identity. No
    retries: they would run past the time limit (each retry gets the whole timeout again).
    Built here: the SDK's get_open_ai_client is deprecated in favour of another package."""
    from databricks.sdk import WorkspaceClient

    cfg = WorkspaceClient().config
    # ponytail: the token is read once; fine for a client made per question. A long-lived client
    # would need databricks-openai's refreshing auth.
    return openai.OpenAI(
        base_url=f"{cfg.host}/serving-endpoints",
        api_key="unused",  # the Authorization header below wins
        default_headers=cfg.authenticate(),
        max_retries=0,
    )
