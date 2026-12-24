"""Core agent loop, subagent runners, and approval resume helpers."""

import asyncio
import inspect
import json
import time

from fastapi import HTTPException
from sqlalchemy import func, select, text

from ..db import (
    AgentApproval,
    AgentMessage,
    AgentSession,
    Entry,
    Memory,
    Profile,
    Project,
    Usage,
    fields,
    now,
    rows,
    snapshot,
    uid,
    write,
)
from ..jsonutil import extract_json
from ..proofread import enrich_issues
from ..providers import Provider, normalize_reasoning_effort
from ..textutil import estimate_tokens
from ..timeline import ledger_for_prompt
from .compact import (
    compact_session,
    compute_fold_watermark,
    estimate_turn_tokens,
    prepare_provider_messages,
)
from .prompts import (
    build_system_blocks,
    build_turn_context_note,
    subagent_system_blocks,
)
from .tools import DEFAULT_REGISTRY, ToolRegistry
from .types import (
    DEFAULT_MAX_STEPS,
    MAX_CONSECUTIVE_ERRORS,
    MAX_SUBAGENT_STEPS,
    ToolContext,
    copy_read_scope,
    err_result,
    load_read_state,
    ok_result,
    save_read_state,
    truncate_tool_output,
)

SUBAGENT_TOOLS = {
    "researcher": {
        "list_entries",
        "read_entry",
        "search_book",
        "read_timeline",
        "web_search",
    },
    "critic": {
        "read_entry",
        "read_timeline",
        "search_book",
        "lint_chapter",
    },
}


async def _call_emit(emit, event: dict) -> None:
    if emit is None:
        return
    result = emit(event)
    if inspect.isawaitable(result):
        await result


def _stream_turn_iter(
    provider,
    system_blocks: list[dict],
    messages: list[dict],
    tools: list[dict],
    *,
    tool_choice: str = "auto",
    reasoning_effort: str = "",
):
    effort = normalize_reasoning_effort(reasoning_effort)
    fn = provider.stream_turn
    if effort:
        try:
            params = inspect.signature(fn).parameters
            accepts_effort = "reasoning_effort" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts_effort = False
        if accepts_effort:
            return fn(
                system_blocks,
                messages,
                tools,
                tool_choice=tool_choice,
                reasoning_effort=effort,
            )
    return fn(system_blocks, messages, tools, tool_choice=tool_choice)


def _model_name(provider) -> str:
    model = getattr(provider, "model", "")
    if model:
        return str(model)
    settings = getattr(provider, "s", None)
    if isinstance(settings, dict):
        return str(settings.get("model") or "")
    return ""


DEFAULT_COMPACT_RATIO = 0.80
MIN_CONTEXT_LIMIT = 1024
MAX_CONTEXT_LIMIT = 2_000_000


def normalize_context_limit(value) -> int:
    """Return a valid custom context limit (>= 1024) or 0 for model default."""
    if value is None or value == "":
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    if parsed <= 0:
        return 0
    return max(MIN_CONTEXT_LIMIT, min(MAX_CONTEXT_LIMIT, parsed))


def normalize_compact_ratio(value) -> float:
    """Return a bounded auto-compaction ratio (defaults to 80%)."""
    if value is None or value == "":
        return DEFAULT_COMPACT_RATIO
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return DEFAULT_COMPACT_RATIO
    if parsed <= 0:
        return DEFAULT_COMPACT_RATIO
    return max(0.5, min(0.95, round(parsed, 4)))


def _context_limit(provider, meta: dict | None = None) -> int:
    override = normalize_context_limit(
        (meta or {}).get("context_limit") if isinstance(meta, dict) else 0
    )
    if override >= MIN_CONTEXT_LIMIT:
        return override
    settings = getattr(provider, "s", None)
    if isinstance(settings, dict):
        try:
            return int(settings.get("context") or 32768)
        except (TypeError, ValueError):
            return 32768
    settings = getattr(provider, "settings", None)
    if isinstance(settings, dict):
        try:
            return int(settings.get("context") or 32768)
        except (TypeError, ValueError):
            return 32768
    try:
        return int(getattr(provider, "context", 32768) or 32768)
    except (TypeError, ValueError):
        return 32768


def _nonneg_int(value, default: int = 0) -> int:
    try:
        parsed = int(value)
        return parsed if parsed >= 0 else default
    except (TypeError, ValueError):
        return default


def build_stats_snapshot(
    raw: dict | None = None,
    *,
    context_tokens: int | None = None,
    context_limit: int | None = None,
    compact_ratio: float | None = None,
) -> dict:
    """Build normalized Agent session metrics (context, cache hit, output rate)."""
    base = dict(raw or {})
    limit = _nonneg_int(
        context_limit if context_limit is not None else base.get("context_limit"),
        32768,
    )
    if limit <= 0:
        limit = 32768
    ratio = normalize_compact_ratio(
        compact_ratio if compact_ratio is not None else base.get("compact_ratio")
    )
    compact_threshold = int(limit * ratio)
    ctx_tokens = _nonneg_int(
        context_tokens if context_tokens is not None else base.get("context_tokens"),
        0,
    )
    input_tokens = _nonneg_int(base.get("input_tokens"), 0)
    output_tokens = _nonneg_int(base.get("output_tokens"), 0)
    cache_read_tokens = _nonneg_int(base.get("cache_read_tokens"), 0)
    cache_write_tokens = _nonneg_int(base.get("cache_write_tokens"), 0)
    elapsed_ms = _nonneg_int(base.get("elapsed_ms"), 0)
    last_input = _nonneg_int(base.get("last_input_tokens"), 0)
    last_output = _nonneg_int(base.get("last_output_tokens"), 0)
    last_cache_read = _nonneg_int(base.get("last_cache_read_tokens"), 0)
    last_elapsed = _nonneg_int(base.get("last_elapsed_ms"), 0)
    last_seq = base.get("last_seq")

    context_ratio = round((ctx_tokens * 100.0) / limit, 1) if limit else 0.0
    cache_hit_rate = (
        round((cache_read_tokens * 100.0) / input_tokens, 1)
        if input_tokens > 0
        else None
    )
    last_cache_hit_rate = (
        round((last_cache_read * 100.0) / last_input, 1)
        if last_input > 0
        else None
    )
    output_rate = (
        round((last_output * 1000.0) / last_elapsed, 1)
        if last_output > 0 and last_elapsed > 0
        else None
    )
    avg_output_rate = (
        round((output_tokens * 1000.0) / elapsed_ms, 1)
        if output_tokens > 0 and elapsed_ms > 0
        else None
    )
    total_io = input_tokens + output_tokens
    output_ratio = (
        round((output_tokens * 100.0) / total_io, 1) if total_io > 0 else None
    )
    return {
        "context_tokens": ctx_tokens,
        "context_limit": limit,
        "context_ratio": context_ratio,
        "compact_ratio": ratio,
        "compact_threshold": compact_threshold,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "cache_hit_rate": cache_hit_rate,
        "last_input_tokens": last_input,
        "last_output_tokens": last_output,
        "last_cache_read_tokens": last_cache_read,
        "last_cache_hit_rate": last_cache_hit_rate,
        "elapsed_ms": elapsed_ms,
        "last_elapsed_ms": last_elapsed,
        "output_rate": output_rate,
        "avg_output_rate": avg_output_rate,
        "output_ratio": output_ratio,
        "last_seq": last_seq,
    }


