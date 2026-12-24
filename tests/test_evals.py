import json
from pathlib import Path

import pytest
import yaml

from evals import run
from tests.agent_fakes import FakeModel, example_tools, reply

ROOT = Path(__file__).resolve().parent.parent
ROW = {
    "inputs": {"question": "cheapest tomorrow in AT?", "today": "2026-12-14"},
    "expectations": {},
}


def test_load_set_rejects_a_day_outside_the_fixture(tmp_path):
    bad = {**ROW, "inputs": {**ROW["inputs"], "today": "2026-12-20"}}
    path = tmp_path / "set.jsonl"
    path.write_text(json.dumps(ROW) + "\n" + json.dumps(bad) + "\n\n")
    with pytest.raises(ValueError, match="line 2"):
        run.load_set(path)


def test_load_set_needs_a_question(tmp_path):
    path = tmp_path / "set.jsonl"
    path.write_text(json.dumps({"inputs": {"today": "2026-12-14"}}) + "\n")
    with pytest.raises(ValueError, match="line 1"):
        run.load_set(path)


def test_the_users_set_is_well_formed():
    run.load_set()  # empty is fine until the user writes it


def test_the_users_scorers_load():
    from evals import scorers

    assert isinstance(scorers.SCORERS, list)


def test_harness_runs_end_to_end_with_a_fake_model(tmp_path):
    import mlflow
    from mlflow.genai.scorers import scorer

    @scorer
    def has_answer(outputs) -> bool:
        return bool(outputs["answer"])

    call = reply(calls=[("cheapest_hour", {"country": "at", "day": "2026-12-15"})])
    model = FakeModel([call, reply("23:00"), call, reply("23:00")])
    predict = run.predict_fn(model, "fake", tools=example_tools, system="Today is {today}.")
    assert predict(**ROW["inputs"])["steps"][0]["result"]["local_hour"] == 23
    mlflow.set_tracking_uri(f"sqlite:///{tmp_path}/m.db")
    metrics = run.evaluate([ROW, ROW], predict, [has_answer], model="fake", experiment="evals")
    assert metrics["has_answer/mean"] == 1.0


def test_a_client_factory_gives_each_question_a_fresh_client():
    # one client for a whole run kept the OAuth token it was built with: past its expiry every
    # question failed with "Invalid Token" (2026-12-24)
    made = []

    def factory():
        made.append(FakeModel([reply("ok")]))
        return made[-1]

    predict = run.predict_fn(factory, "fake", tools=example_tools, system="")
    predict(**ROW["inputs"])
    predict(**ROW["inputs"])
    assert len(made) == 2 and all(len(m.calls) == 1 for m in made)


def test_eval_job_points_at_the_harness():
    job = yaml.safe_load((ROOT / "resources" / "eval_job.yml").read_text())["resources"]["jobs"][
        "eval"
    ]
    assert job["name"] == "energy-eval" and "schedule" not in job and "trigger" not in job
    task = job["tasks"][0]
    assert (ROOT / "resources" / task["spark_python_task"]["python_file"]).resolve() == (
        ROOT / "evals" / "run.py"
    )
    env = next(e for e in job["environments"] if e["environment_key"] == task["environment_key"])
    assert any("app/requirements.txt" in d for d in env["spec"]["dependencies"])
    assert any(d.startswith("mlflow>=") for d in env["spec"]["dependencies"])


def test_rate_limited_rows_are_counted_not_hidden(tmp_path, monkeypatch):
    import httpx
    import mlflow
    import openai
    from mlflow.genai.scorers import scorer

    @scorer
    def has_answer(outputs) -> bool:
        return bool(outputs["answer"])

    req = httpx.Request("POST", "https://x.invalid")
    limited = openai.RateLimitError("q", response=httpx.Response(429, request=req), body=None)
    predict = run.predict_fn(FakeModel([limited]), "fake", tools=example_tools, system="")
    mlflow.set_tracking_uri(f"sqlite:///{tmp_path}/m.db")
    metrics = run.evaluate([ROW, ROW], predict, [has_answer], model="fake", experiment="evals")
    assert metrics["model_errors"] == 2


def test_main_evaluates_one_question_at_a_time(monkeypatch):
    import os

    monkeypatch.delenv("MLFLOW_GENAI_EVAL_MAX_WORKERS", raising=False)
    monkeypatch.setattr(run, "load_set", lambda: [])
    assert run.main([]) == 1
    assert os.environ["MLFLOW_GENAI_EVAL_MAX_WORKERS"] == "1"


@pytest.mark.parametrize("row", run.load_set(), ids=lambda r: r["inputs"]["question"][:40])
def test_every_question_of_the_users_set_runs(row):
    """Does it run, not how well: the user's tools and prompt with a model that just answers."""
    out = run.predict_fn(FakeModel([reply("ok")]), "fake")(**row["inputs"])
    assert out == {"answer": "ok", "steps": [], "stopped": None}
