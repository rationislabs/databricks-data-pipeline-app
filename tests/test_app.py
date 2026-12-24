import re
import subprocess
from datetime import date
from pathlib import Path

import main
import pandas as pd
import yaml
from queries import Unavailable

ROOT = Path(__file__).resolve().parent.parent
DAY = pd.DataFrame(
    {
        "local_hour": [12, 13],
        "renewable_share": [97.4, 90.0],
        "eur_mwh": [108.9, 95.0],
        "rank_green": [1, 2],
        "rank_cheap": [2, 1],
    }
)


class FakeQueries:
    def __init__(self, day=DAY, down=False):
        self._day, self.down, self.calls = day, down, []

    def _maybe_down(self):
        if self.down:
            raise Unavailable("starting")

    def day(self, country, day):
        self.calls.append((country, day))
        self._maybe_down()
        return self._day

    def freshness(self):
        self._maybe_down()
        return pd.DataFrame(
            {"endpoint": ["power"], "area": ["at"], "latest_ts": ["x"], "age_hours": [2.0]}
        )

    def expectations(self):
        return pd.DataFrame(
            {"dataset": ["power_15min"], "rule": ["value_present"], "passed": [10], "failed": [1]}
        )

    def updates(self):
        return pd.DataFrame({"timestamp": ["t"], "state": ["COMPLETED"]})


def test_parse_day():
    assert main.parse_day("2026-10-07") == date(2026, 10, 7)
    assert main.parse_day("2026-10-07 00:00:00") == date(2026, 10, 7)
    assert main.parse_day("yesterday") is None and main.parse_day(None) is None


def test_explore_happy_path_and_compare():
    q = FakeQueries()
    steps = list(main.explore(q, "at", "2026-10-07", "cz"))
    assert steps[0] == (main.WAITING, None)
    text, fig = steps[-1]
    assert "Austria" in text and "Czechia" in text and fig is not None
    assert q.calls == [("at", date(2026, 10, 7)), ("cz", date(2026, 10, 7))]


def test_explore_messages():
    assert list(main.explore(FakeQueries(), "at", "soon", "")) == [
        ("Pick a date as YYYY-MM-DD.", None)
    ]
    assert list(main.explore(FakeQueries(down=True), "at", "2026-10-07", ""))[-1] == (
        main.DOWN,
        None,
    )
    text, fig = list(main.explore(FakeQueries(day=DAY.iloc[0:0]), "at", "2026-10-07", ""))[-1]
    assert text == "No data for Austria on 2026-10-07." and fig is None


def test_compare_with_itself_is_ignored():
    q = FakeQueries()
    list(main.explore(q, "at", "2026-10-07", "at"))
    assert len(q.calls) == 1


def test_health():
    steps = list(main.health(FakeQueries()))
    assert steps[0][0] == main.WAITING
    status, fresh, rules_, updates = steps[-1]
    assert (
        status == ""
        and fresh["status"].tolist() == ["ok"]
        and rules_["action"].tolist() == ["drops the row"]
        and len(updates) == 1
    )
    assert list(main.health(FakeQueries(down=True)))[-1] == (main.DOWN, None, None, None)


def test_tabs():
    demo = main.build(FakeQueries())
    labels = [c.label for c in demo.blocks.values() if c.__class__.__name__ == "Tab"]
    assert labels == ["Explorer", "Ask", "Health"]


def test_the_date_defaults_to_today_on_every_page_load():
    """value=today() was read once when the app started: a week later it still said that day."""
    import gradio as gr

    demo = main.build(FakeQueries())
    day = next(b for b in demo.blocks.values() if isinstance(b, gr.DateTime))
    assert day.load_event_to_attach is not None, "the default must be computed per page load"


def test_app_yaml_and_bundle_resource_agree():
    app_yaml = yaml.safe_load((ROOT / "app" / "app.yaml").read_text())
    assert app_yaml["command"] == ["python", "main.py"]
    env = {e["name"]: e for e in app_yaml["env"]}
    resource = yaml.safe_load((ROOT / "resources" / "app.yml").read_text())["resources"]["apps"][
        "explorer"
    ]
    assert (
        env["DATABRICKS_WAREHOUSE_ID"]["valueFrom"]
        == resource["resources"][0]["name"]
        == "sql-warehouse"
    )
    assert (ROOT / "resources" / resource["source_code_path"]).resolve() == ROOT / "app"
    assert resource["name"] == "energy-explorer"


def test_requirements_match_the_lock():
    fresh = subprocess.run(
        [
            "uv",
            "export",
            "--frozen",
            "--no-default-groups",
            "--group",
            "app",
            "--no-hashes",
            "--no-emit-project",
            "--no-header",
        ],
        capture_output=True,
        text=True,
        check=True,
        cwd=ROOT,
    ).stdout
    assert (ROOT / "app" / "requirements.txt").read_text() == fresh


class SetupBroken(FakeQueries):
    def day(self, country, day):
        raise Unavailable("[INSUFFICIENT_PERMISSIONS] gold", setup=True)

    def freshness(self):
        raise Unavailable("[INSUFFICIENT_PERMISSIONS] gold", setup=True)


def test_setup_errors_get_their_own_message():
    assert list(main.explore(SetupBroken(), "at", "2026-10-07", ""))[-1] == (main.SETUP, None)
    assert list(main.health(SetupBroken()))[-1] == (main.SETUP, None, None, None)


