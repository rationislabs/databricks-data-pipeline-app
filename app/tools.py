"""The agent's tools: written by the user (see the brief in the plan, U1).

Contract (app/agent.py): TOOLS holds OpenAI-format schemas; each tool is a function of the same
name in this module, called as fn(q, **args), where q.hours(country, day) gives the rows of
gold.tomorrow_hours. Raise agent.ToolError("...") when the data says no.
"""

TOOLS: list[dict] = []
