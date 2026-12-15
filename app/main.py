"""The Databricks App: the greenest and cheapest hours of a day (Explorer), questions to the
agent (Ask) and the pipeline's health. Databricks Apps runs `python main.py` (app.yaml)."""

from __future__ import annotations

import logging
import os
from datetime import date, datetime
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

import agent
import gradio as gr
import tools as user_tools
import views
from queries import Queries, Unavailable

WAITING = "Warming up the SQL warehouse…"
DOWN = "The SQL warehouse didn't answer (it may still be starting). Try again in a moment."
SETUP = (
    "The app can't read the gold tables: no Databricks credentials (locally: DATABRICKS_HOST, "
    "DATABRICKS_TOKEN, DATABRICKS_WAREHOUSE_ID), the tables don't exist yet, or the app has no "
    "permission. Run the pipeline once and apply the README's GRANT step."
)


PROMPT = Path(__file__).parent / "prompt.md"
NO_TOOLS = "The agent has no tools yet: they go in app/tools.py."
EMPTY = "Type a question, for example: when are the 3 cheapest hours in Austria tomorrow?"
log = logging.getLogger(__name__)


def today() -> str:
    return datetime.now(ZoneInfo("Europe/Vienna")).date().isoformat()


def parse_day(text) -> date | None:
    try:
        return date.fromisoformat(str(text or "")[:10])
    except ValueError:
        return None


def explore(q, country: str, day_text, compare: str):
    day = parse_day(day_text)
    if day is None:
        yield "Pick a date as YYYY-MM-DD.", None
        return
    yield WAITING, None
    try:
        frames = {country: q.day(country, day)}
        if compare and compare != country:
            frames[compare] = q.day(compare, day)
    except Unavailable as e:
        yield (SETUP if e.setup else DOWN), None
        return
    text = "\n\n".join(views.summary(c, day, df) for c, df in frames.items())
    shown = {views.COUNTRIES[c]: df for c, df in frames.items() if not df.empty}
    yield text, (views.day_figure(shown) if shown else None)


def how(steps: list[agent.Step]) -> str:
    """One line per tool call: the tool, its arguments and what it returned (shortened)."""

    def short(value) -> str:
        text = agent.to_json(value)
        return text if len(text) <= 500 else text[:499] + "…"

    return "\n".join(f"- `{s.tool}` {short(s.args)} → {short(s.result)}" for s in steps)


def answer(q, question: str, *, tools=None, client_factory=None, system=None):
    tools = tools or user_tools
    if not (question or "").strip():
        yield EMPTY, ""
        return
    if not tools.TOOLS:
        yield NO_TOOLS, ""
        return
    yield "Thinking…", ""
    try:
        client = (client_factory or agent.model_client)()
    except Exception:  # noqa: BLE001 — no credentials or no endpoint: a message, and the log
        log.exception("no model client")
        yield agent.MODEL_DOWN, ""
        return
    result = agent.ask(
        question,
        client=client,
        tools=tools,
        q=q,
        system=system if system is not None else PROMPT.read_text(),
        today=date.fromisoformat(today()),
        model=os.environ.get("ENERGY_AGENT_MODEL") or agent.MODEL,
    )
    yield result.text, how(result.steps)


def health(q):
    yield WAITING, None, None, None
    try:
        fresh, rules, updates = q.freshness(), q.expectations(), q.updates()
    except Unavailable as e:
        yield (SETUP if e.setup else DOWN), None, None, None
        return
    yield "", views.freshness_table(fresh), views.rules_table(rules), updates


def build(q=None) -> gr.Blocks:
    q = q or Queries()
    choices = [(name, code) for code, name in views.COUNTRIES.items()]
    with gr.Blocks(title="European electricity") as demo:
        gr.Markdown(
            "# European electricity\nWhen is power greenest and cheapest? Austria and its "
            f"neighbours, every 15 minutes since 2023.  \n_{views.ATTRIBUTION}_"
        )
        with gr.Tab("Explorer"):
            with gr.Row():
                country = gr.Dropdown(choices, value="at", label="Country")
                day = gr.DateTime(value=today, include_time=False, type="string", label="Date")
                compare = gr.Dropdown([("None", "")] + choices, value="", label="Compare with")
                explore_btn = gr.Button("Explore", variant="primary")
            text = gr.Markdown()
            plot = gr.Plot()
            explore_btn.click(partial(explore, q), [country, day, compare], [text, plot])
        with gr.Tab("Ask"):
            question = gr.Textbox(label="Question", placeholder=EMPTY.split(": ", 1)[1])
            ask_btn = gr.Button("Ask", variant="primary")
            reply = gr.Markdown()
            with gr.Accordion("How I got this", open=False):
                steps = gr.Markdown()
            ask_btn.click(partial(answer, q), question, [reply, steps])
            question.submit(partial(answer, q), question, [reply, steps])
        with gr.Tab("Health"):
            load = gr.Button("Load")
            status = gr.Markdown()
            fresh = gr.Dataframe(label=f"Freshness (stale after {views.STALE_HOURS} h)")
            rules = gr.Dataframe(label="Data-quality rules, last completed run")
            updates = gr.Dataframe(label="Last pipeline runs")
            load.click(partial(health, q), None, [status, fresh, rules, updates])
    return demo


if __name__ == "__main__":
    agent.setup_tracing()
    port = int(os.environ.get("DATABRICKS_APP_PORT", "8000"))
    build().launch(server_name="0.0.0.0", server_port=port)
