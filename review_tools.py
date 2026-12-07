"""Read-only evidence tools for a single, server-owned strategy review."""
import json

from langfuse_trace import observe


# Each tool is bound to one role and one snapshot. The model supplies no lookup keys.
ROLE_TOOLS = {
    "Daily Analyst": ("read_daily_bar", "Read the last completed daily bar and its DR1 evidence.", ("daily",)),
    "Weekly Analyst": ("read_weekly_bar", "Read the last completed weekly bar and its DR1 evidence.", ("weekly",)),
    "Strategy Reviewer": ("inspect_strategy_decision", "Read both bars, the replay decision and the analysts' findings.",
                          ("daily", "weekly", "decision", "analysts")),
    "Single Analyst": ("inspect_replay", "Read both bars and the replay decision.", ("daily", "weekly", "decision")),
}


def tool_schema(role):
    name, description, _ = ROLE_TOOLS[role]
    return dict(type="function", name=name, description=description, strict=True,
                parameters=dict(type="object", properties={}, required=[], additionalProperties=False))


def call_tool(role, call, source, *, caller_id=None):
    """Return only this role's local evidence after validating its tool request."""
    name, _, keys = ROLE_TOOLS[role]
    with observe("Validate tool request", "chain"):
        if (call["name"] != name or not isinstance(call["call_id"], str)
                or not call["call_id"] or json.loads(call["arguments"]) != {}):
            raise ValueError("Invalid evidence tool call")
    with observe(name, "tool", caller_id=caller_id):
        scoped = {key: source[key] for key in keys}
        return dict(type="function_call_output", call_id=call["call_id"],
                    output=json.dumps(scoped, allow_nan=False, separators=(",", ":")))
