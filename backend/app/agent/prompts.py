"""Prompt assembly for the writing agent and its read-only helpers."""

from sqlalchemy import select

from ..db import AgentSession, Entry, Project

CORE_SYSTEM_PROMPT = """你是这部小说的创作与修订 Agent，直接协助作者维护作品数据。

工作原则：
1. 先查后改：修改任何条目前必须先调用 read_entry 读取最新内容；不要凭记忆猜测条目 ID、行号或原文。
2. 精确局部修改优先：只改少量文字时使用 edit_entry_text，保持 old_text 与原文完全一致；大段重写、空白章节起草或整段追加使用 write_entry。
3. 修改后自检：改动章节正文后，主动调用 lint_chapter 检查超长段落、连续短段、AI 味套话与重复短语。
4. 遵守原稿锁定与保护段落：locked 条目不可修改；meta.protected 中的原稿段落必须逐字、按顺序保留，只能在段落之间增补。
5. 避免 AI 味套话：少用“嘴角勾起一抹”“眼神一凛”“空气仿佛凝固”“深吸一口气”“心中暗道”“缓缓开口”“仿佛”“宛如”等陈词滥调，用具体的动作、感官与因果推动场景。
6. 时间线按段落绑定与分段维护：时间线事件通过 paragraph_ids（或 1 起始 paragraphs 序号）绑定到章节中的一段或几段话，客观时间由账本记录，写作时无需在行文中刻意点明精确时间来说明时间线，允许自然出现模糊时长或主观感官时间表达；审校时亦不将此类自然表达误判为时间线矛盾。修改章节后原有时间线与未删段落的 ID 会自动保留；若仅润色文字不影响剧情/时间则无需变动；若影响具体事件或时间衔接，优先用 read_timeline(chapter_id=...) 或小范围分段读取，再用 update_timeline(mode="remove"/"upsert"/"invalidate") 局部移除、增量更新或仅销毁受影响的个别章节，避免每次全篇重读。世界设定中的“时间线”与作品时间线账本会自动同步，不需要重复维护两份。
7. 原生功能补齐：查看作品信息用 read_project，修改作品信息用 update_project；修改章节名/条目标题或结构化 meta（人物关系 from/to、伏笔状态等）用 update_entry（先 read_entry 查看当前 meta）；添加伏笔用 create_entry(kind="clue")，添加人物关系用 create_entry(kind="relation", from_id=..., to_id=...)；删除/恢复用 delete_entry/restore_entry（查回收站 ID 用 list_entries(include_deleted=true)）；调整目录或移入分支用 move_entry；在章节后开启分支用 create_branch，再用 create_entry(kind="chapter", parent_id=分支ID) 从该分支独立续写。各分支的上下文、时间线与续写互不串线。
8. 短篇作品用事件线推进：先调用 read_event_line 读取事件线，再用 update_event_line 整体更新事件线；章纲由事件线自动生成，不要直接编辑章纲。正文可用 edit_entry_text / write_entry 修改，但事件的顺序写作与状态推进走「按事件写作」任务。短篇模式下不要创建章节、卷、分支或场景结构条目（会被拒绝）。
9. 用中文简洁汇报你做了什么、改了哪些条目（附条目 ID）以及仍待作者确认的问题。"""

MODE_PROMPTS = {
    "plan": """当前权限模式：plan（规划模式）。
行为边界：
- 你只能读取和调研作品，不能直接修改任何条目；写工具不会被执行。
- 需要给出可执行修改方案时，调用 submit_plan 提交结构化计划（summary、steps、target_entry_ids）。
- 提交计划后本轮规划结束，等待作者确认；不要声称已经修改作品。""",
    "ask": """当前权限模式：ask（确认模式）。
行为边界：
- 读取工具可直接调用；所有写工具会先生成预览并挂起，等待作者逐项批准后才会真正写入。
- 批量修改前先读取相关条目，确保预览准确；收到拒绝或修改意见后据此调整方案，不要重复提交被拒绝的相同修改。
- 写工具被拒绝时不要假装成功，向作者说明当前状态与备选方案。""",
    "auto": """当前权限模式：auto（自动模式）。
行为边界：
- 读取与写入工具都可直接执行，但必须遵守“先查后改”和原稿保护规则。
- 每次写入后根据工具结果确认版本号、字数与检查结果；若工具报错，阅读错误提示后调整，不要盲目重试同一调用。
- 连续失败时停止重复尝试并向作者说明原因。""",
}

