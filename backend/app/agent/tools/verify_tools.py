"""Local chapter lint and consistency-audit tools."""

from collections import Counter

from fastapi import HTTPException
from sqlalchemy import select, text

from ...db import ChapterTimeline, Entry
from ..types import ToolContext, err_result, ok_result
from . import ToolSpec

AI_TELLS = (
    "嘴角勾起一抹",
    "眼神一凛",
    "空气仿佛凝固",
    "深吸一口气",
    "心中暗道",
    "不由得",
    "竟然如此",
    "眼中闪过一丝",
    "嘴角微微上扬",
    "心头一震",
    "缓缓开口",
    "微微一愣",
    "一时之间",
    "不可思议",
    "仿佛在诉说",
    "宛如",
    "淡淡一笑",
    "眉头微皱",
    "沉默片刻",
    "叹了口气",
    "若有所思",
    "不易察觉",
    "心中一紧",
    "眼神一暗",
)

LONG_PARAGRAPH_CHARS = 400
SHORT_PARAGRAPH_CHARS = 30
SHORT_RUN_MIN = 5
REPEAT_PHRASE_LEN = 4
REPEAT_PHRASE_MIN = 5
REPEAT_TOP = 10

SKIP_CHARS = set(
    "，。！？；：、,.!?;:\"'“”‘’（）()《》〈〉【】[]{}…—－-·~～`"
    "\n\r\t \u3000"
)


def _repeat_phrases(body: str) -> list[dict]:
    clean = "".join(
        ch for ch in body if ch not in SKIP_CHARS and not ch.isspace()
    )
    if len(clean) < REPEAT_PHRASE_LEN:
        return []
    counter = Counter(
        clean[i : i + REPEAT_PHRASE_LEN]
        for i in range(len(clean) - REPEAT_PHRASE_LEN + 1)
    )
    repeated = [
        (phrase, count)
        for phrase, count in counter.items()
        if count >= REPEAT_PHRASE_MIN
    ]
    repeated.sort(key=lambda item: (-item[1], item[0]))
    return [
        {"phrase": phrase, "count": count}
        for phrase, count in repeated[:REPEAT_TOP]
    ]


def _ai_tells(body: str, lines: list[str]) -> list[dict]:
    hits = []
    for phrase in AI_TELLS:
        count = body.count(phrase)
        if not count:
            continue
        hit_lines = [
            index
            for index, line in enumerate(lines, 1)
            if phrase in line
        ]
        hits.append({"phrase": phrase, "count": count, "lines": hit_lines})
    return hits


def _short_runs(lines: list[str]) -> list[dict]:
    runs = []
    start = None
    count = 0
    for index, line in enumerate(lines, 1):
        text_value = line.strip()
        if text_value and len(text_value) <= SHORT_PARAGRAPH_CHARS:
            if start is None:
                start = index
                count = 0
            count += 1
            continue
        if start is not None and count >= SHORT_RUN_MIN:
            runs.append({"start": start, "end": index - 1, "count": count})
        start = None
        count = 0
    if start is not None and count >= SHORT_RUN_MIN:
        runs.append({"start": start, "end": len(lines), "count": count})
    return runs


def _protected_missing(body: str, protected: list) -> list:
    lines = body.split("\n")
    missing = []
    position = 0
    for paragraph in protected or []:
        try:
            position = lines.index(paragraph, position) + 1
        except ValueError:
            missing.append(paragraph)
    return missing


