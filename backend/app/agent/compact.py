"""Layered context budgeting and auto-compaction for agent sessions."""

import json

from sqlalchemy import func, select, text

from ..db import AgentMessage, AgentSession, Usage, now, snapshot, write
from ..textutil import estimate_tokens
from .prompts import COMPACT_SYSTEM_PROMPT

FOLD_THRESHOLD_CHARS = 400


def _folded_notice(msg: AgentMessage) -> str:
    length = len(msg.content or "")
    return (
        f"[已折叠旧工具结果: {msg.tool_name}, 原长 {length} 字符]"
    )


def message_to_provider_dict(
    msg: AgentMessage,
    *,
    include_reasoning: bool = True,
    fold_tool_output: bool = False,
) -> dict | None:
    """Convert a persisted AgentMessage to the provider-neutral turn format."""
    role = msg.role
    content = msg.content or ""
    if role == "system_summary":
        return {"role": "user", "content": "[较早对话摘要]\n" + content}
    if role == "plan":
        return {"role": "assistant", "content": content}
    if role == "user":
        meta = msg.meta if isinstance(msg.meta, dict) else {}
        note = str(meta.get("context_note") or "").strip()
        if note:
            return {"role": "user", "content": f"[当前上下文]\n{note}\n\n{content}"}
        return {"role": "user", "content": content}
    if role == "assistant":
        item = {"role": "assistant", "content": content}
        calls = list(msg.tool_calls or [])
        if calls:
            item["tool_calls"] = calls
            if include_reasoning and msg.reasoning:
                item["reasoning"] = msg.reasoning
        meta = msg.meta if isinstance(msg.meta, dict) else {}
        blocks = meta.get("thinking_blocks")
        if include_reasoning and isinstance(blocks, list) and blocks:
            item["thinking_blocks"] = [
                dict(block)
                for block in blocks
                if isinstance(block, dict)
                and (block.get("signature") or block.get("data"))
            ]
        return item
    if role == "tool":
        tool_content = content
        if fold_tool_output and len(content) > FOLD_THRESHOLD_CHARS:
            tool_content = _folded_notice(msg)
        return {
            "role": "tool",
            "tool_call_id": msg.tool_call_id or "",
            "name": msg.tool_name or "",
            "content": tool_content,
        }
    return None


def _align_tool_results(messages: list[dict]) -> list[dict]:
    """Keep contiguous tool results ordered to match assistant.tool_calls."""
    aligned: list[dict] = []
    i = 0
    total = len(messages)
    while i < total:
        msg = messages[i]
        aligned.append(msg)
        calls = msg.get("tool_calls") if msg.get("role") == "assistant" else None
        i += 1
        if not calls:
            continue
        order = {
            str(call.get("id") or ""): idx
            for idx, call in enumerate(calls)
            if isinstance(call, dict) and call.get("id")
        }
        run_start = i
        while i < total and messages[i].get("role") == "tool":
            i += 1
        run = messages[run_start:i]
        if len(run) > 1 and order:
            run.sort(
                key=lambda item: order.get(
                    str(item.get("tool_call_id") or ""), len(order)
                )
            )
        aligned.extend(run)
    return aligned


def compute_fold_watermark(
    db_messages: list[AgentMessage], *, keep_recent_turns: int = 2
) -> int | None:
    """Return a sticky seq watermark covering large tool outputs outside recent turns."""
    active = [m for m in db_messages if not m.compacted]
    active.sort(key=lambda m: (m.seq, m.created or "", m.id or ""))
    keep = max(1, int(keep_recent_turns))
    recent_turns: list[str] = []
    for msg in reversed(active):
        if msg.role == "system_summary":
            continue
        turn = msg.turn_id or ""
        if turn not in recent_turns:
            recent_turns.append(turn)
            if len(recent_turns) >= keep:
                break
    recent_set = set(recent_turns)
    watermark: int | None = None
    for msg in active:
        if (
            msg.role == "tool"
            and (msg.turn_id or "") not in recent_set
            and len(msg.content or "") > FOLD_THRESHOLD_CHARS
        ):
            watermark = msg.seq
    return watermark


