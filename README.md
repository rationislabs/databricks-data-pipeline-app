# databricks-data-pipeline-app

European electricity on Databricks: the generation mix, renewable share and day-ahead prices
of Austria and its six neighbours, every 15 minutes since 2023. A Lakeflow Declarative
Pipeline refines the data from bronze to gold with data-quality expectations, an AI/BI
dashboard gives the overview, and a Gradio Databricks App answers "when is power greenest
and cheapest today?". One Asset Bundle deploys all of it. A Rationis Labs portfolio project.

```
GitHub Actions cron (every 6 h)            Databricks Free Edition (Asset Bundle)
  ingest ─ Energy-Charts v2 ─► JSON ─► UC volume  /Volumes/<catalog>/bronze/landing/{endpoint}/{area}/{start}_{end}.json
  (31 s between requests)                      │
  then: job energy-refresh                     ▼  pipeline "energy" (triggered, serverless)
                                          bronze  power_raw, price_raw         Auto Loader, every file version
                                          silver  power_15min, price_15min     typed, newest file wins, expectations
                                          gold    mix_hourly, mix_daily, price_vs_renewables, green_hours,
                                                  tomorrow_hours, freshness
                                               │                        │
                                     AI/BI dashboard            Gradio app (SQL warehouse)
                                     Mix · Prices · Compare     Explorer · Ask · Health
```

## Data

| Endpoint | Areas | Resolution |
|---|---|---|
| `/v2/public_power` — net generation per source, load, renewable share | AT, DE, CH, CZ, HU, SI, IT | 15 min (CH, SI: 60 min) |
| `/v2/price` — day-ahead price | AT, DE-LU, CH, CZ, HU, SI, IT-North | 15 min (CH: 60 min) |

Data: Energy-Charts (Fraunhofer ISE), CC BY 4.0; prices: Bundesnetzagentur | SMARD.de,
CC BY 4.0. Italy's price is the IT-North zone. The renewable share is Energy-Charts' own
`renewable_share_of_load`, the one definition used everywhere.

The ingest asks politely: User-Agent `RationisLabsEnergyLakehouse/1.0 (+https://github.com/rationislabs/databricks-data-pipeline-app)`,
31 seconds between requests to the same endpoint (the published limit is 2 per minute),
`Retry-After` honoured on HTTP 429, and at most one calendar month per request. The first
runs are the backfill since 2023-01-01 (≈ 650 requests, ≈ 3 hours over one or two runs);
after that each run fetches yesterday and today.

## Why it is built this way: Databricks Free Edition

- **Serverless only, with a daily compute quota.** Exceed it and compute is off for the rest
  of the day. The pipeline therefore runs *triggered* after each ingest, never continuously,
  and a failed run is simply caught up by the next one.
- **Outbound internet is limited to an unpublished list of trusted domains.** So Databricks
  never calls the API: GitHub Actions fetches the data and drops files into a Unity Catalog
  volume, where Auto Loader picks them up — the usual "external producer, lakehouse ingests
  incrementally" pattern.
- **Apps are private and run at most 24 hours after a start.** Every viewer needs a Databricks
  identity with CAN USE; there is no public URL. Start the app before a demo (below); the
  screenshots here show it.
- One SQL warehouse (2X-Small, "Serverless Starter Warehouse"), 5 concurrent job tasks,
  1 active pipeline per type, no commercial use.

## Data quality

Silver applies expectations (SQL in `pipeline/rules.py`, tested locally with the same strings):

| Rule | Action |
|---|---|
| timestamp present and on its 15- or 60-minute grid; known series, country, zone; value present | drop the row |
| generation ≥ −1 MW; shares 0–100 %; price −500…4000 €/MWh | keep, count a warning |

Nothing ever fails the pipeline: one bad value must not stop seven countries. The app's
Health tab shows, for the last completed run, rows checked per rule and whether the rule drops or
only warns, plus freshness per area and the last runs.

## Ask: the agent

The Ask tab answers questions like "I need 3 hours for the dishwasher tomorrow in Austria,
under 20 ct" with an agent: a Foundation Model endpoint in the workspace
(`databricks-meta-llama-3-3-70b-instruct` by default, `ENERGY_AGENT_MODEL` in `app/app.yaml`)
calls tools over `gold.tomorrow_hours` (yesterday to the day after tomorrow, per country and hour) and shows
"how I got this": every tool call and what it returned.

- Prices are the **wholesale** day-ahead price, in ct/kWh and €/MWh, not a household bill.
- The green part is Energy-Charts' renewable-share forecast (share of load), fetched once per
  run per country. Not every country has one for tomorrow; then the answer is price-only and
  says so. Tomorrow's prices arrive after the day-ahead auction: one ingest run is at 13:07 UTC.
  Germany and Switzerland publish tomorrow's forecast in the evening: another run is at 21:37 UTC.
- Three tools in `app/tools.py`: `best_window` (the cheapest or greenest block of N
  consecutive hours, with an optional price cap and time range), `compare_countries` and
  `day_hours`. The tools do the arithmetic and return few, rounded numbers; the model only copies
  them. When the data says no (prices not published yet, no forecast, a country not covered, no
  hours under the cap) a tool says so in words, and the system prompt (`app/prompt.md`) makes the
  answer say it too.
