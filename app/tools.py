"""The agent's tools (brief U1): one function per schema in TOOLS, called as fn(q, **args) with q
from app/queries.py (or the eval fixture). Each tool does the arithmetic itself and returns few,
rounded numbers, so the model only has to copy them. A ToolError message is what the model reads
when the data says no.
"""

from __future__ import annotations

from datetime import date

from agent import ToolError
from views import COUNTRIES

BY = ("cheap", "green")
_DAY = {"type": "string", "description": "Local date, YYYY-MM-DD."}
_COUNTRY = {
    "type": "string",
    "description": "Country code: " + ", ".join(f"{c} ({n})" for c, n in COUNTRIES.items()) + ".",
}
_HOURS = {"type": "integer", "description": "How many consecutive hours (1-24). Default 1."}
SHARE = (
    "renewable_share is forecast renewable generation as a percent of the country's load: above "
    "100 means renewables produce more than the country uses."
)
_BY = {
    "type": "string",
    "enum": list(BY),
    "description": "cheap: lowest average wholesale price. green: highest forecast "
    "renewable share. Default cheap.",
}


def _fn(name: str, description: str, properties: dict, required: list[str]) -> dict:
    parameters = {"type": "object", "properties": properties, "required": required}
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": parameters},
    }


TOOLS = [
    _fn(
        "best_window",
        "The best block of consecutive hours in one country on one day: the cheapest or the "
        "greenest, optionally only hours at or under a price cap and inside a time range. "
        "Returns start and end time, the averages and each hour. Use it for any 'when should "
        "I run X' question. " + SHARE,
        {
            "country": _COUNTRY,
            "day": _DAY,
            "hours": _HOURS,
            "by": _BY,
            "max_ct_kwh": {
                "type": "number",
                "description": "Only hours whose wholesale price is at or under this, ct/kWh.",
            },
            "start_after": {
                "type": "integer",
                "description": "Earliest start, local hour 0-23 (e.g. 18 for 'after 6 pm').",
            },
            "end_by": {
                "type": "integer",
                "description": "Latest end, local hour 1-24 (e.g. 7 for 'done by 7 am').",
            },
        },
        ["country", "day"],
    ),
    _fn(
        "compare_countries",
        "The best window (as best_window, no cap or time range) in several countries on one "
        "day, best first. A country without data comes last with an error.",
        {
            "countries": {"type": "array", "items": _COUNTRY},
            "day": _DAY,
            "hours": _HOURS,
            "by": _BY,
        },
        ["countries", "day"],
    ),
    _fn(
        "day_hours",
        "Every hour of one day in one country: wholesale price (ct/kWh) and forecast renewable "
        "share (%). Only for questions about the whole day; for 'when' questions use best_window. "
        + SHARE,
        {"country": _COUNTRY, "day": _DAY},
        ["country", "day"],
    ),
]


def _country(country: str) -> str:
    c = str(country).strip().lower()
    names = {n.lower(): code for code, n in COUNTRIES.items()}
    c = names.get(c, c)
    if c not in COUNTRIES:
        covered = ", ".join(f"{code} ({n})" for code, n in COUNTRIES.items())
        raise ToolError(f"no data for {country}: covered countries are {covered}")
    return c


def _rows(q, country: str, day: str):
    c = _country(country)
    try:
        d = date.fromisoformat(str(day))
    except ValueError:
        raise ToolError(f"day must be YYYY-MM-DD, not {day!r}") from None
    rows = q.hours(c, d)
    if rows.empty:
        raise ToolError(f"no data for {COUNTRIES[c]} on {d}")
    return c, d, rows