async def _lint_entry(db, ctx: ToolContext, entry_id: str):
    entry = await db.get(Entry, entry_id)
    if entry is None or entry.project_id != ctx.project_id or entry.deleted:
        return None, err_result(
            "条目不存在", hint="请先调用 list_entries 确认条目"
        )
    if entry.kind != "chapter":
        return None, err_result(
            "仅章节可执行文本检查", hint="请选择 chapter 类型条目"
        )
    body = entry.body or ""
    lines = body.split("\n") if body else []
    non_empty = [line for line in lines if line.strip()]
    long_paragraphs = [
        {"line": index, "length": len(line.strip())}
        for index, line in enumerate(lines, 1)
        if len(line.strip()) > LONG_PARAGRAPH_CHARS
    ]
    protected = list((entry.meta or {}).get("protected") or [])
    missing_protected = _protected_missing(body, protected)
    timeline = await db.scalar(
        select(ChapterTimeline.id)
        .where(
            ChapterTimeline.project_id == ctx.project_id,
            ChapterTimeline.chapter_id == entry.id,
            ChapterTimeline.status != "stale",
        )
        .order_by(ChapterTimeline.created.desc(), text("rowid desc"))
        .limit(1)
    )
    data = {
        "entry_id": entry.id,
        "title": entry.title,
        "rev": entry.rev,
        "word_count": entry.word_count,
        "paragraph_count": len(non_empty),
        "total_lines": len(lines),
        "long_paragraphs": long_paragraphs,
        "short_paragraph_runs": _short_runs(lines),
        "ai_tells": _ai_tells(body, lines),
        "repeated_phrases": _repeat_phrases(body),
        "protected_count": len(protected),
        "protected_missing": missing_protected,
        "protected_ok": not missing_protected,
        "has_timeline": timeline is not None,
    }
    return entry, data


async def lint_chapter(db, ctx: ToolContext, entry_id: str) -> dict:
    entry, data = await _lint_entry(db, ctx, entry_id)
    if entry is None:
        return data
    issues = []
    if data["long_paragraphs"]:
        issues.append(f"超长段落 {len(data['long_paragraphs'])} 处")
    if data["short_paragraph_runs"]:
        issues.append(f"连续短段 {len(data['short_paragraph_runs'])} 处")
    if data["ai_tells"]:
        issues.append(f"AI 味套话 {len(data['ai_tells'])} 种")
    if data["repeated_phrases"]:
        issues.append(f"高频重复短语 {len(data['repeated_phrases'])} 处")
    if not data["protected_ok"]:
        issues.append("原稿保护段落缺失")
    summary = (
        f"「{entry.title}」检查完成："
        + ("，".join(issues) if issues else "未发现明显问题")
    )
    return ok_result(data, summary=summary)


async def run_consistency_audit(
    db, ctx: ToolContext, entry_id: str, focus: str = ""
) -> dict:
    entry = await db.get(Entry, entry_id)
    if entry is None or entry.project_id != ctx.project_id or entry.deleted:
        return err_result("条目不存在", hint="请先调用 list_entries 确认条目")
    if entry.kind != "chapter":
        return err_result(
            "仅章节可执行一致性审校", hint="请选择 chapter 类型条目"
        )
    if ctx.audit_runner is not None:
        try:
            result = await ctx.audit_runner(ctx, entry_id, focus)
        except HTTPException as exc:
            return err_result(str(exc.detail), hint="审校子流程被拒绝")
        if isinstance(result, dict) and "ok" in result:
            return result
        return ok_result(
            {
                "entry_id": entry_id,
                "title": entry.title,
                "focus": focus,
                "result": result,
            },
            summary="一致性审校完成",
        )
    _, lint_data = await _lint_entry(db, ctx, entry_id)
    message = (
        "一致性审校子流程尚未接入，已返回本地章节检查结果；"
        "后续版本将由审校子 Agent 提供跨章节一致性分析。"
    )
    return ok_result(
        {
            "degraded": True,
            "entry_id": entry_id,
            "title": entry.title,
            "focus": focus,
            "message": message,
            "lint": lint_data,
        },
        summary=message,
    )


SPECS = [
    ToolSpec(
        name="lint_chapter",
        permission="read",
        description=(
            "对章节做纯本地文本检查：字数、超长段、连续短段、AI 味套话、"
            "高频重复短语、原稿保护状态与时间线存在性。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "entry_id": {"type": "string", "description": "章节条目 ID"}
            },
            "required": ["entry_id"],
        },
        handler=lint_chapter,
    ),
    ToolSpec(
        name="run_consistency_audit",
        permission="read",
        description=(
            "运行章节一致性审校。若审校子流程未挂载，则返回本地检查结果"
            "与降级提示。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "entry_id": {"type": "string", "description": "章节条目 ID"},
                "focus": {
                    "type": "string",
                    "description": "可选关注点，例如人物、时间线或伏笔",
                },
            },
            "required": ["entry_id"],
        },
        handler=run_consistency_audit,
    ),
]
