"""A scripted stand-in for the model endpoint, and example tools that exist only to exercise
the agent loop. The real tools are the user's, in app/tools.py."""

from __future__ import annotations

import json
from types import SimpleNamespace


def reply(text=None, calls=()):
    """One model turn: an answer, or tool calls given as (name, arguments) pairs. A str
    argument is sent as is (to fake broken JSON); anything else is JSON-encoded."""
    tool_calls = [
        SimpleNamespace(
            id=f"call_{i}",
            type="function",
            function=SimpleNamespace(
                name=name, arguments=args if isinstance(args, str) else json.dumps(args)
            ),
        )
        for i, (name, args) in enumerate(calls)
    ]
    message = SimpleNamespace(role="assistant", content=text, tool_calls=tool_calls or None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class FakeModel:
    def __init__(self, script, clock=None, cost=0.0):
        self.script, self.calls, self.clock, self.cost = list(script), [], clock, cost
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        if self.clock is not None:
            self.clock.sleep(self.cost)
        nxt = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class example_tools:  # noqa: N801 — stands in for a module
    TOOLS = [
        {
            "type": "function",
            "function": {
                "name": "cheapest_hour",
                "description": "The cheapest hour of a day in one country.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "country": {"type": "string"},
                        "day": {"type": "string", "description": "YYYY-MM-DD"},
                    },
                    "required": ["country", "day"],
                },
            },
        }
    ]

    @staticmethod
    def cheapest_hour(q, country, day):
        from datetime import date

        from agent import ToolError

        rows = q.hours(country, date.fromisoformat(day))
        if rows.empty or not rows["prices_published"].any():
            raise ToolError(f"no prices for {country} on {day}")
        best = rows.sort_values("rank_cheap").iloc[0]
        return {"local_hour": best["local_hour"], "ct_kwh": best["ct_kwh"]}
