"""Runs Gemini tool calls. Each tool in agent_config.json["tools"] names a
handler here plus its sheet tab, column order and whether it ends the call."""
import json
from datetime import datetime, timedelta, timezone

from agent import config, integrations

TZ = timezone(timedelta(minutes=int(config.AGENT.get("utc_offset_minutes", 330))))


def _cell(value) -> str:
    """Sheet cells are text: lists and objects (an interview's questions) as JSON."""
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def save_record(tool_name: str, spec: dict, call, args: dict) -> dict:
    """Append the tool's arguments as one sheet row, in the configured column order."""
    columns = spec.get("columns") or sorted(args)
    header = ["Timestamp", "Call", "Name", "Email", "Phone"] + columns
    row = [datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"), call.sid, call.name, call.email, call.phone]
    values = [_cell(args.get(c, "")) for c in columns]
    if spec.get("needs_review_consent") and not getattr(call, "allow_review", False):
        # Content stays out of the Sheet unless the user let the team read it.
        values = ["(not shared)" if v.strip() else "" for v in values]
    row += values
    integrations.append_row(spec.get("sheet_tab", tool_name), header, row)
    return {"success": True}


HANDLERS = {"save_record": save_record}


def spec_for(name: str) -> dict:
    return config.AGENT.get("tools", {}).get(name, {})


def ends_call(name: str) -> bool:
    return bool(spec_for(name).get("ends_call"))


def run(name: str, args: dict, call, already_done: set) -> dict:
    """Execute a tool call. Repeated calls of a call-ending tool return success
    without writing again — the model sometimes retries, and a duplicate row is
    worse than a skipped one."""
    spec = spec_for(name)
    handler = HANDLERS.get(spec.get("handler", ""))
    if handler is None:
        return {"success": False, "error": f"unknown tool {name}"}
    if spec.get("ends_call") and name in already_done:
        return {"success": True, "note": "already saved"}
    result = handler(name, spec, call, args)
    if result.get("success"):
        already_done.add(name)
    return result