def prepare_provider_messages(
    db_messages: list[AgentMessage],
    *,
    keep_recent_tool_turns: int | None = None,
    fold_until_seq: int | None = None,
) -> tuple[list[dict], bool]:
    """Filter compacted rows, fold only up to a sticky watermark, and bound reasoning.

    Avoiding per-turn sliding-window mutation keeps the conversation prefix
    append-only and preserves KV/prompt cache across multi-turn sessions.
    """
    active = [m for m in db_messages if not m.compacted]
    active.sort(key=lambda m: (m.seq, m.created or "", m.id or ""))
    # Summaries are appended with the newest seq, but semantically cover the
    # oldest history; keep them ahead of the retained tail.
    summaries = [m for m in active if m.role == "system_summary"]
    if summaries:
        active = summaries + [m for m in active if m.role != "system_summary"]

    recent_set: set[str] = set()
    use_sliding = keep_recent_tool_turns is not None
    keep = max(0, int(keep_recent_tool_turns or 0)) if use_sliding else 0
    if use_sliding and keep:
        recent_turns: list[str] = []
        for msg in reversed(active):
            if msg.role == "system_summary":
                continue
            turn = msg.turn_id or ""
            if turn not in recent_turns:
                recent_turns.append(turn)
                if len(recent_turns) >= keep:
                    break
        recent_set = set(recent_turns)

    last_user_index = -1
    for index, msg in enumerate(active):
        if msg.role in ("user", "system_summary"):
            last_user_index = index

    messages: list[dict] = []
    folded = False
    for index, msg in enumerate(active):
        include_reasoning = index > last_user_index
        if msg.role != "tool":
            fold_output = False
        elif (
            (fold_until_seq is not None and msg.seq <= fold_until_seq)
            or (
                use_sliding
                and (keep == 0 or (msg.turn_id or "") not in recent_set)
            )
        ):
            fold_output = True
        else:
            fold_output = False
        item = message_to_provider_dict(
            msg,
            include_reasoning=include_reasoning,
            fold_tool_output=fold_output,
        )
        if item is None:
            continue
        if (
            fold_output
            and len(msg.content or "") > FOLD_THRESHOLD_CHARS
        ):
            folded = True
        messages.append(item)
    return _align_tool_results(messages), folded


def estimate_turn_tokens(
    system_blocks: list[dict], messages: list[dict], tools: list[dict]
) -> int:
    """Estimate prompt tokens for the complete next provider request."""
    parts: list[str] = []
    for block in system_blocks or []:
        if isinstance(block, dict) and block.get("text"):
            parts.append(str(block["text"]))
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if content:
            parts.append(str(content))
        reasoning = msg.get("reasoning")
        if reasoning:
            parts.append(str(reasoning))
        name = msg.get("name")
        if name:
            parts.append(str(name))
        if msg.get("tool_call_id"):
            parts.append(str(msg["tool_call_id"]))
        if msg.get("tool_calls"):
            parts.append(json.dumps(msg["tool_calls"], ensure_ascii=False))
    if tools:
        parts.append(json.dumps(tools, ensure_ascii=False))
    return estimate_tokens("\n".join(parts))


def _transcript_text(head: list[AgentMessage]) -> str:
    lines: list[str] = []
    for msg in head:
        role = msg.role
        content = (msg.content or "").strip()
        if role == "system_summary":
            lines.append("【较早对话摘要】\n" + content[:4000])
        elif role == "user":
            meta = msg.meta if isinstance(msg.meta, dict) else {}
            note = str(meta.get("context_note") or "").strip()
            body = ("[当前上下文]\n" + note[:2000] + "\n\n" if note else "") + content[:4000]
            lines.append("【用户】\n" + body)
        elif role == "plan":
            lines.append("【已提交计划】\n" + content[:4000])
        elif role == "assistant":
            parts = []
            if content:
                parts.append(content[:4000])
            for call in msg.tool_calls or []:
                name = call.get("name", "")
                args = call.get("arguments")
                if not isinstance(args, str):
                    args = json.dumps(args or {}, ensure_ascii=False)
                parts.append(f"[调用工具 {name}：{args[:1200]}]")
            lines.append("【助手】\n" + ("\n".join(parts) or "（无正文）"))
        elif role == "tool":
            lines.append(
                f"【工具结果 {msg.tool_name}】\n{content[:2500]}"
            )
        else:
            lines.append(f"【{role}】\n{content[:2000]}")
    return "\n\n".join(lines)