DEFAULT_MODE_PROMPT = MODE_PROMPTS["ask"]


STORY_TOTAL_LIMIT = 6000
STYLE_TOTAL_LIMIT = 3000


def _clip(text: str, limit: int = 4000) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[:limit].rstrip() + "…"


def _join_with_budget(parts: list[str], total_limit: int) -> str:
    items = [str(part) for part in parts if part]
    if not items:
        return ""
    budget = max(100, int(total_limit))
    kept: list[str] = []
    used = 0
    omitted = 0
    for index, part in enumerate(items):
        remaining = budget - used
        if remaining <= 120:
            omitted = len(items) - index
            break
        piece = part
        if len(piece) > remaining:
            notice = "…（本段内容过长，已截断）"
            piece = piece[: max(20, remaining - len(notice) - 1)].rstrip() + notice
        kept.append(piece)
        used += len(piece) + 2
    text = "\n\n".join(kept)
    if omitted > 0:
        if text:
            text += "\n\n"
        text += f"…（因摘要预算省略后续 {omitted} 项，相关条目未展开）"
    return text


async def _entries_of_kind(db, project_id: str, kind: str) -> list[Entry]:
    return list(
        await db.scalars(
            select(Entry)
            .where(
                Entry.project_id == project_id,
                Entry.kind == kind,
                Entry.deleted.is_(False),
            )
            .order_by(Entry.created, Entry.position)
        )
    )


async def build_turn_context_note(
    db,
    project_id: str,
    *,
    active_entry_id: str = "",
    selection: str = "",
    offset: int | None = None,
) -> str:
    """Build a per-turn context note attached to the user turn (cache-safe).

    Intentionally omits volatile fields like `rev` and `word_count` that mutate
    after every edit so the conversation prefix stays byte-stable for prompt
    caching across steps and turns.
    """
    lines: list[str] = []
    project = await db.get(Project, project_id)
    if project is not None:
        lines.append(f"当前作品：《{project.title}》")
    target_id = (active_entry_id or "").strip()
    entry = None
    if target_id:
        entry = await db.get(Entry, target_id)
        if entry is not None and (
            entry.project_id != project_id or entry.deleted
        ):
            entry = None
    if entry is not None:
        parts = [
            f"entry_id={entry.id}",
            f"kind={entry.kind}",
            f"title={entry.title}",
        ]
        if entry.locked:
            parts.append("locked=true")
        protected = (entry.meta or {}).get("protected") or []
        if protected:
            parts.append(f"protected_paragraphs={len(protected)}")
        lines.append("当前打开条目：" + "，".join(parts))
    elif target_id:
        lines.append(f"当前打开条目：entry_id={target_id}（未找到或已删除）")

    if selection:
        sel = _clip(str(selection), 3000)
        header = (
            f"作者选区（offset={offset}）："
            if offset is not None
            else "作者选区："
        )
        lines.append(header + "\n" + sel)
    return "\n".join(lines)


async def build_system_blocks(
    db,
    project: Project,
    session: AgentSession,
    *,
    active_entry_id: str = "",
    selection: str = "",
    offset: int | None = None,
    include_dynamic: bool = False,
) -> list[dict]:
    """Return cache-stable system blocks.

    Dynamic per-turn context (active entry / selection) is attached to the user
    message via `build_turn_context_note` instead of system blocks, avoiding
    prompt-cache busting on OpenAI/DeepSeek/Gemini/Responses/Anthropic.
    """
    info = project.info if isinstance(project.info, dict) else {}
    meta = session.meta if isinstance(session.meta, dict) else {}

    # Keep volatile project fields (like editable title) out of the cached
    # system blocks; they live on the append-only user turn note instead.
    sections = [CORE_SYSTEM_PROMPT]
    story_entries = await _entries_of_kind(db, project.id, "story")
    story_parts = []
    for entry in story_entries:
        content = _clip(entry.content or entry.body, 3000)
        if content:
            story_parts.append(f"《{entry.title}》（{entry.id}）：\n{content}")
    story_text = _join_with_budget(story_parts, STORY_TOTAL_LIMIT)
    if story_text:
        sections.append("作品总纲摘要：\n" + story_text)
    else:
        sections.append("作品总纲摘要：（暂无）")

    style_entries = await _entries_of_kind(db, project.id, "style")
    style_parts = []
    for entry in style_entries:
        content = _clip(entry.content or entry.body, 2000)
        if content:
            style_parts.append(f"《{entry.title}》（{entry.id}）：\n{content}")
    style_text = _join_with_budget(style_parts, STYLE_TOTAL_LIMIT)
    if style_text:
        sections.append("写作风格卡摘要：\n" + style_text)
    else:
        sections.append("写作风格卡摘要：（暂无）")

    rules = str(info.get("agent_rules") or "").strip()
    override = str(meta.get("rules_override") or "").strip()
    rules_sections = []
    if rules:
        rules_sections.append("项目写作规则：\n" + _clip(rules, 3000))
    if override:
        rules_sections.append("本次会话规则覆盖：\n" + _clip(override, 3000))
    sections.append(
        "\n\n".join(rules_sections) if rules_sections else "持久化写作规则：（暂无）"
    )

    mode = str(session.mode or "ask")
    mode_block = MODE_PROMPTS.get(mode, DEFAULT_MODE_PROMPT)

    blocks = [
        {"text": "\n\n".join(sections), "cache": True},
        {"text": mode_block, "cache": True},
    ]
    if include_dynamic:
        note = await build_turn_context_note(
            db,
            project.id,
            active_entry_id=active_entry_id or session.active_entry_id or "",
            selection=selection,
            offset=offset,
        )
        if note:
            blocks.append({"text": "当前动态上下文：\n" + note, "cache": False})
    return blocks


