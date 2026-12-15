"""One ingest run: first a renewable-share forecast snapshot per country, then every
(endpoint, area) from its cursor through today (prices through tomorrow), one file per
range, the cursor saved after every file, then the pipeline started. A failed range stops
that area for this run (no gap past it); the time budget leaves the rest for the next run.
A missing forecast is a warning: not every country has one."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from databricks.sdk.errors import DatabricksError

from pipeline.model import COUNTRIES, ZONE_OF

from . import cursor as cur
from .energy_charts import FetchError

STATE = "_state/cursor.json"
DEPRECATED = "ren_share_forecast v1 is deprecated: check whether v2 answers again"
KEYS = [k for c in COUNTRIES for k in (("power", c), ("price", ZONE_OF[c]))]


@dataclass
class Summary:
    files: int = 0
    errors: list[str] = field(default_factory=list)
    skipped: int = 0  # ranges and forecasts left for the next run
    warnings: list[str] = field(default_factory=list)


def forecast_path(country: str, now: datetime) -> str:
    return f"forecast/{country}/{now:%Y-%m-%dT%H%MZ}.json"


def path(endpoint: str, area: str, start: date, end: date) -> str:
    return f"{endpoint}/{area}/{start.isoformat()}_{end.isoformat()}.json"


def run(
    store,
    api,
    *,
    today: date,
    now: datetime,
    since: date | None = None,
    budget_s: float,
    clock=time.monotonic,
    refresh: Callable[[], None] | None = None,
) -> Summary:
    cursor = cur.load(store.get(STATE))
    tomorrow = today + timedelta(days=1)
    queues = {
        k: cur.ranges(cursor.get("/".join(k)), today, since, tomorrow if k[0] == "price" else today)
        for k in KEYS
    }
    depth = max((len(q) for q in queues.values()), default=0)
    order = [(k, queues[k][i]) for i in range(depth) for k in KEYS if i < len(queues[k])]

    summary = Summary()
    failed: set[tuple[str, str]] = set()
    started = clock()
    for country in COUNTRIES:
        if clock() - started > budget_s:
            summary.skipped += 1
            continue
        try:
            body = api.forecast(country)
        except FetchError as e:
            summary.warnings.append(str(e))
            continue
        if json.loads(body).get("deprecated") and DEPRECATED not in summary.warnings:
            summary.warnings.append(DEPRECATED)
        try:
            store.put(forecast_path(country, now), body)
        except DatabricksError as e:
            summary.errors.append(f"forecast {country}: store: {e}")
            continue
        summary.files += 1
    for (endpoint, area), (start, end) in order:
        if (endpoint, area) in failed or clock() - started > budget_s:
            summary.skipped += 1
            continue
        try:
            body = api.fetch(endpoint, area, start, end)
        except FetchError as e:
            if start > today:  # only tomorrow, not auctioned yet: HTTP 404 "no content available"
                summary.warnings.append(str(e))
                continue
            summary.errors.append(str(e))
            failed.add((endpoint, area))
            continue
        try:
            store.put(path(endpoint, area, start, end), body)
        except DatabricksError as e:  # a volume hiccup costs this file, not the files after it
            summary.errors.append(f"{endpoint} {area} {start}..{end}: store: {e}")
            failed.add((endpoint, area))
            continue
        cur.advance(cursor, f"{endpoint}/{area}", start, end, today)
        summary.files += 1
        try:
            store.put(STATE, cur.dump(cursor))
        except DatabricksError as e:  # the next cursor write catches up; carry on
            summary.errors.append(f"cursor: store: {e}")
    if refresh is not None and summary.files:
        refresh()
    return summary