async def compute_session_stats(
    db,
    session: AgentSession,
    messages: list[AgentMessage] | None = None,
    *,
    registry: ToolRegistry | None = None,
) -> dict:
    """Compute live context length + persisted cache/output stats for a session."""
    session_meta = session.meta if isinstance(session.meta, dict) else {}
    saved = dict(session_meta.get("stats") or {})
    project = await db.get(Project, session.project_id)
    context_limit = _nonneg_int(saved.get("context_limit"), 32768) or 32768
    if project is not None:
        info = project.info or {}
        routes = info.get("routes") or {}
        profile_id = (
            session.profile_id
            or routes.get("chat")
            or info.get("default")
            or ""
        )
        if profile_id:
            profile = await db.get(Profile, profile_id)
            if profile is not None:
                context_limit = _nonneg_int(
                    (profile.settings or {}).get("context"), context_limit
                ) or 32768
    override_limit = normalize_context_limit(session_meta.get("context_limit"))
    if override_limit >= MIN_CONTEXT_LIMIT:
        context_limit = override_limit
    compact_ratio = normalize_compact_ratio(session_meta.get("compact_ratio"))

    if messages is None:
        messages = list(
            await db.scalars(
                select(AgentMessage)
                .where(AgentMessage.session_id == session.id)
                .order_by(
                    AgentMessage.seq,
                    AgentMessage.created,
                    text("rowid"),
                )
            )
        )
    active = [m for m in messages if not m.compacted]
    active_max_seq = max((m.seq for m in active), default=-1)
    saved_seq = saved.get("last_seq")
    if (
        saved_seq is not None
        and saved_seq == active_max_seq
        and _nonneg_int(saved.get("context_tokens"), 0) > 0
    ):
        context_tokens = _nonneg_int(saved.get("context_tokens"), 0)
    elif project is not None:
        active_registry = registry or DEFAULT_REGISTRY
        tools = active_tools_for_mode(active_registry, session.mode or "ask")
        system_blocks = await build_system_blocks(
            db,
            project,
            session,
        )
        fold_until_seq = (session.meta or {}).get("fold_until_seq")
        provider_messages, _folded = prepare_provider_messages(
            messages, fold_until_seq=fold_until_seq
        )
        context_tokens = estimate_turn_tokens(
            system_blocks, provider_messages, tools
        )
    else:
        context_tokens = _nonneg_int(saved.get("context_tokens"), 0)
    return build_stats_snapshot(
        saved,
        context_tokens=context_tokens,
        context_limit=context_limit,
        compact_ratio=compact_ratio,
    )


MAX_TOOL_RESULT_JSON_CHARS = 12000


def _result_content(result) -> str:
    if not isinstance(result, dict):
        result = ok_result(result)
    compact = dict(result)
    if compact.get("ok"):
        if not compact.get("error"):
            compact.pop("error", None)
        if not compact.get("hint"):
            compact.pop("hint", None)
    raw = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
    if len(raw) <= MAX_TOOL_RESULT_JSON_CHARS:
        return raw
    wrapped = {
        "ok": bool(compact.get("ok")),
        "summary": str(compact.get("summary") or ""),
        "truncated": True,
        "preview": truncate_tool_output(raw, limit=MAX_TOOL_RESULT_JSON_CHARS - 800),
    }
    if not wrapped["ok"]:
        wrapped["error"] = str(compact.get("error") or "")
        wrapped["hint"] = str(compact.get("hint") or "")
    return json.dumps(wrapped, ensure_ascii=False, separators=(",", ":"))


def _normalize_tool_calls(raw_calls) -> list[dict]:
    calls = []
    for raw in raw_calls or []:
        if not isinstance(raw, dict):
            continue
        arguments = raw.get("arguments")
        if isinstance(arguments, str):
            parsed = extract_json(arguments)
            arguments = parsed if isinstance(parsed, dict) else {}
        elif not isinstance(arguments, dict):
            arguments = {}
        calls.append(
            {
                "id": str(raw.get("id") or f"call_{uid()[:12]}"),
                "name": str(raw.get("name") or ""),
                "arguments": arguments,
                "parse_error": str(raw.get("parse_error") or ""),
                **(
                    {"thought_signature": raw["thought_signature"]}
                    if isinstance(raw.get("thought_signature"), str)
                    and raw.get("thought_signature")
                    else {}
                ),
            }
        )
    return calls


def _tool_start_event(call: dict) -> dict:
    return {
        "type": "tool_start",
        "id": call.get("id", ""),
        "tool_call_id": call.get("id", ""),
        "name": call.get("name", ""),
        "arguments": call.get("arguments") or {},
    }


def _tool_result_event(call: dict, result: dict) -> dict:
    return {
        "type": "tool_result",
        "id": call.get("id", ""),
        "tool_call_id": call.get("id", ""),
        "name": call.get("name", ""),
        "ok": bool(result.get("ok")),
        "summary": str(result.get("summary") or ""),
        "error": str(result.get("error") or ""),
    }


async def _next_seq(db, session_id: str) -> int:
    max_seq = await db.scalar(
        select(func.max(AgentMessage.seq)).where(
            AgentMessage.session_id == session_id
        )
    )
    return int(max_seq if max_seq is not None else -1) + 1


def _flat_tools(registry: ToolRegistry, specs) -> list[dict]:
    default_params = {"type": "object", "properties": {}}
    return [
        {
            "name": spec.name,
            "description": spec.description,
            "parameters": spec.parameters or default_params,
        }
        for spec in specs
    ]


async def resolve_agent_provider(
    db, project: Project, session: AgentSession, provider_factory=None
) -> tuple[Profile, Provider]:
    info = project.info if isinstance(project.info, dict) else {}
    routes = info.get("routes") if isinstance(info.get("routes"), dict) else {}
    candidates = [
        session.profile_id,
        routes.get("chat"),
        info.get("default"),
    ]
    profile = None
    for profile_id in candidates:
        if not profile_id:
            continue
        candidate = await db.get(Profile, str(profile_id))
        if candidate is not None:
            profile = candidate
            break
    if profile is None:
        raise HTTPException(422, "请先在模型设置中选择默认模型")
    factory = provider_factory or (lambda item: Provider(item))
    provider = factory(profile)
    if inspect.isawaitable(provider):
        provider = await provider
    return profile, provider


def active_tools_for_mode(registry: ToolRegistry, mode: str) -> list[dict]:
    """Return flat tool definitions accepted by Provider.stream_turn."""
    if mode == "plan":
        specs = registry.specs(permission={"read", "plan"})
    else:
        specs = registry.specs(permission={"read", "write"})
    return _flat_tools(registry, specs)


async def _write_usage_rows(
    project_id: str, model: str, usage_records: list[dict]
) -> None:
    if not usage_records:
        return
    async with write() as db:
        for index, usage in enumerate(usage_records):
            db.add(
                Usage(
                    project_id=project_id,
                    task_id="",
                    model=model,
                    tokens=usage if isinstance(usage, dict) else {},
                    elapsed=0,
                    position=index,
                    error="",
                )
            )


