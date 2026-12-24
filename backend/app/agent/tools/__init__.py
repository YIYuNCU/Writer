"""Tool registry and built-in writing tools for the agent loop."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException

from ..types import ToolContext, err_result, ok_result, truncate_tool_output

Permission = str


@dataclass
class ToolSpec:
    name: str
    permission: Permission  # "read" | "write" | "plan"
    description: str
    parameters: dict
    handler: Callable
    preview_handler: Callable | None = None


class ToolRegistry:
    def __init__(self, specs: Iterable[ToolSpec] | None = None):
        self._specs: dict[str, ToolSpec] = {}
        if specs:
            self.register_all(specs)

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._specs:
            raise ValueError(f"工具重复注册：{spec.name}")
        self._specs[spec.name] = spec

    def register_all(self, specs: Iterable[ToolSpec]) -> None:
        for spec in specs:
            self.register(spec)

    def get(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def __contains__(self, name: str) -> bool:
        return name in self._specs

    def __len__(self) -> int:
        return len(self._specs)

    def names(self) -> list[str]:
        return list(self._specs)

    def specs(
        self,
        allowed: Iterable[str] | None = None,
        permission: str | Iterable[str] | None = None,
    ) -> list[ToolSpec]:
        allow = set(allowed) if allowed is not None else None
        if isinstance(permission, str):
            permissions = {permission}
        elif permission is not None:
            permissions = set(permission)
        else:
            permissions = None
        result = []
        for spec in self._specs.values():
            if allow is not None and spec.name not in allow:
                continue
            if permissions is not None and spec.permission not in permissions:
                continue
            result.append(spec)
        return result

    def schemas(
        self,
        allowed: Iterable[str] | None = None,
        permission: str | Iterable[str] | None = None,
    ) -> list[dict]:
        """Export OpenAI-style function tool schemas."""
        return [
            {
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": spec.parameters,
                },
            }
            for spec in self.specs(allowed=allowed, permission=permission)
        ]

    # Alias kept for callers that prefer an explicit export name.
    export_schemas = schemas

    def _finalize(self, result: Any) -> dict:
        if not isinstance(result, dict) or "ok" not in result:
            result = ok_result(result)
        data, truncated = self._truncate_value(result.get("data"))
        if truncated and isinstance(data, dict):
            data["truncated"] = True
            data["output_truncated"] = True
        normalized = {
            "ok": bool(result.get("ok")),
            "data": data,
            "error": str(result.get("error") or ""),
            "hint": str(result.get("hint") or ""),
            "summary": truncate_tool_output(str(result.get("summary") or "")),
        }
        return normalized

    def _truncate_value(self, value: Any) -> tuple[Any, bool]:
        if isinstance(value, str):
            clipped = truncate_tool_output(value)
            return clipped, clipped != value
        if isinstance(value, dict):
            out = {}
            truncated = False
            for key, item in value.items():
                clipped, changed = self._truncate_value(item)
                out[key] = clipped
                truncated = truncated or changed
            return out, truncated
        if isinstance(value, list):
            out = []
            truncated = False
            for item in value:
                clipped, changed = self._truncate_value(item)
                out.append(clipped)
                truncated = truncated or changed
            return out, truncated
        return value, False

    async def execute(
        self,
        db,
        ctx: ToolContext,
        name: str,
        arguments: dict | None = None,
        *,
        preview: bool = False,
    ) -> dict:
        spec = self.get(name)
        if spec is None:
            return err_result(f"未知工具：{name}", hint="请检查工具名称")
        handler = spec.preview_handler if preview else spec.handler
        if handler is None:
            return err_result(
                f"工具 {name} 不支持预览", hint="请直接执行该工具"
            )
        args = dict(arguments or {})
        try:
            result = await handler(db, ctx, **args)
        except HTTPException as exc:
            return err_result(
                str(exc.detail),
                hint="操作被拒绝，请阅读错误详情后调整",
                data={"status_code": exc.status_code},
            )
        except TypeError as exc:
            return err_result(
                f"工具参数错误：{exc}",
                hint="请检查参数名称与类型是否符合 Schema",
            )
        except Exception as exc:  # noqa: BLE001 - tool errors return to the model
            return err_result(f"工具执行失败：{exc}", hint="请调整参数后重试")
        return self._finalize(result)


from . import edit_tools, meta_tools, read_tools, structure_tools, verify_tools


def default_registry() -> ToolRegistry:
    registry = ToolRegistry()
    for module in (
        read_tools,
        edit_tools,
        verify_tools,
        meta_tools,
        structure_tools,
    ):
        registry.register_all(module.SPECS)
    return registry


DEFAULT_REGISTRY = default_registry()

__all__ = [
    "DEFAULT_REGISTRY",
    "ToolRegistry",
    "ToolSpec",
    "default_registry",
]