- Every question is traced to the MLflow experiment `energy-agent` in your user folder.
- Quality is measured, not felt: `uv run inv eval` asks every question of `evals/set.jsonl`
  over a frozen copy of `tomorrow_hours` (`evals/fixture/`, built from real responses of
  2026-12-14 by `python -m evals.build_fixture`), scores the answers with `evals/scorers.py`
  and logs the run to MLflow, so a changed prompt or model shows up as a number. The
  `energy-eval` job runs the same in the workspace.

The evaluation set has 34 questions, among them the failure cases: prices not published yet, no
forecast, a country not covered, no hours under a cap, off-topic. Each expected window comes from
the tools over the fixture, not from a model. Scorers (`evals/scorers.py`): `window_correct`,
`numbers_from_tools` (every number in the answer is in a tool result), `says_missing`,
`used_a_tool`, `finished`, and an LLM judge `honest_and_clear` (`databricks-gpt-oss-120b`, a
different model family from the default agent model).

Results on 2026-12-24 (passed / applicable; a scorer skips the rows it does not apply to):

| Model | Window | Numbers from tools | Says what is missing | Finished | Judge |
|---|---|---|---|---|---|
| `databricks-meta-llama-3-3-70b-instruct` (default) | 21/22 | 34/34 | 14/14 | 34/34 | 26/34 |
| `databricks-gpt-oss-120b` | 21/22 | 33/33 | 13/14 | 33/34 | 28/34 |

No clear winner, so the default stays. Most judge failures are answers that give a price without
saying "wholesale".

## Run it locally

Requirements: [uv](https://docs.astral.sh/uv/) and Java 17 or newer (for the local Spark tests).

```bash
uv sync
uv run inv test                       # offline: API fixtures, local Spark, fake warehouse
uv run inv ingest --since 2026-10-01  # fetch into data/ without Databricks
```

| Task | What it does |
|---|---|
| `uv run inv test` / `lint` | tests / ruff |
| `uv run inv ingest [--since D] [--no-local]` | fetch into `data/`, or (`--no-local`) upload and refresh for real |
| `uv run inv deploy` | `databricks bundle deploy` |
| `uv run inv app` | run the app locally against your workspace |
| `uv run inv requirements` | regenerate `app/requirements.txt` from `uv.lock` |
| `uv run inv eval [--model M] [--limit N] [--local]` | score the agent on the frozen fixture (the model runs in your workspace) |

Everything except `test`, `lint`, `requirements` and a local `ingest` talks to your workspace
and reads it from the environment: `DATABRICKS_HOST` plus `DATABRICKS_TOKEN` (or
`DATABRICKS_CLIENT_ID` and `DATABRICKS_CLIENT_SECRET`); `inv app` also needs
`DATABRICKS_WAREHOUSE_ID` (the warehouse's page: Connection details → HTTP path, the last part).

## One-time setup (free plans only)

1. Create a Databricks Free Edition account for Rationis Labs.
2. Create a service principal with an OAuth secret (Settings → Identity and access), or a
   personal access token if Free Edition does not offer service principals. A scoped token
   also needs the `mlflow` scope: the bundle creates the agent's experiment (without it, Deploy
   fails with "does not have required scopes: mlflow").
3. In the GitHub repo, in this order: an environment `prod` (Settings → Environments) limited
   to the `main` branch, holding the secrets `DATABRICKS_CLIENT_ID` and
   `DATABRICKS_CLIENT_SECRET`, or `DATABRICKS_TOKEN` (no repository-level copies: any branch
   could read those); then the variable `DATABRICKS_HOST` (the workspace URL). Optional
   variable `ENERGY_CATALOG` if the workspace catalog is not called `workspace` (Deploy writes
   it into the app's `app/app.yaml` too). Ingest and deploy stay off until
   `DATABRICKS_HOST` is set. Give `prod` no required reviewers or wait timer: the scheduled
   ingest and the `validate` check on every push to `main` use it too, and would wait.
4. Deploy: push to `main` (or run the Deploy workflow, or `uv run inv deploy`).
5. Let the app read gold (replace the principal with the app's service principal, shown on the
   app's page):

   ```sql
   GRANT USE CATALOG ON CATALOG workspace TO `<app service principal>`;
   GRANT USE SCHEMA, SELECT ON SCHEMA workspace.gold TO `<app service principal>`;
   ```

6. Run the Ingest workflow once by hand (or wait for the cron); it backfills since 2023 over
   one or two runs and refreshes the pipeline after each.
7. Before a demo: `databricks bundle run explorer` starts the app and deploys its current code
   (starting it from the UI alone can leave it without a deployment). Give viewers CAN USE
   and take the screenshots for this README.

## Known issues to fix

- An error that never goes away on an old date range would block that country on every run.
- Silver reprocesses all of bronze on every run; Databricks' incremental change feed
  (AUTO CDC) would avoid that.
- The bundle grants the app nothing, so the README's GRANT step is required.
- A failed refresh hides that run's error list.
- The Mix chart sums all countries until you pick one.
- Local runs against Databricks leave a temp copy of the data on disk.

Contact: [github.com/rationislabs](https://github.com/rationislabs)

This project was built with AI assistance.
