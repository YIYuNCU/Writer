"""Shared constants and data structures for the agent tool layer."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

DEFAULT_MAX_STEPS = 20
MAX_TOOL_OUTPUT_CHARS = 8000
MAX_SUBAGENT_STEPS = 8
MAX_CONSECUTIVE_ERRORS = 3

HEAD_CHARS = 5000
TAIL_CHARS = 2500


def ok_result(data: Any = None, summary: str = "") -> dict:
    return {
        "ok": True,
        "data": data,
        "error": "",
        "hint": "",
        "summary": summary,
    }


def err_result(error: str, hint: str = "", data: Any = None) -> dict:
    return {
        "ok": False,
        "data": data,
        "error": error,
        "hint": hint,
        "summary": "",
    }


@dataclass
class ToolContext:
    project_id: str
    session_id: str
    turn_id: str
    mode: str  # "plan" | "ask" | "auto"
    active_entry_id: str = ""
    reasoning_effort: str = ""
    read_tracker: dict[str, str] = field(default_factory=dict)
    read_scopes: dict[str, dict] = field(default_factory=dict)
    updated_entries: list[dict] = field(default_factory=list)
    subagent_runner: Callable | None = None
    audit_runner: Callable | None = None


def _merge_ranges(ranges: list) -> list[list[int]]:
    cleaned = []
    for raw in ranges or []:
        try:
            lo, hi = int(raw[0]), int(raw[1])
        except (TypeError, ValueError, IndexError):
            continue
        if lo > 0 and hi >= lo:
            cleaned.append([lo, hi])
    if not cleaned:
        return []
    cleaned.sort()
    merged = [cleaned[0]]
    for lo, hi in cleaned[1:]:
        last = merged[-1]
        if lo <= last[1] + 1:
            last[1] = max(last[1], hi)
        else:
            merged.append([lo, hi])
    return merged


def copy_read_scope(scope: dict | None) -> dict | None:
    if not isinstance(scope, dict):
        return None
    fields = {}
    for key, value in (scope.get("fields") or {}).items():
        if not isinstance(value, dict):
            continue
        fields[str(key)] = {
            "full": bool(value.get("full")),
            "ranges": [
                [int(a), int(b)]
                for a, b in (value.get("ranges") or [])
                if isinstance(a, (int, float)) and isinstance(b, (int, float))
            ],
            "total_lines": int(value.get("total_lines") or 0),
        }
    return {
        "fingerprint": str(scope.get("fingerprint") or ""),
        "meta": bool(scope.get("meta")),
        "timeline": bool(scope.get("timeline")),
        "event_line": bool(scope.get("event_line")),
        "fields": fields,
    }


def record_read(
    ctx: ToolContext,
    entry_id: str,
    fingerprint: str,
    *,
    field: str = "",
    start: int = 1,
    end: int = 0,
    total_lines: int = 0,
    full: bool = False,
    field_covered: bool = True,
    meta: bool = False,
    event_line: bool = False,
    timeline: bool = False,
) -> None:
    """Record exactly what was read for read-before-edit enforcement."""
    if not entry_id:
        return
    scope = copy_read_scope(ctx.read_scopes.get(entry_id))
    if scope is None or scope.get("fingerprint") != fingerprint:
        scope = {
            "fingerprint": fingerprint,
            "meta": False,
            "timeline": False,
            "event_line": False,
            "fields": {},
        }
    if meta:
        scope["meta"] = True
    if event_line:
        scope["event_line"] = True
    if timeline:
        scope["timeline"] = True
    if field:
        fields = scope.setdefault("fields", {})
        if full:
            fields[field] = {
                "full": True,
                "ranges": [],
                "total_lines": int(total_lines or 0),
            }
        elif field_covered and end >= start:
            existing = fields.get(field)
            if isinstance(existing, dict) and existing.get("full"):
                pass
            else:
                ranges = (
                    list(existing.get("ranges") or [])
                    if isinstance(existing, dict)
                    else []
                )
                ranges.append([int(start), int(end)])
                fields[field] = {
                    "full": False,
                    "ranges": _merge_ranges(ranges),
                    "total_lines": int(total_lines or 0),
                }
    ctx.read_scopes[entry_id] = scope
    ctx.read_tracker[entry_id] = fingerprint


def current_read_scope(
    ctx: ToolContext, entry_id: str, fingerprint: str
) -> tuple[dict | None, bool]:
    """Return (scope, valid). A legacy tracker without a scope is treated as full read."""
    if ctx.read_tracker.get(entry_id) != fingerprint:
        return None, False
    scope = ctx.read_scopes.get(entry_id)
    if not isinstance(scope, dict):
        return None, True
    if scope.get("fingerprint") != fingerprint:
        return None, False
    return copy_read_scope(scope), True


def is_read(ctx: ToolContext, entry) -> bool:
    _scope, ok = current_read_scope(ctx, entry.id, entry.fingerprint)
    return ok


def is_meta_read(ctx: ToolContext, entry) -> bool:
    scope, ok = current_read_scope(ctx, entry.id, entry.fingerprint)
    if not ok:
        return False
    if scope is None:
        return True
    return bool(scope.get("meta"))


def is_timeline_read(ctx: ToolContext, entry) -> bool:
    scope, ok = current_read_scope(ctx, entry.id, entry.fingerprint)
    if not ok:
        return False
    if scope is None:
        return True
    return bool(scope.get("timeline") or scope.get("meta"))


def is_event_line_read(ctx: ToolContext, entry) -> bool:
    scope, ok = current_read_scope(ctx, entry.id, entry.fingerprint)
    if not ok:
        return False
    if scope is None:
        return True
    return bool(scope.get("event_line"))


def is_field_read(
    ctx: ToolContext,
    entry,
    field: str,
    *,
    ranges: list[tuple[int, int]] | None = None,
    require_full: bool = False,
) -> bool:
    scope, ok = current_read_scope(ctx, entry.id, entry.fingerprint)
    if not ok:
        return False
    if scope is None:
        return True
    fs = (scope.get("fields") or {}).get(field)
    if not isinstance(fs, dict):
        return False
    if require_full:
        return bool(fs.get("full"))
    if fs.get("full"):
        return True
    if not ranges:
        return bool(fs.get("ranges"))
    spans = _merge_ranges(fs.get("ranges") or [])
    return all(
        any(span[0] <= lo and hi <= span[1] for span in spans)
        for lo, hi in ranges
    )


def preserve_read_after_write(
    ctx: ToolContext,
    entry_id: str,
    old_fingerprint: str,
    new_fingerprint: str,
    *,
    updated_field: str = "",
    full_after: bool | None = None,
    clear_updated_field: bool = False,
    total_lines: int | None = None,
    append_field: bool = False,
    append_keep_lines: int | None = None,
    set_meta: bool | None = None,
    set_event_line: bool | None = None,
    set_timeline: bool | None = None,
    create: bool = False,
) -> None:
    """Carry read coverage across a successful write at a new fingerprint."""
    matched = ctx.read_tracker.get(entry_id) == old_fingerprint
    base = (
        copy_read_scope(ctx.read_scopes.get(entry_id))
        if matched
        else None
    )
    if base is None or base.get("fingerprint") != old_fingerprint:
        if not create and not matched:
            return
        base = {
            "fingerprint": new_fingerprint,
            "meta": False,
            "timeline": False,
            "event_line": False,
            "fields": {},
        }
    base["fingerprint"] = new_fingerprint
    if set_meta is not None:
        base["meta"] = bool(set_meta)
    if set_event_line is not None:
        base["event_line"] = bool(set_event_line)
    if set_timeline is not None:
        base["timeline"] = bool(set_timeline)
    if updated_field:
        fields = base.setdefault("fields", {})
        if full_after is True:
            fields[updated_field] = {
                "full": True,
                "ranges": [],
                "total_lines": int(total_lines or 0),
            }
        elif clear_updated_field:
            fields.pop(updated_field, None)
        elif append_field:
            existing = fields.get(updated_field)
            if isinstance(existing, dict):
                keep = int(
                    append_keep_lines
                    if append_keep_lines is not None
                    else (total_lines or 0)
                )
                new_total = int(
                    total_lines
                    if total_lines is not None
                    else (existing.get("total_lines") or keep)
                )
                if existing.get("full"):
                    # The field was read in full before appending; old lines stay
                    # covered, but newly appended lines still require a fresh read.
                    existing = {
                        "full": False,
                        "ranges": [[1, keep]] if keep > 0 else [],
                        "total_lines": new_total,
                    }
                else:
                    clipped = []
                    if keep > 0:
                        for lo, hi in _merge_ranges(existing.get("ranges") or []):
                            if lo <= keep:
                                clipped.append([lo, min(hi, keep)])
                    existing["ranges"] = _merge_ranges(clipped)
                    existing["total_lines"] = new_total
                fields[updated_field] = existing
        elif isinstance(fields.get(updated_field), dict) and total_lines is not None:
            fields[updated_field]["total_lines"] = int(total_lines)
    ctx.read_scopes[entry_id] = base
    ctx.read_tracker[entry_id] = new_fingerprint


def load_read_state(meta: dict | None, ctx: ToolContext) -> None:
    if not isinstance(meta, dict):
        return
    tracker = meta.get("read_tracker")
    if isinstance(tracker, dict):
        ctx.read_tracker = {str(k): str(v) for k, v in tracker.items() if v}
    scopes = meta.get("read_scopes")
    if isinstance(scopes, dict):
        ctx.read_scopes = {
            str(k): copy_read_scope(v)
            for k, v in scopes.items()
            if isinstance(v, dict)
        }


def save_read_state(meta: dict, ctx: ToolContext) -> None:
    meta["read_tracker"] = dict(ctx.read_tracker)
    meta["read_scopes"] = {
        str(k): copy_read_scope(scope)
        for k, scope in (ctx.read_scopes or {}).items()
        if k in ctx.read_tracker and isinstance(scope, dict)
    }


def truncate_tool_output(text: str, limit: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    """Clip overly long tool output, keeping the head and tail."""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    if limit <= 0 or len(text) <= limit:
        return text
    head_len = min(HEAD_CHARS, limit * 5 // 8)
    tail_len = min(TAIL_CHARS, limit // 3)
    if head_len + tail_len >= len(text):
        return text
    omitted = len(text) - head_len - tail_len
    return (
        text[:head_len]
        + f"\n...[已省略 {omitted} 字符]...\n"
        + (text[-tail_len:] if tail_len else "")
    )
