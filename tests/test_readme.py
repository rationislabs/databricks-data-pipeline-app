from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_readme_covers_the_promises():
    text = (ROOT / "README.md").read_text()
    for needle in (
        "Energy-Charts (Fraunhofer ISE), CC BY 4.0",
        "Bundesnetzagentur | SMARD.de",
        "Free Edition",
        "trusted domains",
        "24 hours",
        "GRANT USE CATALOG",
        "DATABRICKS_HOST",
        "Serverless Starter Warehouse",
        "uv run inv ingest",
        "RationisLabsEnergyLakehouse/1.0 (+https://github.com/rationislabs/databricks-data-pipeline-app)",
        "databricks bundle run explorer",
    ):
        assert needle in text, needle


def test_every_inv_task_the_readme_names_exists():
    """A renamed task in tasks.py would leave the README pointing at a command that fails."""
    import re

    text = (ROOT / "README.md").read_text()
    named = set(re.findall(r"\binv ([a-z][a-z-]*)", text))
    named |= set(re.findall(r"` / `([a-z]+)` \|", text))  # "`uv run inv test` / `lint` |"
    defined = set(re.findall(r"^def ([a-z_]+)\(c\b", (ROOT / "tasks.py").read_text(), re.M))
    assert named and named <= {d.replace("_", "-") for d in defined}, named - defined