def _fallback_summary(head: list[AgentMessage], reason: str) -> str:
    goals: list[str] = []
    modifications: list[str] = []
    decisions: list[str] = []
    failed: list[str] = []
    write_names = {
        "edit_entry_text",
        "write_entry",
        "create_entry",
        "update_timeline",
        "update_event_line",
        "update_project",
        "update_entry",
        "delete_entry",
        "restore_entry",
        "move_entry",
        "create_branch",
    }
    for msg in head:
        if msg.role == "user":
            text_value = (msg.content or "").strip()
            if text_value:
                goals.append(text_value[:500])
        elif msg.role == "assistant":
            text_value = (msg.content or "").strip()
            if text_value:
                decisions.append(text_value[:300])
        elif msg.role == "tool":
            try:
                payload = json.loads(msg.content or "{}")
            except (TypeError, ValueError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            summary = str(payload.get("summary") or "").strip()
            if msg.tool_name in write_names:
                data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
                entry_id = (
                    data.get("entry_id")
                    or data.get("chapter_id")
                    or data.get("id")
                    or ""
                )
                status = "成功" if payload.get("ok") else "失败"
                detail = (
                    summary
                    or str(payload.get("error") or "")
                    or (msg.content or "").strip()[:240]
                )
                modifications.append(
                    f"- {msg.tool_name}（{status}，条目 {entry_id or '未知'}）："
                    + (detail[:240] or "无摘要")
                )
            elif payload.get("ok") is False:
                failed.append(
                    "- " + (summary or str(payload.get("error") or ""))[:200]
                )
    lines = ["较早对话本地规则摘要（生成原因：" + reason + "）："]
    lines.append(
        "作者核心目标："
        + ("；".join(goals[-3:]) if goals else "（从历史消息中未提取到明确目标）")
    )
    if modifications:
        lines.append("已完成的条目修改与条目 ID：\n" + "\n".join(modifications[-20:]))
    else:
        lines.append("已完成的条目修改与条目 ID：暂无写入修改")
    if decisions:
        lines.append("已确认的创作决策/助手说明：\n" + "\n".join(
            "- " + item.replace("\n", " ") for item in decisions[-8:]
        ))
    else:
        lines.append("已确认的创作决策：暂无")
    if failed:
        lines.append("已拒绝或失败的尝试（勿重复）：\n" + "\n".join(failed[-8:]))
    lines.append(
        "未解决的伏笔/冲突与下一步计划：请接续最近保留的上下文，"
        "核对当前条目状态后继续完成作者尚未完成的要求。"
    )
    return "\n".join(lines)


def _safe_cut(messages: list[AgentMessage], keep_tail: int) -> int:
    total = len(messages)
    cut = total - max(0, int(keep_tail))
    if cut <= 0:
        return 0
    if cut >= total:
        cut = total
    while 0 < cut < total:
        changed = False
        # Never start the tail with a tool result whose call lives in the head.
        if messages[cut].role == "tool":
            cut -= 1
            changed = True
            continue
        # Never end the head with a dangling assistant tool call.
        prev = messages[cut - 1]
        if prev.role == "assistant" and prev.tool_calls:
            cut -= 1
            changed = True
            continue
        if not changed:
            break
    # Never compact only previous summary rows (repeated summary-of-summary).
    if cut > 0 and all(m.role == "system_summary" for m in messages[:cut]):
        while cut < total and messages[cut].role == "system_summary":
            cut += 1
        if cut < total:
            cut += 1
        while cut < total:
            if messages[cut].role == "tool":
                cut += 1
                continue
            prev = messages[cut - 1]
            if prev.role == "assistant" and prev.tool_calls:
                cut += 1
                continue
            break
    return cut


async def compact_session(
    session_id: str,
    provider,
    *,
    reason: str = "auto",
    keep_tail: int = 6,
) -> dict | None:
    """Compress older messages into an append-only system_summary message."""
    async with snapshot() as db:
        session = await db.get(AgentSession, session_id)
        if session is None:
            return None
        messages = list(
            await db.scalars(
                select(AgentMessage)
                .where(
                    AgentMessage.session_id == session_id,
                    AgentMessage.compacted.is_(False),
                )
                .order_by(AgentMessage.seq, AgentMessage.created, text("rowid"))
            )
        )
        summaries = [m for m in messages if m.role == "system_summary"]
        if summaries:
            messages = summaries + [
                m for m in messages if m.role != "system_summary"
            ]
        if len(messages) <= max(0, int(keep_tail)) + 2:
            return None
        cut = _safe_cut(messages, keep_tail)
        if cut <= 0:
            return None
        head = messages[:cut]
        if not any(m.role != "system_summary" for m in head):
            return None
        project_id = session.project_id

    transcript = _transcript_text(head)
    summary_text = ""
    usage: dict = {}
    error_text = ""
    try:
        async for event in provider.stream_turn(
            [{"text": COMPACT_SYSTEM_PROMPT, "cache": False}],
            [{"role": "user", "content": transcript}],
            [],
            tool_choice="none",
        ):
            if not isinstance(event, dict):
                continue
            typ = event.get("type")
            if typ == "text_delta":
                summary_text += str(event.get("text") or "")
            elif typ == "usage":
                usage = event.get("usage") or {}
    except Exception as exc:  # noqa: BLE001 - fallback must not block the loop
        error_text = str(exc)
    summary_text = summary_text.strip()
    if not summary_text:
        summary_text = _fallback_summary(head, reason)

    saved_tokens = max(
        0, estimate_tokens(transcript) - estimate_tokens(summary_text)
    )
    head_ids = [msg.id for msg in head]
    covers_until_seq = head[-1].seq
    model = getattr(provider, "model", "") or ""

    async with write() as db:
        rows_to_compact = list(
            await db.scalars(
                select(AgentMessage).where(AgentMessage.id.in_(head_ids))
            )
        )
        for msg in rows_to_compact:
            msg.compacted = True
        max_seq = await db.scalar(
            select(func.max(AgentMessage.seq)).where(
                AgentMessage.session_id == session_id
            )
        )
        next_seq = int(max_seq if max_seq is not None else -1) + 1
        summary_msg = AgentMessage(
            project_id=project_id,
            session_id=session_id,
            seq=next_seq,
            turn_id=head[-1].turn_id or "",
            role="system_summary",
            content=summary_text,
            meta={
                "compact_boundary": True,
                "covers_until_seq": covers_until_seq,
                "covers_from_seq": head[0].seq,
                "compacted_count": len(head),
                "reason": reason,
            },
            compacted=False,
        )
        db.add(summary_msg)
        await db.flush()
        db.add(
            Usage(
                project_id=project_id,
                task_id="",
                model=model,
                tokens=usage if isinstance(usage, dict) else {},
                elapsed=0,
                position=-1,
                error=error_text,
            )
        )
        session = await db.get(AgentSession, session_id)
        if session is not None:
            if isinstance(usage, dict):
                session.total_tokens = int(session.total_tokens or 0) + int(
                    usage.get("total_tokens") or 0
                )
            meta = dict(session.meta or {})
            meta.pop("fold_until_seq", None)
            meta["last_compact"] = {
                "covers_until_seq": covers_until_seq,
                "summary_message_id": summary_msg.id,
                "reason": reason,
            }
            session.meta = meta
            session.updated = now()
        return {
            "summary_message_id": summary_msg.id,
            "covers_until_seq": covers_until_seq,
            "saved_tokens": saved_tokens,
        }
