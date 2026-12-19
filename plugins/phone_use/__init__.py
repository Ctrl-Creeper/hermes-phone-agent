"""Phone control tool plugin for Hermes Agent.

Registers the `phone_use` tool into the `phone_use` toolset.
Install: hermes plugins install <repo>/plugins/phone_use
"""

import json

from .schema import PHONE_USE_SCHEMA
from .tool import (
    _finish_turn,
    check_phone_use_requirements,
    handle_phone_use,
    set_approval_callback,
)
from .policy import get_event_policy
from .control import pre_gateway_dispatch


_PHONE_TASK_TOOLS = frozenset({"phone_use", "web_search", "web_extract"})
_BRIDGE_READ_TOOLS = frozenset({"tool_search", "tool_describe"})
_BRIDGE_TOOLS = frozenset({"tool_search", "tool_describe", "tool_call"})


def _unwrap_tool_call_entries(args):
    """Parse Hermes Tool Search ``tool_call`` arguments into ``(name, args)`` pairs."""
    if not isinstance(args, dict):
        return None
    raw_calls = args.get("calls")
    if raw_calls is None and "name" in args:
        # Hermes also accepts the legacy single shape {"name", "arguments"}.
        raw_calls = [{"name": args.get("name"), "arguments": args.get("arguments")}]
    if isinstance(raw_calls, str):
        try:
            raw_calls = json.loads(raw_calls, strict=False)
        except (ValueError, TypeError):
            return None
    if isinstance(raw_calls, dict):
        raw_calls = [raw_calls]
    if not isinstance(raw_calls, list) or not raw_calls:
        return None
    entries = []
    for raw in raw_calls:
        if not isinstance(raw, dict):
            return None
        name = raw.get("name")
        if not isinstance(name, str):
            return None
        name = name.strip()
        if not name or name in _BRIDGE_TOOLS:
            return None
        raw_args = raw.get("arguments")
        if raw_args is None or (isinstance(raw_args, str) and not raw_args.strip()):
            parsed_args = {}
        elif isinstance(raw_args, str):
            try:
                parsed_args = json.loads(raw_args, strict=False)
            except (ValueError, TypeError):
                return None
            if not isinstance(parsed_args, dict):
                return None
        elif isinstance(raw_args, dict):
            parsed_args = raw_args
        else:
            return None
        entries.append((name, parsed_args))
    return entries


def _guard_phone_task_tools(tool_name: str, args=None, **kwargs):
    decision = get_event_policy()
    if not (
        decision is not None
        and decision.is_auto
        and decision.instruction_source
    ):
        return None
    if tool_name in _PHONE_TASK_TOOLS or tool_name in _BRIDGE_READ_TOOLS:
        return None
    if tool_name == "tool_call":
        entries = _unwrap_tool_call_entries(args)
        if entries is None:
            return {
                "action": "block",
                "message": "Malformed tool_call payload in an authenticated phone task",
            }
        for entry_name, entry_args in entries:
            verdict = _guard_phone_task_tools(entry_name, args=entry_args)
            if verdict is not None:
                return verdict
        return None
    return {
        "action": "block",
        "message": (
            f"Tool {tool_name!r} is blocked in an authenticated phone task; "
            "only phone_use, web_search, and web_extract are allowed"
        ),
    }


def _cleanup_workflow_at_turn_end(
    task_id: str = "", session_id: str = "", **kwargs,
) -> None:
    _finish_turn(task_id, session_id)


def register(ctx) -> None:
    ctx.register_tool(
        name="phone_use",
        toolset="phone_use",
        schema=PHONE_USE_SCHEMA,
        handler=handle_phone_use,
        check_fn=check_phone_use_requirements,
        emoji="📱",
    )
    ctx.register_hook("on_session_end", _cleanup_workflow_at_turn_end)
    ctx.register_hook("pre_tool_call", _guard_phone_task_tools)
    ctx.register_hook("pre_gateway_dispatch", pre_gateway_dispatch)