async def run_subagent(
    parent_ctx: ToolContext,
    role: str,
    task: str,
    max_steps: int,
    *,
    provider: Provider,
    registry: ToolRegistry,
    emit=None,
) -> dict:
    """Run a read-only helper agent in an isolated in-memory transcript."""
    if role not in SUBAGENT_TOOLS:
        return err_result(
            f"不支持的子 Agent 角色：{role}",
            hint="role 可用值：researcher、critic",
        )
    allowed = SUBAGENT_TOOLS[role]
    try:
        steps_limit = max(1, min(int(max_steps or 1), MAX_SUBAGENT_STEPS))
    except (TypeError, ValueError):
        steps_limit = 1

    async with snapshot() as db:
        project = await db.get(Project, parent_ctx.project_id)
        project_title = project.title if project else ""
        info = project.info if project and isinstance(project.info, dict) else {}
        rules = str(info.get("agent_rules") or "")

    system_blocks = subagent_system_blocks(role, project_title, rules)
    spec_list = registry.specs(allowed=allowed, permission="read")
    tool_defs = _flat_tools(registry, spec_list)
    prompt = "任务：" + str(task or "").strip()
    if parent_ctx.active_entry_id:
        prompt += "\n当前打开条目 ID：" + parent_ctx.active_entry_id
    messages: list[dict] = [{"role": "user", "content": prompt}]

    total_tokens = 0
    usage_records: list[dict] = []
    final_text = ""
    used_steps = 0
    model = _model_name(provider)

    try:
        for step in range(steps_limit):
            used_steps = step + 1
            content_parts: list[str] = []
            reasoning_parts: list[str] = []
            thinking_blocks: list[dict] = []
            raw_calls: list[dict] = []
            usage: dict = {}
            async for event in _stream_turn_iter(
                provider,
                system_blocks,
                messages,
                tool_defs,
                tool_choice="auto",
                reasoning_effort=parent_ctx.reasoning_effort,
            ):
                if not isinstance(event, dict):
                    continue
                typ = event.get("type")
                if typ == "text_delta":
                    content_parts.append(str(event.get("text") or ""))
                elif typ == "reasoning_delta":
                    reasoning_parts.append(str(event.get("text") or ""))
                elif typ == "thinking_block":
                    block = event.get("block")
                    if isinstance(block, dict) and (
                        block.get("signature") or block.get("data")
                    ):
                        thinking_blocks.append(dict(block))
                elif typ == "tool_call":
                    raw_calls.append(event)
                elif typ == "usage":
                    usage = event.get("usage") or {}
            content = "".join(content_parts)
            reasoning = "".join(reasoning_parts)
            calls = _normalize_tool_calls(raw_calls)
            if isinstance(usage, dict) and usage:
                usage_records.append(usage)
                total_tokens += int(
                    usage.get("total_tokens")
                    or (usage.get("input_tokens") or 0)
                    + (usage.get("output_tokens") or 0)
                )
            assistant_message: dict = {
                "role": "assistant",
                "content": content,
            }
            if thinking_blocks:
                assistant_message["thinking_blocks"] = thinking_blocks
            if calls:
                assistant_message["tool_calls"] = calls
                if reasoning:
                    assistant_message["reasoning"] = reasoning
            messages.append(assistant_message)

            if not calls:
                final_text = content.strip()
                break

            for call in calls:
                name = call["name"]
                call_id = call["id"]
                if call.get("parse_error"):
                    result = err_result(
                        call["parse_error"],
                        hint="参数 JSON 解析失败，请重新生成合法参数",
                    )
                elif name not in allowed:
                    result = err_result(
                        f"子 Agent 无权调用工具：{name}",
                        hint="只能使用当前角色白名单中的只读工具",
                    )
                else:
                    sub_ctx = ToolContext(
                        project_id=parent_ctx.project_id,
                        session_id=parent_ctx.session_id,
                        turn_id=parent_ctx.turn_id,
                        mode=parent_ctx.mode,
                        active_entry_id=parent_ctx.active_entry_id,
                        read_tracker=dict(parent_ctx.read_tracker or {}),
                        read_scopes={
                            key: copy_read_scope(value)
                            for key, value in (parent_ctx.read_scopes or {}).items()
                            if isinstance(value, dict)
                        },
                    )
                    async with snapshot() as db:
                        result = await registry.execute(
                            db, sub_ctx, name, call["arguments"]
                        )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": name,
                        "content": _result_content(result),
                    }
                )
    except Exception as exc:  # noqa: BLE001 - subagent errors return to caller
        await _write_usage_rows(parent_ctx.project_id, model, usage_records)
        return err_result(
            f"子 Agent 执行失败：{exc}",
            hint="请稍后重试或缩小任务范围",
            data={
                "role": role,
                "report": "",
                "steps": used_steps,
                "tokens": total_tokens,
            },
        )

    await _write_usage_rows(parent_ctx.project_id, model, usage_records)
    if not final_text:
        final_text = "子 Agent 已达到最大步数，未能生成最终报告。"
    return ok_result(
        {
            "role": role,
            "report": final_text,
            "steps": used_steps,
            "tokens": total_tokens,
        },
        summary=f"{role} 子 Agent 完成（{used_steps} 步）：{final_text[:160]}",
    )


AUDIT_SYSTEM_PROMPT = """你是小说章节的一致性审校员。请对照章节正文、章纲、人物设定、前文时间线与本地机械检查结果，
找出客观时间线矛盾、人物 OOC、设定冲突、逻辑漏洞、节奏明显失衡和 AI 味套话等问题。
注意：时间线通过账本事件与正文段落绑定维护，不要以“正文未写明具体时间”为由报错，也不要将符合人物视角与叙事节奏的模糊时间表达或主观感官时间修辞误判为时间线矛盾。
只输出合法 JSON 对象，不要输出 Markdown 代码块或额外解释，格式：
{"summary":"整体审校摘要","issues":[{"severity":"major 或 minor","paragraph":1,"evidence":"原文依据","suggestion":"具体修改建议"}]}
paragraph 为正文自然段序号（从 1 开始，按换行分段）；没有问题则 issues 为空数组。"""


async def run_audit(
    parent_ctx: ToolContext,
    entry_id: str,
    focus: str,
    *,
    provider: Provider,
    registry: ToolRegistry | None = None,
    emit=None,
) -> dict:
    """Run a focused consistency audit and persist the result as Memory."""
    reg = registry or DEFAULT_REGISTRY
    async with snapshot() as db:
        entry = await db.get(Entry, entry_id)
        if (
            entry is None
            or entry.project_id != parent_ctx.project_id
            or entry.deleted
        ):
            return err_result(
                "条目不存在", hint="请先调用 list_entries 确认条目"
            )
        lint_result = await reg.execute(
            db, parent_ctx, "lint_chapter", {"entry_id": entry_id}
        )
        project = await db.get(Project, parent_ctx.project_id)
        project_title = project.title if project else ""
        all_entries = await rows(db, Entry, parent_ctx.project_id)
        ledger = await ledger_for_prompt(
            db,
            all_entries,
            entry_id,
            include_current=False,
            max_tokens=2000,
        )
        body = entry.body or ""
        content = entry.content or ""
        title = entry.title
        mention = body + "\n" + content
        lore_entries = [
            item
            for item in all_entries
            if item.kind in ("character", "relation")
        ]
        matched = [
            item
            for item in lore_entries
            if (item.title and item.title in mention)
        ]
        selected_lore = matched or lore_entries[:6]
        lore_lines = []
        for item in selected_lore[:10]:
            text_value = (item.content or "").strip()
            lore_lines.append(
                f"【{item.kind}】{item.title}（{item.id}）：\n{text_value[:1500]}"
            )
        lore_text = "\n\n".join(lore_lines) or "（暂无相关人物设定）"
        rev = entry.rev
        fingerprint = entry.fingerprint

    numbered = "\n".join(
        f"{index}: {line}"
        for index, line in enumerate(body.split("\n") if body else [], 1)
    )
    material_lines = [
        f"作品：{project_title}",
        f"章节：{title}（{entry_id}）",
        "审校重点：" + (str(focus or "").strip() or "综合一致性"),
        "本地检查结果（lint_chapter）："
        + json.dumps(lint_result.get("data") or {}, ensure_ascii=False),
        "相关人物设定：\n" + lore_text,
        "前文时间线账本：\n" + (ledger or "（暂无前文时间线）"),
        "当前章纲：\n" + (content or "（暂无章纲）"),
        "章节正文（前缀为段落号）：\n" + (numbered or "（正文为空）"),
    ]
    system_blocks = [
        {
            "text": (
                AUDIT_SYSTEM_PROMPT
                + "\n\n仅输出合法 JSON，字段：summary、issues[severity/paragraph/evidence/suggestion]。"
            ),
            "cache": True,
        },
    ]
    text_parts: list[str] = []
    usage: dict = {}
    try:
        async for event in _stream_turn_iter(
            provider,
            system_blocks,
            [{"role": "user", "content": "\n\n".join(material_lines)}],
            [],
            tool_choice="none",
            reasoning_effort=parent_ctx.reasoning_effort,
        ):
            if not isinstance(event, dict):
                continue
            typ = event.get("type")
            if typ == "text_delta":
                text_parts.append(str(event.get("text") or ""))
            elif typ == "usage":
                usage = event.get("usage") or {}
    except Exception as exc:  # noqa: BLE001 - report provider failure cleanly
        return err_result(
            f"一致性审校模型调用失败：{exc}",
            hint="请检查模型配置或稍后重试",
        )

    raw_text = "".join(text_parts).strip()
    parsed = extract_json(raw_text)
    summary = ""
    raw_issues = []
    if isinstance(parsed, dict):
        summary = str(parsed.get("summary") or "").strip()
        issues_value = parsed.get("issues")
        if isinstance(issues_value, list):
            raw_issues = issues_value
    if not summary and raw_text:
        summary = raw_text[:500]
    if not summary:
        summary = "一致性审校已完成，未返回明确摘要。"
    normalized_issues = []
    for raw in raw_issues:
        if not isinstance(raw, dict):
            continue
        severity = str(raw.get("severity") or "minor").strip().lower()
        if severity in ("major", "严重", "重大", "高", "critical", "high"):
            severity = "major"
        else:
            severity = "minor"
        try:
            paragraph = max(0, int(raw.get("paragraph") or 0))
        except (TypeError, ValueError):
            paragraph = 0
        normalized_issues.append(
            {
                "severity": severity,
                "paragraph": paragraph,
                "evidence": str(raw.get("evidence") or "").strip(),
                "suggestion": str(raw.get("suggestion") or "").strip(),
            }
        )
    issues = enrich_issues(body, normalized_issues)
    model = _model_name(provider)

    async with write() as db:
        current = await db.get(Entry, entry_id)
        if current is None:
            return err_result("条目已不存在", hint="请刷新后重试")
        memory = Memory(
            project_id=parent_ctx.project_id,
            draft_id="",
            target=entry_id,
            rev=current.rev or rev,
            details={
                "summary": summary,
                "focus": str(focus or "").strip(),
                "source": "agent_audit",
            },
            issues=issues,
            status="pending",
            fingerprint=current.fingerprint or fingerprint,
        )
        db.add(memory)
        await db.flush()
        if isinstance(usage, dict) and usage:
            db.add(
                Usage(
                    project_id=parent_ctx.project_id,
                    task_id="",
                    model=model,
                    tokens=usage,
                    elapsed=0,
                    position=-1,
                    error="",
                )
            )
        memory_id = memory.id
        memory_rev = memory.rev

    result_data = {
        "entry_id": entry_id,
        "title": title,
        "focus": str(focus or "").strip(),
        "memory_id": memory_id,
        "memory_rev": memory_rev,
        "summary": summary,
        "issues": issues,
        "lint": lint_result.get("data") or {},
    }
    return ok_result(result_data, summary=summary[:200])


