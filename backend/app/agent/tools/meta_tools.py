"""Subagent delegation and plan submission tools."""

import inspect

from ..types import (
    MAX_SUBAGENT_STEPS,
    ToolContext,
    err_result,
    ok_result,
)
from . import ToolSpec

SUBAGENT_ROLES = ("researcher", "critic")


async def spawn_subagent(
    db,
    ctx: ToolContext,
    role: str,
    task: str,
    max_steps: int = 6,
) -> dict:
    if role not in SUBAGENT_ROLES:
        return err_result(
            f"不支持的子 Agent 角色：{role}",
            hint="role 可用值：researcher、critic",
        )
    task = (task or "").strip() if isinstance(task, str) else ""
    if not task:
        return err_result("子 Agent 任务不能为空", hint="请描述需要子 Agent 完成的任务")
    try:
        steps = int(max_steps or 6)
    except (TypeError, ValueError):
        steps = 6
    steps = max(1, min(steps, MAX_SUBAGENT_STEPS))
    if ctx.subagent_runner is None:
        return err_result(
            "子 Agent 执行器未挂载",
            hint="当前运行环境尚未注入子 Agent 执行器",
        )
    try:
        result = ctx.subagent_runner(ctx, role, task, steps)
        if inspect.isawaitable(result):
            result = await result
    except Exception as exc:  # noqa: BLE001 - delegation failure returned to model
        return err_result(f"子 Agent 执行失败：{exc}", hint="请稍后重试或缩小任务范围")
    if isinstance(result, dict) and "ok" in result:
        return result
    if isinstance(result, str):
        summary = result[:200]
    else:
        summary = f"{role} 子 Agent 已完成"
    return ok_result(
        {
            "role": role,
            "task": task,
            "max_steps": steps,
            "result": result,
        },
        summary=summary,
    )


async def submit_plan(
    db,
    ctx: ToolContext,
    summary: str,
    steps: list[str],
    target_entry_ids: list[str] | None = None,
) -> dict:
    summary = (summary or "").strip() if isinstance(summary, str) else ""
    if not summary:
        return err_result("计划摘要不能为空", hint="请用 summary 概述整体计划")
    if not isinstance(steps, list) or not steps:
        return err_result("计划步骤不能为空", hint="请提供非空的 steps 列表")
    cleaned_steps = []
    for step in steps:
        text_value = str(step).strip() if step is not None else ""
        if not text_value:
            return err_result("计划步骤包含空内容", hint="每个步骤都需要具体描述")
        cleaned_steps.append(text_value)
    targets = target_entry_ids or []
    if not isinstance(targets, list):
        return err_result(
            "target_entry_ids 必须为字符串数组", hint="请传入条目 ID 列表"
        )
    targets = [str(item) for item in targets if str(item).strip()]
    plan = {
        "summary": summary,
        "steps": cleaned_steps,
        "target_entry_ids": targets,
    }
    return ok_result(plan, summary="计划已提交，等待作者审批")


SPECS = [
    ToolSpec(
        name="spawn_subagent",
        permission="read",
        description=(
            "委派只读子 Agent 执行调研或批评任务（researcher / critic），"
            "返回子 Agent 汇总文本。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "role": {
                    "type": "string",
                    "enum": ["researcher", "critic"],
                    "description": "子 Agent 角色",
                },
                "task": {"type": "string", "description": "交给子 Agent 的任务"},
                "max_steps": {
                    "type": "integer",
                    "description": "子 Agent 最大步数，1-8，默认 6",
                },
            },
            "required": ["role", "task"],
        },
        handler=spawn_subagent,
    ),
    ToolSpec(
        name="submit_plan",
        permission="plan",
        description=(
            "提交结构化执行计划，供 plan 模式结束规划并推送前端审批。"
            "summary 为整体摘要，steps 为有序步骤。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "计划整体摘要"},
                "steps": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "有序执行步骤",
                },
                "target_entry_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "计划涉及的条目 ID 列表",
                },
            },
            "required": ["summary", "steps"],
        },
        handler=submit_plan,
    ),
]