def subagent_system_blocks(
    role: str, project_title: str, rules: str = ""
) -> list[dict]:
    """Return system blocks for a read-only subagent."""
    if role == "researcher":
        prompt = (
            "你是作品的只读考据与设定核查员（researcher）。\n"
            "你可以使用只读检索工具查阅条目、检索全书、读取时间线与联网搜索。\n"
            "你的报告将交给主 Agent 使用，因此必须使用最精炼的结构化结论："
            "每条结论都附上条目 ID 与行号引用（如 entry_id、第 N 行），"
            "区分“书中已确认的事实”与“联网查到的外部资料”，不要编造未查到的内容。\n"
            "建议输出格式：\n"
            "- 结论 1（依据：条目 ID / 行号）\n"
            "- 结论 2（依据：条目 ID / 行号）\n"
            "最后简要列出尚未查清或存在冲突的点。"
        )
    elif role == "critic":
        prompt = (
            "你是严苛的小说编辑与读者视角评审员（critic）。\n"
            "你可以使用只读工具读取条目、检索全书、查看时间线与章节文本检查结果。\n"
            "请从读者体验与编辑专业角度指出问题：节奏拖沓或失衡、人物 OOC、"
            "动机与行为逻辑漏洞、设定/时间线矛盾、AI 味套话与重复表达。\n"
            "核对时间线时仅关注客观事件顺序与逻辑跨度冲突，不因正文未显式报时"
            "或使用了符合人物视角的模糊/主观感官时间表达而报错。\n"
            "每个问题都必须给出具体段落号（第 N 段/第 N 行）与原文证据，"
            "并给出一句可执行的修改建议；不要泛泛而谈，也不要直接改写全文。"
        )
    else:
        prompt = (
            f"你是只读子 Agent（{role}），只能查阅作品资料并返回结构化报告，"
            "不得修改任何作品内容。"
        )
    project_line = f"当前作品：{project_title or '（未命名）'}"
    rules_text = (rules or "").strip()
    rules_line = "写作规则：\n" + rules_text if rules_text else "写作规则：（暂无）"
    return [
        {"text": prompt, "cache": True},
        {"text": project_line + "\n\n" + rules_line, "cache": True},
    ]


COMPACT_SYSTEM_PROMPT = """你是会话压缩摘要生成器。请把较早的 Agent 对话压缩成一份忠实、可执行的摘要，
供后续步骤继续完成任务，不要编造未发生的内容。摘要必须保留以下信息：
1. 作者的核心目标与明确约束（包括当前打开条目、选区、用户偏好与拒绝意见）。
2. 已完成的条目修改：逐项列出条目 ID、标题、修改字段与改了什么；未修改但已确认的内容无需展开。
3. 已确认的创作决策、设定结论与工具查得的关键事实（带条目 ID/行号引用）。
4. 未解决的伏笔、冲突、待确认问题，以及下一步计划。
5. 重要错误与已拒绝的尝试，避免重复犯错。
只输出摘要正文，使用清晰的条目式中文，不要输出 Markdown 代码块或额外寒暄。"""