def _format_plan(plan: dict) -> str:
    if not isinstance(plan, dict):
        return str(plan)
    lines = ["计划摘要：" + str(plan.get("summary") or "")]
    steps = plan.get("steps") or []
    if steps:
        lines.append("执行步骤：")
        for index, step in enumerate(steps, 1):
            lines.append(f"{index}. {step}")
    targets = plan.get("target_entry_ids") or []
    if targets:
        lines.append("涉及条目 ID：" + "、".join(str(item) for item in targets))
    return "\n".join(lines)


async def decide_approval(
    session_id: str,
    approval_id: str,
    decision: str,
    note: str = "",
    emit=None,
    registry: ToolRegistry | dict | None = None,
    provider_factory=None,
) -> dict:
    """Apply an approval decision and report whether the turn can resume."""
    del provider_factory  # accepted for API symmetry; no model call is needed
    if isinstance(registry, dict):
        registry = None
    active_registry = registry or DEFAULT_REGISTRY
    if decision not in ("approve", "reject", "approve_all_turn"):
        raise HTTPException(422, "不支持的审批决定")

    async with snapshot() as db:
        target = await db.get(AgentApproval, approval_id)
        if target is None or target.session_id != session_id:
            raise HTTPException(404, "审批记录不存在")
        if target.status != "pending":
            raise HTTPException(409, "该审批已处理")
        session = await db.get(AgentSession, session_id)
        if session is None:
            raise HTTPException(404, "会话不存在")
        if decision == "approve_all_turn":
            targets = list(
                await db.scalars(
                    select(AgentApproval)
                    .where(
                        AgentApproval.session_id == session_id,
                        AgentApproval.turn_id == target.turn_id,
                        AgentApproval.status == "pending",
                    )
                    .order_by(AgentApproval.created, text("rowid"))
                )
            )
        else:
            targets = [target]
        target_infos = [
            {
                "id": item.id,
                "tool_call_id": item.tool_call_id,
                "tool_name": item.tool_name,
                "arguments": dict(item.arguments or {}),
            }
            for item in targets
        ]
        project_id = session.project_id
        mode = session.mode or "ask"
        active_entry_id = session.active_entry_id or ""
        session_meta = dict(session.meta or {})
        turn_id = target.turn_id

    ctx = ToolContext(
        project_id=project_id,
        session_id=session_id,
        turn_id=turn_id,
        mode=mode,
        active_entry_id=active_entry_id,
    )
    load_read_state(session_meta, ctx)
    results = []
    processed = []
    for info in target_infos:
        call = {
            "id": info["tool_call_id"],
            "name": info["tool_name"],
            "arguments": info["arguments"],
        }
        if decision == "reject":
            result = err_result(
                "用户拒绝了该操作" + (f"：{note}" if note else ""),
                hint="请根据作者意见调整方案，不要重复提交相同的修改",
                data={"status": "rejected", "note": note},
            )
            async with write() as db:
                row = await db.get(AgentApproval, info["id"])
                row.status = "rejected"
                row.decision_note = note
                session_row = await db.get(AgentSession, session_id)
                seq = await _next_seq(db, session_id)
                db.add(
                    AgentMessage(
                        project_id=project_id,
                        session_id=session_id,
                        seq=seq,
                        turn_id=turn_id,
                        role="tool",
                        content=_result_content(result),
                        tool_call_id=info["tool_call_id"],
                        tool_name=info["tool_name"],
                    )
                )
                if session_row is not None:
                    meta = dict(session_row.meta or {})
                    save_read_state(meta, ctx)
                    session_row.meta = meta
                    session_row.updated = now()
            await _call_emit(emit, _tool_result_event(call, result))
            status = "rejected"
        else:
            await _call_emit(emit, _tool_start_event(call))
            ctx.updated_entries = []
            updated_entries = []
            async with write() as db:
                row = await db.get(AgentApproval, info["id"])
                result = await active_registry.execute(
                    db, ctx, info["tool_name"], info["arguments"]
                )
                row.status = "approved"
                row.decision_note = note
                updated_entries = [dict(item) for item in ctx.updated_entries]
                session_row = await db.get(AgentSession, session_id)
                seq = await _next_seq(db, session_id)
                db.add(
                    AgentMessage(
                        project_id=project_id,
                        session_id=session_id,
                        seq=seq,
                        turn_id=turn_id,
                        role="tool",
                        content=_result_content(result),
                        tool_call_id=info["tool_call_id"],
                        tool_name=info["tool_name"],
                    )
                )
                if session_row is not None:
                    meta = dict(session_row.meta or {})
                    save_read_state(meta, ctx)
                    session_row.meta = meta
                    session_row.updated = now()
            for item in updated_entries:
                await _call_emit(emit, {"type": "entry_updated", **item})
            await _call_emit(emit, _tool_result_event(call, result))
            status = "approved"
        processed.append(
            {
                "approval_id": info["id"],
                "tool_call_id": info["tool_call_id"],
                "tool_name": info["tool_name"],
                "status": status,
                "ok": bool(result.get("ok")),
                "summary": str(result.get("summary") or ""),
                "error": str(result.get("error") or ""),
            }
        )
        results.append(result)

    async with snapshot() as db:
        remaining = await db.scalar(
            select(func.count())
            .select_from(AgentApproval)
            .where(
                AgentApproval.session_id == session_id,
                AgentApproval.turn_id == turn_id,
                AgentApproval.status == "pending",
            )
        )
        ready_to_resume = not bool(remaining)
    if ready_to_resume:
        async with write() as db:
            session_row = await db.get(AgentSession, session_id)
            if session_row is not None and session_row.status == "awaiting_approval":
                session_row.status = "running"
                session_row.updated = now()
    return {
        "ok": True,
        "session_id": session_id,
        "turn_id": turn_id,
        "decision": decision,
        "approvals": processed,
        "results": results,
        "ready_to_resume": ready_to_resume,
    }


async def resume_after_approval(
    session_id: str,
    approval_id: str,
    decision: str,
    note: str = "",
    emit=None,
    registry: ToolRegistry | dict | None = None,
    provider_factory=None,
) -> dict:
    return await decide_approval(
        session_id,
        approval_id,
        decision,
        note,
        emit=emit,
        registry=registry,
        provider_factory=provider_factory,
    )


