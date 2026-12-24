"""python -m evals.run [--model M] [--limit N] [--local]: ask the agent every question of
evals/set.jsonl over the frozen fixture, score the answers with evals/scorers.py, and log the
run to MLflow (the workspace experiment `energy-agent`, or `--local`: mlruns.db here). The model
is always the workspace's: this needs your Databricks login. Also runs as the energy-eval job."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable
from dataclasses import asdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT, ROOT / "app"):  # a plain script in the eval job: make both importable
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
# evaluate() would first call the agent once more to check tracing: one more model call per run
# (quota) and one more row in model_errors
os.environ.setdefault("MLFLOW_GENAI_EVAL_SKIP_TRACE_VALIDATION", "True")

import agent  # noqa: E402
import mlflow  # noqa: E402

from evals.fixture import FixtureQueries  # noqa: E402

SET = Path(__file__).parent / "set.jsonl"
PROMPT = ROOT / "app" / "prompt.md"
TODAYS = {"2026-12-14", "2026-12-15"}  # the fixture's two days (evals/build_fixture.py)


def load_set(path: Path = SET) -> list[dict]:
    rows = []
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        inputs = row.get("inputs") or {}
        if not isinstance(inputs.get("question"), str) or not inputs["question"].strip():
            raise ValueError(f"{path.name} line {n}: inputs.question is missing")
        if inputs.get("today") not in TODAYS:
            raise ValueError(f"{path.name} line {n}: inputs.today must be one of {sorted(TODAYS)}")
        rows.append(row)
    return rows


def predict_fn(client, model: str, *, tools=None, system: str | None = None) -> Callable:
    """`client` is a model client, or a function that makes one: then each question gets a
    fresh client, so a run longer than the OAuth token's life keeps working."""
    if tools is None:
        import tools  # the user's, in app/
    system = system if system is not None else PROMPT.read_text()
    q = FixtureQueries()

    def predict(question: str, today: str) -> dict:
        a = agent.ask(
            question,
            client=client() if callable(client) else client,
            tools=tools,
            q=q,
            system=system,
            today=date.fromisoformat(today),
            model=model,
        )
        return {"answer": a.text, "steps": [asdict(s) for s in a.steps], "stopped": a.stopped}

    return predict


def evaluate(rows: list[dict], predict: Callable, scorers: list, *, model: str, experiment: str):
    """Metrics per scorer, plus model_errors: answers that are a rate limit or a dead endpoint,
    not the agent's (a comparison with many of them compares luck)."""
    errors = []

    def counted(question: str, today: str) -> dict:
        out = predict(question, today)
        if out["stopped"] == "model_error":
            errors.append(question)
        return out

    mlflow.set_experiment(experiment)
    with mlflow.start_run(tags={"model": model}):
        result = mlflow.genai.evaluate(data=rows, predict_fn=counted, scorers=scorers)
        mlflow.log_metric("model_errors", len(errors))
    return {**{k: float(v) for k, v in result.metrics.items()}, "model_errors": len(errors)}


def main(argv: list[str] | None = None) -> int:
    from evals.scorers import SCORERS

    # one question at a time: Free Edition's pay-per-token limits are low
    os.environ.setdefault("MLFLOW_GENAI_EVAL_MAX_WORKERS", "1")
    p = argparse.ArgumentParser(prog="python -m evals.run")
    p.add_argument("--model", default=agent.MODEL)
    p.add_argument("--limit", type=int, default=0, help="only the first N questions")
    p.add_argument("--local", action="store_true", help="log to mlruns.db here")
    args = p.parse_args(argv)

    rows = load_set()
    if args.limit:
        rows = rows[: args.limit]
    if not rows or not SCORERS:
        print("evals/set.jsonl and evals/scorers.py are still empty: nothing to evaluate")
        return 1
    if args.local:
        mlflow.set_tracking_uri("sqlite:///mlruns.db")
        experiment = "energy-agent"
    else:
        from databricks.sdk import WorkspaceClient

        mlflow.set_tracking_uri("databricks")
        experiment = f"/Users/{WorkspaceClient().current_user.me().user_name}/energy-agent"
    metrics = evaluate(
        rows,
        predict_fn(lambda: agent.model_client().with_options(max_retries=2), args.model),
        SCORERS,
        model=args.model,
        experiment=experiment,
    )
    for name, value in sorted(metrics.items()):
        print(f"{name}: {value:.3f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
