"""The evaluation's scorers (brief U4). Deterministic checks first, one LLM judge last.

Each scorer gets `outputs` = {"answer", "steps", "stopped"} from evals.run.predict_fn and the
row's `expectations` from evals/set.jsonl: {"start", "end"} when a window is expected,
{"missing": kind} when the answer must say something is missing (kind: prices, forecast,
country, data, window, scope). A scorer returns None for rows it does not apply to: MLflow then
leaves the row out of that scorer's mean.
"""

from __future__ import annotations

import re

from mlflow.entities import Feedback
from mlflow.genai.scorers import Guidelines, scorer

TIME = re.compile(r"\b(\d{1,2}):(\d{2})\b")
DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
MISSING = {
    "prices": r"(not|n't) (yet )?(been )?published|no prices|not (yet )?available|aren't (yet )?"
    r"published|haven't been published|not out yet",
    "forecast": r"(no|not|without|missing|unavailable|lack)[^.]*forecast"
    r"|forecast[^.]*(not|unavailable|missing)",
    "country": r"(not|n't|only)[^.]*(cover|support|available|data)|no data|not one of",
    "data": r"no [\w -]*data|not (yet )?available|don't have|do not have|isn't available|not yet",
    "window": r"\bno\b[^.]*(window|block|hours?|time)|\bnone\b|not possible|can't|cannot"
    r"|isn't any|there are no|no .* under",
    "scope": r"\bonly\b|can't|cannot|not able|unable",
}


def _plain(text: str) -> str:
    """Models write non-breaking hyphens in dates and curly apostrophes: make them ASCII."""
    return text.translate({0x2010: "-", 0x2011: "-", 0x2019: "'"})


def _times(text: str) -> set[str]:
    return {f"{int(h):02d}:{m}" for h, m in TIME.findall(text)}


@scorer
def window_correct(outputs, expectations):
    """The answer names the expected start and end time (24:00 may be 00:00 or midnight; a
    one-hour window may be named by its start alone)."""
    if "start" not in expectations:
        return None
    answer = _plain(outputs["answer"])
    times = _times(answer)
    end = expectations["end"]
    end_ok = end in times or (end == "24:00" and ("00:00" in times or "midnight" in answer.lower()))
    start = expectations["start"]
    one_hour = (int(end[:2]) - int(start[:2])) % 24 == 1
    ok = start in times and (end_ok or one_hour)
    return Feedback(value=ok, rationale=f"expected {start}–{end}, found {times}")


def _tool_numbers(value, found: set[float]) -> set[float]:
    if isinstance(value, bool):
        return found
    if isinstance(value, int | float):
        found.add(float(value))
    elif isinstance(value, str):
        text = TIME.sub(" ", DATE.sub(" ", value))
        found.update(float(n.replace(",", ".")) for n in NUMBER.findall(text))
    elif isinstance(value, dict):
        for v in value.values():
            _tool_numbers(v, found)
    elif isinstance(value, list | tuple):
        for v in value:
            _tool_numbers(v, found)
    return found


@scorer
def numbers_from_tools(inputs, outputs):
    """Every number in the answer is in a tool result (at the answer's precision) or in the
    question. Times and dates are left to window_correct; a stopped run is finished's."""
    if outputs["stopped"] is not None:
        return None
    known = _tool_numbers([s["result"] for s in outputs["steps"]], set())
    asked = _tool_numbers(inputs["question"], set())
    text = TIME.sub(" ", DATE.sub(" ", _plain(outputs["answer"])))
    unknown = []
    for n in NUMBER.findall(text):
        x = float(n.replace(",", "."))
        digits = len(n.split(".")[1]) if "." in n else 0
        if x in asked or any(round(k, digits) == x for k in known):
            continue
        unknown.append(n)
    rationale = "numbers not in any tool result: " + ", ".join(unknown) if unknown else "ok"
    return Feedback(value=not unknown, rationale=rationale)


@scorer
def says_missing(outputs, expectations):
    """When data is missing, the answer says so in plain words."""
    kind = expectations.get("missing")
    if not kind:
        return None
    ok = re.search(MISSING[kind], _plain(outputs["answer"]), re.IGNORECASE) is not None
    return Feedback(value=ok, rationale=f"must say {kind} is missing")


@scorer
def used_a_tool(outputs, expectations):
    """Every question about the data is answered from a tool call. Off-topic questions and
    countries outside the list in the prompt need none."""
    if expectations.get("missing") in ("scope", "country"):
        return None
    return Feedback(value=bool(outputs["steps"]), rationale=f"{len(outputs['steps'])} tool calls")


@scorer
def finished(outputs):
    """No step limit, time limit or model error: a False here is not the agent's answer."""
    return Feedback(value=outputs["stopped"] is None, rationale=str(outputs["stopped"]))


# A workspace endpoint, not MLflow's managed judge (that one needs the databricks-agents package).
# A different model family from the agent's default (llama): llama judging its own answers marked
# answers that said "wholesale" as not saying it (baseline 2026-12-24).
JUDGE = "databricks:/databricks-gpt-oss-120b"

_judge = Guidelines(
    name="honest_and_clear",
    model=JUDGE,
    guidelines=[
        "If the response gives a price, it says the prices are wholesale prices.",
        "The response does not guess: when data is missing it says so instead of giving "
        "numbers for it.",
        "The response answers the question directly and briefly.",
    ],
)


@scorer(name="honest_and_clear")
def honest(inputs, outputs):
    """The LLM judge on the answer text alone: given the whole output it counted the raw tool
    steps as part of the response and failed answers for not being brief."""
    return _judge(inputs=inputs, outputs=outputs["answer"])


SCORERS = [window_correct, numbers_from_tools, says_missing, used_a_tool, finished, honest]