async def reconcile_cancelled_turn(
    db,
    session: AgentSession | None,
    *,
    error_text: str = "用户已停止当前会话",
    force_status: bool = False,
) -> None:
    """Close pending approvals and dangling tool calls after cancellation."""
    if session is None:
        return
    session_id = session.id
    if force_status or session.status in ("running", "awaiting_approval"):
        session.status = "cancelled"
        session.updated = now()
    pending_approvals = list(
        await db.scalars(
            select(AgentApproval)
            .where(
                AgentApproval.session_id == session_id,
                AgentApproval.status == "pending",
            )
            .order_by(AgentApproval.created, text("rowid"))
        )
    )
    for item in pending_approvals:
        item.status = "rejected"
        item.decision_note = "会话已停止"
    active_messages = list(
        await db.scalars(
            select(AgentMessage)
            .where(
                AgentMessage.session_id == session_id,
                AgentMessage.compacted.is_(False),
            )
            .order_by(AgentMessage.seq, AgentMessage.created, text("rowid"))
        )
    )
    answered_ids = {
        str(msg.tool_call_id or "")
        for msg in active_messages
        if msg.role == "tool" and msg.tool_call_id
    }
    missing: list[tuple[str, str, str]] = []
    seen_missing: set[str] = set()
    for msg in active_messages:
        if msg.role != "assistant" or not msg.tool_calls:
            continue
        for call in msg.tool_calls or []:
            if not isinstance(call, dict):
                continue
            call_id = str(call.get("id") or "")
            if (
                not call_id
                or call_id in answered_ids
                or call_id in seen_missing
            ):
                continue
            seen_missing.add(call_id)
            missing.append(
                (msg.turn_id or "", call_id, str(call.get("name") or ""))
            )
    for item in pending_approvals:
        call_id = str(item.tool_call_id or "")
        if not call_id or call_id in answered_ids or call_id in seen_missing:
            continue
        seen_missing.add(call_id)
        missing.append(
            (item.turn_id or "", call_id, str(item.tool_name or ""))
        )
    if missing:
        seq = await _next_seq(db, session_id)
        payload = json.dumps(
            err_result(error_text),
            ensure_ascii=False,
        )
        for turn_id, call_id, tool_name in missing:
            db.add(
                AgentMessage(
                    project_id=session.project_id,
                    session_id=session_id,
                    seq=seq,
                    turn_id=turn_id,
                    role="tool",
                    content=payload,
                    tool_call_id=call_id,
                    tool_name=tool_name,
                )
            )
            seq += 1