def _int(name: str, v, lo: int, hi: int) -> int:
    """Models send 3, 3.0 or "3": all mean 3."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        f = 0.5
    if not f.is_integer() or not lo <= f <= hi:
        raise ToolError(f"{name} must be a whole number from {lo} to {hi}, not {v!r}")
    return int(f)


def _num(x, digits: int):
    return None if x is None or x != x else round(float(x), digits)  # x != x: NaN


def _hour(h: int) -> str:
    return f"{int(h):02d}:00"


def _hour_rows(rows) -> list[dict]:
    return [
        {
            "hour": _hour(r.local_hour),
            "ct_kwh": _num(r.ct_kwh, 2),
            "renewable_share": _num(r.renewable_share, 1),
        }
        for r in rows.itertuples()
    ]


def day_hours(q, country: str, day: str) -> dict:
    c, d, rows = _rows(q, country, day)
    return {
        "country": COUNTRIES[c],
        "day": d,
        "prices_published": bool(rows["prices_published"].all()),
        "forecast_available": bool(rows["forecast_available"].all()),
        "hours": _hour_rows(rows),
    }


def best_window(
    q,
    country: str,
    day: str,
    hours: int = 1,
    by: str = "cheap",
    max_ct_kwh: float | None = None,
    start_after: int | None = None,
    end_by: int | None = None,
) -> dict:
    if by not in BY:
        raise ToolError(f"by must be one of {', '.join(BY)}, not {by!r}")
    hours = _int("hours", hours, 1, 24)
    start_after = None if start_after is None else _int("start_after", start_after, 0, 23)
    end_by = None if end_by is None else _int("end_by", end_by, 1, 24)
    if max_ct_kwh is not None:
        try:
            max_ct_kwh = float(max_ct_kwh)
        except (TypeError, ValueError):
            raise ToolError(f"max_ct_kwh must be a number, not {max_ct_kwh!r}") from None
    c, d, rows = _rows(q, country, day)
    name = COUNTRIES[c]
    prices = bool(rows["prices_published"].all())
    forecast = bool(rows["forecast_available"].all())
    if (by == "cheap" or max_ct_kwh is not None) and not prices:
        raise ToolError(
            f"prices for {name} on {d} are not published yet: the day-ahead auction "
            "publishes them around 12:00 CET the day before"
        )
    if by == "green" and not forecast:
        raise ToolError(f"no renewable-share forecast for {name} on {d}")

    lo = start_after if start_after is not None else 0
    hi = end_by if end_by is not None else 24
    candidates = []
    for i in range(len(rows) - hours + 1):
        w = rows.iloc[i : i + hours]
        first, last = int(w["local_hour"].iloc[0]), int(w["local_hour"].iloc[-1])
        if first < lo or last + 1 > hi:
            continue
        if max_ct_kwh is not None and (w["ct_kwh"] > max_ct_kwh).any():
            continue
        score = w["ct_kwh"].mean() if by == "cheap" else -w["renewable_share"].mean()
        candidates.append((score, i))
    if not candidates:
        why = [f"no window of {hours} consecutive hours in {name} on {d}"]
        if max_ct_kwh is not None:
            why.append(f"with every hour at or under {max_ct_kwh} ct/kWh")
            why.append(f"(the cheapest hour costs {_num(rows['ct_kwh'].min(), 2)} ct/kWh)")
        if start_after is not None or end_by is not None:
            why.append(f"between {_hour(lo)} and {_hour(hi)}")
        raise ToolError(" ".join(why))

    _, i = min(candidates)
    w = rows.iloc[i : i + hours]
    out = {
        "country": name,
        "day": d,
        "by": by,
        "start": _hour(w["local_hour"].iloc[0]),
        "end": _hour(w["local_hour"].iloc[-1] + 1),
        "avg_ct_kwh": _num(w["ct_kwh"].mean(), 2) if prices else None,
        "avg_renewable_share": _num(w["renewable_share"].mean(), 1) if forecast else None,
        "hours": _hour_rows(w),
    }
    if not forecast:
        out["note"] = f"no renewable-share forecast for {name} on {d}"
    if not prices:
        out["note"] = f"prices for {name} on {d} are not published yet"
    return out


def compare_countries(q, countries: list[str], day: str, hours: int = 1, by: str = "cheap"):
    results = []
    for country in countries:
        try:
            results.append(best_window(q, country, day, hours=hours, by=by))
        except ToolError as e:
            results.append({"country": str(country), "error": str(e)})

    def rank(r):
        if "error" in r:
            return (1, 0.0)
        return (0, r["avg_ct_kwh"] if by == "cheap" else -r["avg_renewable_share"])

    return sorted(results, key=rank)