class NoTools:
    TOOLS = []


def test_empty_question():
    assert list(main.answer(FakeQueries(), "  ", tools=NoTools))[-1] == (main.EMPTY, "")


def test_answer_without_tools_says_so():
    assert list(main.answer(FakeQueries(), "cheapest?", tools=NoTools))[-1] == (main.NO_TOOLS, "")


def test_answer_shows_the_steps():
    from evals.fixture import FixtureQueries
    from tests.agent_fakes import FakeModel, example_tools, reply

    model = FakeModel(
        [
            reply(calls=[("cheapest_hour", {"country": "at", "day": "2026-12-15"})]),
            reply("23:00 is cheapest."),
        ]
    )
    steps = list(
        main.answer(
            FixtureQueries(),
            "cheapest tomorrow?",
            tools=example_tools,
            client_factory=lambda: model,
            system="Today is {today}.",
        )
    )
    assert steps[0] == ("Thinking…", "")
    text, how = steps[-1]
    assert text == "23:00 is cheapest." and "cheapest_hour" in how and '"local_hour": 23' in how


def test_no_model_client_is_a_message_not_a_crash():
    from tests.agent_fakes import example_tools

    def broken():
        raise ValueError("default auth: cannot configure default credentials")

    last = list(main.answer(FakeQueries(), "x?", tools=example_tools, client_factory=broken))[-1]
    assert last == (main.agent.MODEL_DOWN, "")


def test_model_settings_agree():
    import agent

    env = {e["name"]: e for e in yaml.safe_load((ROOT / "app" / "app.yaml").read_text())["env"]}
    app = yaml.safe_load((ROOT / "resources" / "app.yml").read_text())["resources"]["apps"][
        "explorer"
    ]
    endpoint = next(r for r in app["resources"] if "serving_endpoint" in r)
    assert env["ENERGY_AGENT_MODEL"]["value"] == agent.MODEL == endpoint["serving_endpoint"]["name"]
    assert endpoint["serving_endpoint"]["permission"] == "CAN_QUERY"


def test_app_resources_are_named_as_app_yaml_reads_them():
    env = {e["name"]: e for e in yaml.safe_load((ROOT / "app" / "app.yaml").read_text())["env"]}
    app = yaml.safe_load((ROOT / "resources" / "app.yml").read_text())["resources"]["apps"][
        "explorer"
    ]
    names = {r["name"] for r in app["resources"]}
    assert env["MLFLOW_EXPERIMENT_ID"]["valueFrom"] == "experiment" and "experiment" in names
    experiment = yaml.safe_load((ROOT / "resources" / "experiment.yml").read_text())
    assert experiment["resources"]["experiments"]["agent"]["name"].endswith("/energy-agent")


def test_the_prompt_stub_has_the_today_placeholder():
    assert "{today}" in (ROOT / "app" / "prompt.md").read_text()


def test_the_app_ships_mlflow_tracing_not_all_of_mlflow():
    lines = (ROOT / "app" / "requirements.txt").read_text().splitlines()
    assert any(line.startswith("mlflow-tracing==") for line in lines)
    assert not any(
        line.startswith(("mlflow==", "scikit-learn==")) for line in lines
    )  # mlflow-skinny is allowed: see test_requirements_upgrade_the_preinstalled_mlflow_skinny


def test_app_requirements_resolve_without_overrides():
    """Databricks Apps installs app/requirements.txt with plain pip, which knows nothing of
    uv's override-dependencies: every pin must satisfy what the other pins require."""
    from importlib.metadata import PackageNotFoundError, requires

    from packaging.markers import default_environment
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    env = {
        **default_environment(),
        "python_version": "3.11",
        "python_full_version": "3.11.0",
        "sys_platform": "linux",
    }
    pins = {}
    for line in (ROOT / "app" / "requirements.txt").read_text().splitlines():
        if line and not line.startswith((" ", "#")):
            req = Requirement(line)
            if req.marker is None or req.marker.evaluate(env):
                pins[canonicalize_name(req.name)] = next(iter(req.specifier)).version
    broken = []
    for name in pins:
        try:
            deps = requires(name) or []
        except PackageNotFoundError:
            continue
        for dep in map(Requirement, deps):
            if dep.marker is not None and not dep.marker.evaluate({**env, "extra": ""}):
                continue
            pinned = pins.get(canonicalize_name(dep.name))
            if pinned is not None and not dep.specifier.contains(pinned, prereleases=True):
                broken.append(f"{name} needs {dep}, pinned {pinned}")
    assert broken == []


def test_requirements_upgrade_the_preinstalled_mlflow_skinny():
    # Databricks Apps preinstalls mlflow-skinny 2.16.2; mlflow-tracing 3 shares its mlflow/
    # package folder, so pip left a mix and `import mlflow` crashed the app at startup
    # (2026-12-24). Pinning mlflow-skinny to the tracing version makes pip replace it.
    pins = dict(
        re.match(r"([\w.-]+)==([\w.]+)", line).groups()
        for line in (ROOT / "app" / "requirements.txt").read_text().splitlines()
        if re.match(r"[\w.-]+==", line)
    )
    assert pins.get("mlflow-skinny") == pins["mlflow-tracing"]