class AgentRunner:
    def __init__(
        self,
        session_id: str,
        turn_id: str,
        registry: ToolRegistry = DEFAULT_REGISTRY,
        emit=None,
        cancel_event: asyncio.Event | None = None,
        provider_factory=None,
        max_steps: int = DEFAULT_MAX_STEPS,
        selection: str = "",
        offset: int | None = None,
        auto_approve_turn: bool = False,
    ):
        self.session_id = session_id
        self.turn_id = turn_id
        self.registry = registry
        self.emit = emit
        self.cancel_event = cancel_event
        self.provider_factory = provider_factory
        self.max_steps = max(1, int(max_steps or DEFAULT_MAX_STEPS))
        self.selection = selection or ""
        self.offset = offset
        self.auto_approve_turn = bool(auto_approve_turn)

        self.profile = None
        self.provider = None
        self.mode = "ask"
        self.project_id = ""
        self.reasoning_effort = ""
        self.ctx: ToolContext | None = None
        self._failures: dict[str, int] = {}
        self._failed_steps = 0
        self._turn_context_note: str | None = None
        self._use_dynamic_context: bool | None = None

    async def _emit(self, event: dict) -> None:
        await _call_emit(self.emit, event)

    def _cancelled(self) -> bool:
        return bool(self.cancel_event is not None and self.cancel_event.is_set())

    async def _finish_cancelled(self, steps: int) -> dict:
        async with write() as db:
            session = await db.get(AgentSession, self.session_id)
            if session is not None:
                await reconcile_cancelled_turn(db, session, force_status=True)
                if self.ctx is not None:
                    meta = dict(session.meta or {})
                    save_read_state(meta, self.ctx)
                    session.meta = meta
        await self._emit(
            {
                "type": "turn_done",
                "status": "cancelled",
                "turn_id": self.turn_id,
            }
        )
        return {
            "status": "cancelled",
            "turn_id": self.turn_id,
            "steps": steps,
        }

    def _apply_breaker(self, name: str, result: dict) -> dict:
        if not isinstance(result, dict):
            result = err_result(str(result))
        key = name or "unknown"
        if result.get("ok"):
            self._failures[key] = 0
            return result
        count = self._failures.get(key, 0) + 1
        self._failures[key] = count
        if count >= MAX_CONSECUTIVE_ERRORS:
            notice = (
                f"工具 {key} 已连续失败 {count} 次，请停止重复尝试，"
                "向用户说明当前失败原因并给出替代方案或请求作者指示。"
            )
            hint = str(result.get("hint") or "").strip()
            result["hint"] = (hint + " " + notice).strip() if hint else notice
        return result

    async def _assemble(self, tools: list[dict]):
        async with snapshot() as db:
            session = await db.get(AgentSession, self.session_id)
            if session is None:
                raise HTTPException(404, "会话不存在")
            project = await db.get(Project, session.project_id)
            if project is None:
                raise HTTPException(404, "作品不存在")
            db_messages = list(
                await db.scalars(
                    select(AgentMessage)
                    .where(AgentMessage.session_id == self.session_id)
                    .order_by(
                        AgentMessage.seq,
                        AgentMessage.created,
                        text("rowid"),
                    )
                )
            )
            system_blocks = await build_system_blocks(db, project, session)
            fold_until_seq = (session.meta or {}).get("fold_until_seq")
            active_users = [
                m for m in db_messages if not m.compacted and m.role == "user"
            ]
            last_user = active_users[-1] if active_users else None
            has_frozen_note = bool(
                last_user is not None
                and isinstance(last_user.meta, dict)
                and last_user.meta.get("context_note")
            )
            if self._use_dynamic_context is None:
                self._use_dynamic_context = not has_frozen_note
            if self._use_dynamic_context and self._turn_context_note is None:
                self._turn_context_note = await build_turn_context_note(
                    db,
                    project.id,
                    active_entry_id=session.active_entry_id or "",
                    selection=self.selection,
                    offset=self.offset,
                )
        provider_messages, _folded = prepare_provider_messages(
            db_messages, fold_until_seq=fold_until_seq
        )
        if self._use_dynamic_context and self._turn_context_note:
            system_blocks = system_blocks + [
                {
                    "text": "当前动态上下文：\n" + self._turn_context_note,
                    "cache": False,
                }
            ]
        tokens = estimate_turn_tokens(
            system_blocks, provider_messages, tools
        )
        return system_blocks, provider_messages, tokens

    async def _advance_fold_watermark(self) -> bool:
        """Advance sticky fold_until_seq once under context pressure."""
        async with write() as db:
            session = await db.get(AgentSession, self.session_id)
            if session is None:
                return False
            db_messages = list(
                await db.scalars(
                    select(AgentMessage)
                    .where(AgentMessage.session_id == self.session_id)
                    .order_by(
                        AgentMessage.seq,
                        AgentMessage.created,
                        text("rowid"),
                    )
                )
            )
            watermark = compute_fold_watermark(db_messages, keep_recent_turns=2)
            meta = dict(session.meta or {})
            prev = meta.get("fold_until_seq")
            if watermark is None or (prev is not None and watermark <= prev):
                return False
            meta["fold_until_seq"] = watermark
            session.meta = meta
            session.updated = now()
            return True

    async def _set_session_status(
        self, status: str, *, save_tracker: bool = True
    ) -> None:
        async with write() as db:
            session = await db.get(AgentSession, self.session_id)
            if session is None:
                return
            session.status = status
            session.updated = now()
            if save_tracker and self.ctx is not None:
                meta = dict(session.meta or {})
                save_read_state(meta, self.ctx)
                session.meta = meta

    async def _persist_assistant(
        self,
        content: str,
        reasoning: str,
        tool_calls: list[dict],
        usage: dict,
        finish_reason: str,
        step: int,
        *,
        elapsed_ms: int = 0,
        gen_elapsed_ms: int = 0,
        estimated_context_tokens: int = 0,
        context_limit: int = 32768,
        compact_ratio: float = DEFAULT_COMPACT_RATIO,
        thinking_blocks: list[dict] | None = None,
    ) -> tuple[str, dict]:
        async with write() as db:
            session = await db.get(AgentSession, self.session_id)
            if session is None:
                raise HTTPException(404, "会话不存在")
            if session.mode:
                self.mode = session.mode
                if self.ctx is not None:
                    self.ctx.mode = self.mode
            seq = await _next_seq(db, self.session_id)
            message_meta = {"finish_reason": finish_reason}
            if thinking_blocks:
                message_meta["thinking_blocks"] = thinking_blocks
            message = AgentMessage(
                project_id=self.project_id,
                session_id=self.session_id,
                seq=seq,
                turn_id=self.turn_id,
                role="assistant",
                content=content,
                reasoning=reasoning,
                tool_calls=tool_calls,
                meta=message_meta,
            )
            db.add(message)
            await db.flush()
            usage_dict = usage if isinstance(usage, dict) else {}
            recorded_elapsed = max(0, int(elapsed_ms or 0))
            db.add(
                Usage(
                    project_id=self.project_id,
                    task_id="",
                    model=_model_name(self.provider),
                    tokens=usage_dict,
                    elapsed=recorded_elapsed,
                    position=step,
                    error="",
                )
            )
            session.total_tokens = int(session.total_tokens or 0) + int(
                usage_dict.get("total_tokens") or 0
            )
            session.updated = now()
            meta = dict(session.meta or {})
            save_read_state(meta, self.ctx)

            prev = dict(meta.get("stats") or {})
            inp = _nonneg_int(usage_dict.get("input_tokens"), 0)
            out = _nonneg_int(usage_dict.get("output_tokens"), 0)
            cache_read = _nonneg_int(usage_dict.get("cache_read_tokens"), 0)
            cache_write = _nonneg_int(usage_dict.get("cache_write_tokens"), 0)
            if out <= 0 and (content or reasoning or tool_calls):
                raw_out = content + reasoning + (
                    json.dumps(tool_calls, ensure_ascii=False)
                    if tool_calls
                    else ""
                )
                out = estimate_tokens(raw_out)
            effective_gen_ms = max(
                1, int(gen_elapsed_ms or recorded_elapsed or 1)
            )
            ctx_tokens = (
                inp + out
                if inp > 0
                else max(0, int(estimated_context_tokens or 0)) + out
            )
            updated_raw = {
                "input_tokens": _nonneg_int(prev.get("input_tokens"), 0) + inp,
                "output_tokens": _nonneg_int(prev.get("output_tokens"), 0) + out,
                "cache_read_tokens": _nonneg_int(prev.get("cache_read_tokens"), 0)
                + cache_read,
                "cache_write_tokens": _nonneg_int(prev.get("cache_write_tokens"), 0)
                + cache_write,
                "elapsed_ms": _nonneg_int(prev.get("elapsed_ms"), 0)
                + (effective_gen_ms if out > 0 else 0),
                "last_input_tokens": inp,
                "last_output_tokens": out,
                "last_cache_read_tokens": cache_read,
                "last_elapsed_ms": effective_gen_ms if out > 0 else 0,
                "last_seq": seq,
            }
            stats = build_stats_snapshot(
                updated_raw,
                context_tokens=ctx_tokens,
                context_limit=context_limit,
                compact_ratio=compact_ratio,
            )
            meta["stats"] = stats
            session.meta = meta
            return message.id, stats

    async def _persist_tool_batch(
        self, items: list[tuple[dict, dict]]
    ) -> None:
        if not items:
            return
        async with write() as db:
            session = await db.get(AgentSession, self.session_id)
            seq = await _next_seq(db, self.session_id)
            for index, (call, result) in enumerate(items):
                db.add(
                    AgentMessage(
                        project_id=self.project_id,
                        session_id=self.session_id,
                        seq=seq + index,
                        turn_id=self.turn_id,
                        role="tool",
                        content=_result_content(result),
                        tool_call_id=call.get("id", ""),
                        tool_name=call.get("name", ""),
                    )
                )
            if session is not None:
                meta = dict(session.meta or {})
                save_read_state(meta, self.ctx)
                session.meta = meta
                session.updated = now()

    async def _run_read_calls(
        self, calls: list[dict]
    ) -> tuple[list[tuple[dict, dict]], bool]:
        for call in calls:
            await self._emit(_tool_start_event(call))

        async def execute(call: dict) -> dict:
            async with snapshot() as db:
                return await self.registry.execute(
                    db, self.ctx, call.get("name", ""), call.get("arguments") or {}
                )

        if len(calls) == 1:
            raw_results = [await execute(calls[0])]
        else:
            raw_results = list(
                await asyncio.gather(*(execute(call) for call in calls))
            )
        pairs = []
        any_ok = False
        for call, result in zip(calls, raw_results):
            result = self._apply_breaker(call.get("name", ""), result)
            if result.get("ok"):
                any_ok = True
            pairs.append((call, result))
        await self._persist_tool_batch(pairs)
        for call, result in pairs:
            await self._emit(_tool_result_event(call, result))
        return pairs, any_ok

    async def _run_auto_write_call(
        self, call: dict
    ) -> tuple[bool, list[dict]]:
        await self._emit(_tool_start_event(call))
        self.ctx.updated_entries = []
        updated_entries: list[dict] = []
        async with write() as db:
            result = await self.registry.execute(
                db, self.ctx, call.get("name", ""), call.get("arguments") or {}
            )
            result = self._apply_breaker(call.get("name", ""), result)
            updated_entries = [dict(item) for item in self.ctx.updated_entries]
            session = await db.get(AgentSession, self.session_id)
            seq = await _next_seq(db, self.session_id)
            db.add(
                AgentMessage(
                    project_id=self.project_id,
                    session_id=self.session_id,
                    seq=seq,
                    turn_id=self.turn_id,
                    role="tool",
                    content=_result_content(result),
                    tool_call_id=call.get("id", ""),
                    tool_name=call.get("name", ""),
                )
            )
            if session is not None:
                meta = dict(session.meta or {})
                save_read_state(meta, self.ctx)
                session.meta = meta
                session.updated = now()
        for item in updated_entries:
            await self._emit({"type": "entry_updated", **item})
        await self._emit(_tool_result_event(call, result))
        return bool(result.get("ok")), updated_entries

    async def _run_plan_calls(
        self, calls: list[dict]
    ) -> tuple[dict | None, bool, bool]:
        pairs: list[tuple[dict, dict]] = []
        plan_payload = None
        plan_ok = False
        any_ok = False
        for call in calls:
            await self._emit(_tool_start_event(call))
            async with snapshot() as db:
                result = await self.registry.execute(
                    db, self.ctx, "submit_plan", call.get("arguments") or {}
                )
            result = self._apply_breaker("submit_plan", result)
            if result.get("ok"):
                plan_ok = True
                any_ok = True
                data = result.get("data")
                if isinstance(data, dict):
                    plan_payload = data
            pairs.append((call, result))

        async with write() as db:
            session = await db.get(AgentSession, self.session_id)
            seq = await _next_seq(db, self.session_id)
            for index, (call, result) in enumerate(pairs):
                db.add(
                    AgentMessage(
                        project_id=self.project_id,
                        session_id=self.session_id,
                        seq=seq + index,
                        turn_id=self.turn_id,
                        role="tool",
                        content=_result_content(result),
                        tool_call_id=call.get("id", ""),
                        tool_name="submit_plan",
                    )
                )
            if session is not None:
                meta = dict(session.meta or {})
                save_read_state(meta, self.ctx)
                session.meta = meta
                session.updated = now()

        for call, result in pairs:
            await self._emit(_tool_result_event(call, result))
        return plan_payload, plan_ok, any_ok

    async def _persist_plan_message(self, plan_payload: dict) -> str:
        plan_message_id = ""
        async with write() as db:
            session = await db.get(AgentSession, self.session_id)
            seq = await _next_seq(db, self.session_id)
            plan_message = AgentMessage(
                project_id=self.project_id,
                session_id=self.session_id,
                seq=seq,
                turn_id=self.turn_id,
                role="plan",
                content=_format_plan(plan_payload),
                meta={"plan": plan_payload, "kind": "agent_plan"},
            )
            db.add(plan_message)
            await db.flush()
            plan_message_id = plan_message.id
            if session is not None:
                meta = dict(session.meta or {})
                meta["last_plan"] = plan_payload
                save_read_state(meta, self.ctx)
                session.status = "idle"
                session.meta = meta
                session.updated = now()
        await self._emit(
            {
                "type": "plan_ready",
                "plan": plan_payload,
                "message_id": plan_message_id,
            }
        )
        return plan_message_id

    async def _run_ask_write_calls(
        self, calls: list[dict]
    ) -> tuple[bool, list[dict]]:
        immediate: list[tuple[dict, dict]] = []
        approval_payloads: list[tuple[dict, dict]] = []
        for call in calls:
            async with snapshot() as db:
                preview = await self.registry.execute(
                    db,
                    self.ctx,
                    call.get("name", ""),
                    call.get("arguments") or {},
                    preview=True,
                )
            if not preview.get("ok"):
                preview = self._apply_breaker(call.get("name", ""), preview)
                immediate.append((call, preview))
                continue
            data = preview.get("data")
            payload = dict(preview)
            if isinstance(data, dict):
                for key, value in data.items():
                    if key not in ("ok", "data"):
                        payload[key] = value
                payload["data"] = data
            approval_payloads.append((call, payload))

        any_ok = False
        if immediate:
            for call, _result in immediate:
                await self._emit(_tool_start_event(call))
            await self._persist_tool_batch(immediate)
            for call, result in immediate:
                await self._emit(_tool_result_event(call, result))

        if approval_payloads:
            approvals_out: list[dict] = []
            async with write() as db:
                session = await db.get(AgentSession, self.session_id)
                for call, payload in approval_payloads:
                    approval = AgentApproval(
                        project_id=self.project_id,
                        session_id=self.session_id,
                        turn_id=self.turn_id,
                        tool_call_id=call.get("id", ""),
                        tool_name=call.get("name", ""),
                        arguments=call.get("arguments") or {},
                        preview=payload,
                        status="pending",
                        decision_note="",
                    )
                    db.add(approval)
                    await db.flush()
                    approvals_out.append(fields(approval))
                if session is not None:
                    session.status = "awaiting_approval"
                    session.updated = now()
                    meta = dict(session.meta or {})
                    save_read_state(meta, self.ctx)
                    meta["pending_turn"] = {
                        "turn_id": self.turn_id,
                        "mode": self.mode,
                        "active_entry_id": self.ctx.active_entry_id,
                    }
                    session.meta = meta
            await self._emit(
                {"type": "approval_required", "approvals": approvals_out}
            )
            return any_ok, approvals_out
        return any_ok, []

    async def run(self) -> dict:
        async with snapshot() as db:
            session = await db.get(AgentSession, self.session_id)
            if session is None:
                raise HTTPException(404, "会话不存在")
            project = await db.get(Project, session.project_id)
            if project is None:
                raise HTTPException(404, "作品不存在")
            self.profile, self.provider = await resolve_agent_provider(
                db, project, session, self.provider_factory
            )

        if self._cancelled():
            return await self._finish_cancelled(0)
        async with write() as db:
            session = await db.get(AgentSession, self.session_id)
            if session is None:
                raise HTTPException(404, "会话不存在")
            session.status = "running"
            session.updated = now()
            meta = dict(session.meta or {})
            read_meta = dict(meta)
            active_entry_id = session.active_entry_id or ""
            self.mode = session.mode or "ask"
            self.project_id = session.project_id
            self.reasoning_effort = normalize_reasoning_effort(
                meta.get("reasoning_effort")
            )

        provider = self.provider
        self.ctx = ToolContext(
            project_id=self.project_id,
            session_id=self.session_id,
            turn_id=self.turn_id,
            mode=self.mode,
            active_entry_id=active_entry_id,
            reasoning_effort=self.reasoning_effort,
        )
        load_read_state(read_meta, self.ctx)

        async def subagent_runner(parent_ctx, role, task, steps):
            return await run_subagent(
                parent_ctx,
                role,
                task,
                steps,
                provider=provider,
                registry=self.registry,
                emit=self._emit,
            )

        async def audit_runner(parent_ctx, entry_id, focus):
            return await run_audit(
                parent_ctx,
                entry_id,
                focus,
                provider=provider,
                registry=self.registry,
                emit=self._emit,
            )

        self.ctx.subagent_runner = subagent_runner
        self.ctx.audit_runner = audit_runner

        self._failures = {}
        self._failed_steps = 0
        used_steps = 0

        for step in range(self.max_steps):
            used_steps = step + 1
            cancelled = bool(
                self.cancel_event is not None and self.cancel_event.is_set()
            )
            session_meta = {}
            async with snapshot() as db:
                current_session = await db.get(AgentSession, self.session_id)
                if current_session is not None:
                    if current_session.status == "cancelled":
                        cancelled = True
                    if current_session.mode:
                        self.mode = current_session.mode
                        self.ctx.mode = self.mode
                    session_meta = (
                        dict(current_session.meta)
                        if isinstance(current_session.meta, dict)
                        else {}
                    )
                    cur_effort = normalize_reasoning_effort(
                        session_meta.get("reasoning_effort")
                    )
                    self.reasoning_effort = cur_effort
                    self.ctx.reasoning_effort = cur_effort
            if cancelled:
                return await self._finish_cancelled(step)

            tools = active_tools_for_mode(self.registry, self.mode)
            system_blocks, provider_messages, tokens = await self._assemble(tools)
            context_limit = _context_limit(provider, session_meta)
            compact_ratio = normalize_compact_ratio(
                session_meta.get("compact_ratio")
            )
            fold_ratio = max(0.45, min(0.65, compact_ratio - 0.15))
            # Layer 1: sticky tool-output folding (coarse jumps, cache-friendly)
            if tokens > int(context_limit * fold_ratio) and await self._advance_fold_watermark():
                system_blocks, provider_messages, tokens = (
                    await self._assemble(tools)
                )
            # Layer 2: auto-compaction at configured ratio (default 80% of context)
            threshold = int(context_limit * compact_ratio)
            if tokens > threshold:
                try:
                    compacted = await compact_session(
                        self.session_id, provider, reason="auto", keep_tail=6
                    )
                except Exception:  # noqa: BLE001 - compaction is best effort
                    compacted = None
                if compacted is not None:
                    system_blocks, provider_messages, tokens = (
                        await self._assemble(tools)
                    )
                    async with snapshot() as db:
                        cur_sess = await db.get(AgentSession, self.session_id)
                        prev_stats = (
                            dict((cur_sess.meta or {}).get("stats") or {})
                            if cur_sess is not None
                            else {}
                        )
                    post_compact_stats = build_stats_snapshot(
                        prev_stats,
                        context_tokens=tokens,
                        context_limit=context_limit,
                        compact_ratio=compact_ratio,
                    )
                    await self._emit(
                        {
                            "type": "compact_boundary",
                            **compacted,
                            "stats": post_compact_stats,
                        }
                    )

            async with snapshot() as db:
                cur_sess = await db.get(AgentSession, self.session_id)
                prev_stats = (
                    dict((cur_sess.meta or {}).get("stats") or {})
                    if cur_sess is not None
                    else {}
                )
            await self._emit(
                {
                    "type": "stats",
                    "stats": build_stats_snapshot(
                        prev_stats,
                        context_tokens=tokens,
                        context_limit=context_limit,
                        compact_ratio=compact_ratio,
                    ),
                }
            )

            content_parts: list[str] = []
            reasoning_parts: list[str] = []
            raw_tool_calls: list[dict] = []
            thinking_blocks: list[dict] = []
            usage: dict = {}
            finish_reason = ""
            stream_cancelled = False
            stream_start = time.perf_counter()
            first_output_at: float | None = None
            try:
                async for event in _stream_turn_iter(
                    provider,
                    system_blocks,
                    provider_messages,
                    tools,
                    tool_choice="auto",
                    reasoning_effort=self.reasoning_effort,
                ):
                    if self._cancelled():
                        stream_cancelled = True
                        break
                    if not isinstance(event, dict):
                        continue
                    typ = event.get("type")
                    if typ == "reasoning_delta":
                        if first_output_at is None:
                            first_output_at = time.perf_counter()
                        text_value = str(event.get("text") or "")
                        reasoning_parts.append(text_value)
                        await self._emit(
                            {"type": "reasoning_delta", "text": text_value}
                        )
                    elif typ == "text_delta":
                        if first_output_at is None:
                            first_output_at = time.perf_counter()
                        text_value = str(event.get("text") or "")
                        content_parts.append(text_value)
                        await self._emit(
                            {"type": "text_delta", "text": text_value}
                        )
                    elif typ == "tool_call":
                        if first_output_at is None:
                            first_output_at = time.perf_counter()
                        raw_tool_calls.append(event)
                    elif typ == "thinking_block":
                        block = event.get("block")
                        if isinstance(block, dict) and (
                            block.get("signature") or block.get("data")
                        ):
                            thinking_blocks.append(dict(block))
                    elif typ == "usage":
                        usage = event.get("usage") or {}
                    elif typ == "done":
                        finish_reason = str(event.get("finish_reason") or "")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - surface stream failure
                await self._set_session_status("idle")
                await self._emit({"type": "error", "message": str(exc)})
                await self._emit(
                    {
                        "type": "turn_done",
                        "status": "error",
                        "turn_id": self.turn_id,
                    }
                )
                return {
                    "status": "error",
                    "error": str(exc),
                    "turn_id": self.turn_id,
                    "steps": used_steps,
                }

            if stream_cancelled or self._cancelled():
                return await self._finish_cancelled(used_steps)
            end_at = time.perf_counter()
            total_elapsed_ms = max(1, round((end_at - stream_start) * 1000))
            gen_span = (
                end_at - first_output_at if first_output_at is not None else 0.0
            )
            gen_elapsed_ms = (
                max(1, round(gen_span * 1000))
                if gen_span >= 0.02
                else total_elapsed_ms
            )

            content = "".join(content_parts)
            reasoning = "".join(reasoning_parts)
            tool_calls = _normalize_tool_calls(raw_tool_calls)
            _message_id, step_stats = await self._persist_assistant(
                content,
                reasoning,
                tool_calls,
                usage if isinstance(usage, dict) else {},
                finish_reason,
                step,
                elapsed_ms=total_elapsed_ms,
                gen_elapsed_ms=gen_elapsed_ms,
                estimated_context_tokens=tokens,
                context_limit=context_limit,
                compact_ratio=compact_ratio,
                thinking_blocks=thinking_blocks,
            )
            await self._emit({"type": "stats", "stats": step_stats})

            if not tool_calls:
                await self._set_session_status("idle")
                await self._emit(
                    {
                        "type": "turn_done",
                        "status": "idle",
                        "turn_id": self.turn_id,
                    }
                )
                return {
                    "status": "idle",
                    "turn_id": self.turn_id,
                    "steps": used_steps,
                }

            parse_calls = []
            submit_calls = []
            plan_reject_calls = []
            remaining_calls = []
            plan_mode = self.mode == "plan"
            for call in tool_calls:
                if call.get("parse_error"):
                    parse_calls.append(call)
                elif call.get("name") == "submit_plan":
                    if plan_mode:
                        submit_calls.append(call)
                    else:
                        plan_reject_calls.append(call)
                else:
                    remaining_calls.append(call)

            step_any_ok = False
            if parse_calls:
                pairs = []
                for call in parse_calls:
                    await self._emit(_tool_start_event(call))
                    result = self._apply_breaker(
                        call.get("name", ""),
                        err_result(
                            call["parse_error"],
                            hint="参数 JSON 解析失败，请检查并重新生成合法参数",
                        ),
                    )
                    pairs.append((call, result))
                await self._persist_tool_batch(pairs)
                for call, result in pairs:
                    await self._emit(_tool_result_event(call, result))

            if plan_reject_calls:
                pairs = []
                for call in plan_reject_calls:
                    await self._emit(_tool_start_event(call))
                    result = self._apply_breaker(
                        call.get("name", ""),
                        err_result(
                            "当前模式不支持提交计划",
                            hint="请直接调用相应的读写工具；submit_plan 仅在规划模式可用",
                        ),
                    )
                    pairs.append((call, result))
                await self._persist_tool_batch(pairs)
                for call, result in pairs:
                    await self._emit(_tool_result_event(call, result))

            if submit_calls and plan_mode:
                plan_payload, plan_ok, plan_any_ok = await self._run_plan_calls(
                    submit_calls
                )
                step_any_ok = step_any_ok or plan_any_ok
                if plan_ok and self.mode == "plan":
                    if remaining_calls:
                        rejections = []
                        for call in remaining_calls:
                            await self._emit(_tool_start_event(call))
                            result = self._apply_breaker(
                                call.get("name", ""),
                                err_result(
                                    "当前为规划模式，已提交计划，其余调用未执行",
                                    hint="请等待作者确认计划后再执行",
                                ),
                            )
                            rejections.append((call, result))
                        await self._persist_tool_batch(rejections)
                        for call, result in rejections:
                            await self._emit(_tool_result_event(call, result))
                    if isinstance(plan_payload, dict):
                        await self._persist_plan_message(plan_payload)
                    else:
                        await self._set_session_status("idle")
                    await self._emit(
                        {
                            "type": "turn_done",
                            "status": "idle",
                            "turn_id": self.turn_id,
                        }
                    )
                    return {
                        "status": "idle",
                        "turn_id": self.turn_id,
                        "steps": used_steps,
                        "plan": plan_payload,
                    }

            read_calls = []
            write_calls = []
            for call in remaining_calls:
                spec = self.registry.get(call.get("name", ""))
                if spec is not None and spec.permission == "write":
                    write_calls.append(call)
                else:
                    read_calls.append(call)

            if self._cancelled():
                return await self._finish_cancelled(used_steps)

            if read_calls:
                _pairs, read_ok = await self._run_read_calls(read_calls)
                step_any_ok = step_any_ok or read_ok
            if self._cancelled():
                return await self._finish_cancelled(used_steps)

            if write_calls:
                async with snapshot() as db:
                    latest_session = await db.get(AgentSession, self.session_id)
                    if latest_session is not None and latest_session.mode:
                        self.mode = latest_session.mode
                        self.ctx.mode = self.mode
                if self.mode == "plan":
                    rejections = []
                    for call in write_calls:
                        await self._emit(_tool_start_event(call))
                        result = self._apply_breaker(
                            call.get("name", ""),
                            err_result(
                                "当前为规划模式，写工具未执行",
                                hint="请调用 submit_plan 提交方案，不要直接修改作品",
                            ),
                        )
                        rejections.append((call, result))
                    await self._persist_tool_batch(rejections)
                    for call, result in rejections:
                        await self._emit(_tool_result_event(call, result))
                elif self.mode == "ask" and not self.auto_approve_turn:
                    ask_ok, approvals = await self._run_ask_write_calls(
                        write_calls
                    )
                    step_any_ok = step_any_ok or ask_ok
                    if approvals:
                        return {
                            "status": "awaiting_approval",
                            "turn_id": self.turn_id,
                            "steps": used_steps,
                            "approvals": approvals,
                        }
                else:
                    for call in write_calls:
                        if self._cancelled():
                            return await self._finish_cancelled(used_steps)
                        ok, _updated = await self._run_auto_write_call(call)
                        step_any_ok = step_any_ok or ok
            if self._cancelled():
                return await self._finish_cancelled(used_steps)

            tripped_tool = next(
                (
                    name
                    for name, count in self._failures.items()
                    if count >= MAX_CONSECUTIVE_ERRORS
                ),
                "",
            )
            if not step_any_ok:
                self._failed_steps += 1
            else:
                self._failed_steps = 0

            if self._failed_steps >= MAX_CONSECUTIVE_ERRORS or tripped_tool:
                await self._set_session_status("paused")
                payload = {
                    "type": "turn_done",
                    "status": "paused",
                    "turn_id": self.turn_id,
                    "reason": "consecutive_errors",
                }
                if tripped_tool:
                    payload["tool"] = tripped_tool
                await self._emit(payload)
                out = {
                    "status": "paused",
                    "reason": "consecutive_errors",
                    "turn_id": self.turn_id,
                    "steps": used_steps,
                }
                if tripped_tool:
                    out["tool"] = tripped_tool
                return out

        await self._set_session_status("paused")
        await self._emit(
            {"type": "max_steps_reached", "max_steps": self.max_steps}
        )
        return {
            "status": "paused",
            "reason": "max_steps",
            "turn_id": self.turn_id,
            "steps": used_steps,
        }
