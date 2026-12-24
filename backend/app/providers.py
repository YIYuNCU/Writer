import asyncio
import json
import re
from collections.abc import AsyncIterator
from typing import Literal
from urllib.parse import quote, urlsplit

import httpx
import keyring
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import select

from .db import Profile, Project, Session, check, get, uid, write
from .jsonutil import extract_json

router = APIRouter(prefix="/llm/profiles")
SERVICE = "Writer.Local"
HTTPS_HOSTS = {
    "api.deepseek.com",
    "api.openai.com",
    "api.anthropic.com",
    "generativelanguage.googleapis.com",
    "api.xiaomimimo.com",
    "mimo.mi.com",
}


def api_root(url: str) -> str:
    # Upgrade known official roots before sending credentials, never follow redirects.
    parsed = urlsplit(url.strip().rstrip("/"))
    if parsed.scheme == "http" and parsed.netloc.lower() in HTTPS_HOSTS:
        parsed = parsed._replace(scheme="https")
    return parsed.geturl()


class Settings(BaseModel):
    name: str = Field(min_length=1)
    protocol: Literal["openai", "compatible", "responses", "anthropic", "gemini"]
    base_url: str
    model: str = Field(min_length=1)
    api_key: SecretStr | None = None
    context: int = Field(32768, ge=1024)
    max_tokens: int = Field(4096, ge=64)
    temperature: float = Field(0.8, ge=0, le=2)
    timeout: int = Field(120, ge=1, le=3600)
    retries: int = Field(1, ge=0, le=5)
    concurrency: int = Field(5, ge=1, le=32)
    extra: dict = {}
    native_json: bool = True
    native_tools: bool = True


class ModelError(Exception):
    pass


def upstream_error(exc: httpx.HTTPError) -> ModelError:
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        hint = {
            400: "请检查模型名称和请求参数",
            401: "请检查 API Key 是否有效",
            402: "请检查余额和额度",
            403: "请检查 API Key 的访问权限",
            404: "请检查 API 根地址、接口路径和模型名称",
            429: "请求受限，请检查额度或稍后重试",
        }.get(status, "请检查服务状态或请求参数")
        if 300 <= status < 400:
            hint = "请求被重定向，请填写最终 API 根地址并检查 HTTPS"
        return ModelError(f"模型服务 HTTP {status}，{hint}")
    if isinstance(exc, httpx.TimeoutException):
        return ModelError("模型服务请求超时，请检查网络或超时设置")
    if isinstance(exc, httpx.ProxyError):
        return ModelError("无法连接代理，请检查代理设置")
    if isinstance(exc, httpx.ConnectError):
        return ModelError("无法连接模型服务，请检查地址、网络和 HTTPS 证书")
    return ModelError("模型服务连接中断，请检查网络或服务状态")


def normalize_usage(raw, protocol):
    if not isinstance(raw, dict) or not raw:
        return {}
    get = raw.get

    def number(value):
        return value if isinstance(value, (int, float)) and value >= 0 else 0

    if protocol == "gemini":
        inp = number(get("promptTokenCount"))
        out = number(get("candidatesTokenCount"))
        total = number(get("totalTokenCount")) or inp + out
        cache_read = number(get("cachedContentTokenCount"))
        cache_write = 0
    elif protocol == "anthropic":
        uncached = number(get("input_tokens"))
        cache_read = number(get("cache_read_input_tokens"))
        cache_write = number(get("cache_creation_input_tokens"))
        inp = uncached + cache_read + cache_write
        out = number(get("output_tokens"))
        total = inp + out
    elif protocol == "responses":
        inp = number(get("input_tokens"))
        out = number(get("output_tokens"))
        total = number(get("total_tokens")) or inp + out
        details = get("input_tokens_details") or {}
        cache_read = number(details.get("cached_tokens"))
        cache_write = 0
    else:
        inp = number(get("prompt_tokens"))
        out = number(get("completion_tokens"))
        total = number(get("total_tokens")) or inp + out
        details = get("prompt_tokens_details") or {}
        cache_read = number(details.get("cached_tokens"))
        if not cache_read:
            cache_read = number(get("prompt_cache_hit_tokens"))
        if not cache_read:
            cache_read = number(get("cache_read_input_tokens"))
        cache_write = number(get("cache_creation_input_tokens"))
    return {
        "input_tokens": inp,
        "output_tokens": out,
        "total_tokens": total,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "cache_hit": bool(cache_read),
    }


_http_client = None
_http_loop = None


def _shared_client():
    global _http_client, _http_loop
    loop = asyncio.get_running_loop()
    if _http_client is None or _http_client.is_closed or _http_loop is not loop:
        _http_client = httpx.AsyncClient(
            timeout=None,
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=24),
        )
        _http_loop = loop
    return _http_client


async def close_http_client():
    global _http_client, _http_loop
    client = _http_client
    _http_client = None
    _http_loop = None
    if client is not None and not client.is_closed:
        await client.aclose()


_FALLBACK_CALL_RE = re.compile(
    r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL | re.IGNORECASE
)


def parse_fallback_tool_calls(text: str) -> tuple[str, list[dict]]:
    source = text if isinstance(text, str) else str(text or "")
    calls = []
    for match in _FALLBACK_CALL_RE.finditer(source):
        inner = match.group(1).strip()
        if not inner:
            continue
        data = extract_json(inner)
        name = ""
        arguments = {}
        raw_arguments = ""
        parse_error = ""
        if isinstance(data, dict):
            fn = data.get("function") if isinstance(data.get("function"), dict) else data
            raw_name = fn.get("name", data.get("name", ""))
            name = raw_name if isinstance(raw_name, str) else ""
            raw = fn.get("arguments", fn.get("parameters", fn.get("input")))
            if raw is None:
                raw_arguments = "{}"
            elif isinstance(raw, dict):
                arguments = raw
                raw_arguments = json.dumps(raw, ensure_ascii=False)
            elif isinstance(raw, str):
                raw_arguments = raw
                parsed = extract_json(raw)
                if isinstance(parsed, dict):
                    arguments = parsed
                elif raw.strip():
                    parse_error = "参数 JSON 解析失败"
                else:
                    raw_arguments = "{}"
            else:
                raw_arguments = json.dumps(raw, ensure_ascii=False)
                parse_error = "参数 JSON 解析失败"
        else:
            raw_arguments = inner
            parse_error = "参数 JSON 解析失败"
        call = {
            "id": f"call_{uid()[:12]}",
            "name": name,
            "arguments": arguments,
            "raw_arguments": raw_arguments,
        }
        if parse_error:
            call["parse_error"] = parse_error
        calls.append(call)
    cleaned = _FALLBACK_CALL_RE.sub("", source)
    cleaned = re.sub(r"```[^\n`]*\n?\s*```", "", cleaned)
    return cleaned.strip(), calls


def _coerce_arguments(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        parsed = extract_json(value)
        if isinstance(parsed, dict):
            return parsed
    return {}


def _tool_instruction_text(tools):
    lines = [
        "你可以调用以下工具。需要调用工具时，请在回复中输出一个或多个工具调用块，格式为：",
        '<tool_call>{"name":"工具名","arguments":{...}}</tool_call>',
        "工具列表（JSON Schema）：",
    ]
    for t in tools:
        lines.append(
            json.dumps(
                {
                    "name": t.get("name", ""),
                    "description": t.get("description", ""),
                    "parameters": t.get("parameters") or {},
                },
                ensure_ascii=False,
            )
        )
    lines.append("arguments 必须是符合对应 schema 的 JSON 对象；不需要工具时直接正常回答。")
    return "\n".join(lines)


def _fallback_messages(messages):
    converted = []
    for m in messages:
        role = m.get("role")
        if role == "assistant":
            parts = []
            content = m.get("content")
            if isinstance(content, str) and content:
                parts.append(content)
            for tc in m.get("tool_calls") or []:
                args = _coerce_arguments(tc.get("arguments"))
                payload = {"name": tc.get("name", ""), "arguments": args}
                parts.append(
                    "<tool_call>"
                    + json.dumps(payload, ensure_ascii=False)
                    + "</tool_call>"
                )
            converted.append({"role": "assistant", "content": "\n".join(parts)})
        elif role == "tool":
            name = m.get("name") or ""
            call_id = m.get("tool_call_id") or ""
            header = f"工具 {name} 的结果" if name else "工具结果"
            if call_id:
                header += f"（{call_id}）"
            converted.append(
                {
                    "role": "user",
                    "content": f"{header}：\n{m.get('content', '')}",
                }
            )
        else:
            converted.append(
                {"role": role if role else "user", "content": m.get("content", "")}
            )
    return converted


def _tool_call_event(call_id, name, raw):
    if isinstance(raw, str):
        raw_arguments = raw
    elif raw is None:
        raw_arguments = ""
    else:
        raw_arguments = json.dumps(raw, ensure_ascii=False)
    arguments = {}
    parse_error = ""
    if raw_arguments.strip():
        try:
            parsed = json.loads(raw_arguments)
        except ValueError:
            parse_error = "参数 JSON 解析失败"
        else:
            if isinstance(parsed, dict):
                arguments = parsed
            else:
                parse_error = "参数 JSON 解析失败"
    return {
        "type": "tool_call",
        "id": call_id or f"call_{uid()[:12]}",
        "name": name or "",
        "arguments": arguments,
        "raw_arguments": raw_arguments,
        "parse_error": parse_error,
    }


class _OpenAITurn:
    def __init__(self, provider):
        self.p = provider
        self.tools = {}
        self.usage = {}
        self.reason = None

    def _emit_calls(self):
        events = []
        for idx in sorted(self.tools):
            entry = self.tools[idx]
            if not (entry["id"] or entry["name"] or entry["raw"]):
                continue
            events.append(
                _tool_call_event(entry["id"], entry["name"], entry["raw"])
            )
        self.tools.clear()
        return events

    def feed(self, d):
        events = []
        if d.get("error"):
            raise ModelError("模型报错或未完整生成")
        for choice in d.get("choices") or []:
            delta = choice.get("delta") or {}
            reasoning = delta.get("reasoning_content")
            if not reasoning:
                reasoning = delta.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                events.append({"type": "reasoning_delta", "text": reasoning})
            content = delta.get("content")
            if isinstance(content, str) and content:
                events.append({"type": "text_delta", "text": content})
            for tc in delta.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                idx = tc.get("index", 0)
                entry = self.tools.setdefault(
                    idx, {"id": "", "name": "", "raw": ""}
                )
                if tc.get("id"):
                    entry["id"] = str(tc["id"])
                fn = tc.get("function") or {}
                if isinstance(fn.get("name"), str) and fn["name"]:
                    entry["name"] += fn["name"]
                args = fn.get("arguments")
                if isinstance(args, str):
                    entry["raw"] += args
                elif isinstance(args, dict):
                    entry["raw"] = json.dumps(args, ensure_ascii=False)
            if choice.get("finish_reason"):
                self.reason = choice["finish_reason"]
                events.extend(self._emit_calls())
        return events

    def flush(self):
        return self._emit_calls()


class _AnthropicTurn:
    def __init__(self, provider):
        self.p = provider
        self.blocks = {}
        self.usage = {}
        self.reason = None

    def feed(self, d):
        events = []
        typ = d.get("type", "")
        if d.get("error") or typ == "error":
            raise ModelError("模型报错或未完整生成")
        if typ == "message_start":
            msg = d.get("message") or {}
            if msg.get("usage"):
                self.usage = self.p.merge_usage(self.usage, msg["usage"])
        elif typ == "content_block_start":
            idx = d.get("index", len(self.blocks))
            block = d.get("content_block") or {}
            btype = block.get("type", "")
            entry = {
                "type": btype,
                "id": block.get("id", ""),
                "name": block.get("name", ""),
                "raw": "",
            }
            if btype == "tool_use" and isinstance(block.get("input"), dict):
                if block["input"]:
                    entry["raw"] = json.dumps(
                        block["input"], ensure_ascii=False
                    )
            elif btype == "text" and block.get("text"):
                events.append({"type": "text_delta", "text": block["text"]})
            elif btype == "thinking":
                thinking = str(block.get("thinking") or "")
                entry["thinking"] = thinking
                entry["signature"] = str(block.get("signature") or "")
                if thinking:
                    events.append(
                        {"type": "reasoning_delta", "text": thinking}
                    )
            elif btype == "redacted_thinking":
                entry["data"] = str(block.get("data") or "")
            self.blocks[idx] = entry
        elif typ == "content_block_delta":
            idx = d.get("index", 0)
            delta = d.get("delta") or {}
            dtype = delta.get("type", "")
            block = self.blocks.setdefault(
                idx, {"type": "", "id": "", "name": "", "raw": ""}
            )
            if dtype == "text_delta":
                text = delta.get("text", "")
                if text:
                    events.append({"type": "text_delta", "text": text})
            elif dtype == "thinking_delta":
                thinking = delta.get("thinking") or delta.get("text") or ""
                if thinking:
                    block["thinking"] = str(block.get("thinking") or "") + thinking
                    events.append(
                        {"type": "reasoning_delta", "text": thinking}
                    )
            elif dtype == "signature_delta":
                signature = delta.get("signature") or delta.get("thinking") or ""
                if isinstance(signature, str) and signature:
                    block["signature"] = (
                        str(block.get("signature") or "") + signature
                    )
            elif dtype == "input_json_delta":
                partial = delta.get("partial_json") or delta.get("input_json")
                if isinstance(partial, str) and partial:
                    block["raw"] += partial
            elif dtype != "signature_delta":
                text = delta.get("text")
                if isinstance(text, str) and text:
                    events.append({"type": "text_delta", "text": text})
        elif typ == "content_block_stop":
            idx = d.get("index", 0)
            block = self.blocks.pop(idx, None)
            if block and block.get("type") == "tool_use":
                events.append(
                    _tool_call_event(
                        block.get("id", ""),
                        block.get("name", ""),
                        block.get("raw", ""),
                    )
                )
            elif block and block.get("type") == "thinking" and block.get("signature"):
                events.append(
                    {
                        "type": "thinking_block",
                        "block": {
                            "type": "thinking",
                            "thinking": str(block.get("thinking") or ""),
                            "signature": str(block["signature"]),
                        },
                    }
                )
            elif block and block.get("type") == "redacted_thinking" and block.get("data"):
                events.append(
                    {
                        "type": "thinking_block",
                        "block": {
                            "type": "redacted_thinking",
                            "data": str(block["data"]),
                        },
                    }
                )
        elif typ == "message_delta":
            delta = d.get("delta") or {}
            if delta.get("stop_reason"):
                self.reason = delta["stop_reason"]
            if d.get("usage"):
                self.usage = self.p.merge_usage(self.usage, d["usage"])
        return events

    def flush(self):
        events = []
        for idx in sorted(self.blocks):
            block = self.blocks[idx]
            if block.get("type") == "tool_use":
                events.append(
                    _tool_call_event(
                        block.get("id", ""),
                        block.get("name", ""),
                        block.get("raw", ""),
                    )
                )
            elif block.get("type") == "thinking" and block.get("signature"):
                events.append(
                    {
                        "type": "thinking_block",
                        "block": {
                            "type": "thinking",
                            "thinking": str(block.get("thinking") or ""),
                            "signature": str(block["signature"]),
                        },
                    }
                )
            elif block.get("type") == "redacted_thinking" and block.get("data"):
                events.append(
                    {
                        "type": "thinking_block",
                        "block": {
                            "type": "redacted_thinking",
                            "data": str(block["data"]),
                        },
                    }
                )
        self.blocks.clear()
        return events


class _GeminiTurn:
    def __init__(self, provider):
        self.p = provider
        self.usage = {}
        self.reason = None

    def feed(self, d):
        events = []
        if d.get("error"):
            raise ModelError("模型报错或未完整生成")
        if d.get("usageMetadata"):
            self.usage = self.p.merge_usage(self.usage, d["usageMetadata"])
        for cand in d.get("candidates") or []:
            if cand.get("finishReason"):
                self.reason = cand["finishReason"]
            content = cand.get("content") or {}
            for part in content.get("parts") or []:
                if not isinstance(part, dict):
                    continue
                text = part.get("text")
                if part.get("thought"):
                    if isinstance(text, str) and text:
                        events.append(
                            {"type": "reasoning_delta", "text": text}
                        )
                    continue
                fc = part.get("functionCall")
                if isinstance(fc, dict):
                    raw = fc.get("args", {})
                    call_id = fc.get("id") or f"call_{uid()[:12]}"
                    event = _tool_call_event(
                        call_id, fc.get("name", ""), raw
                    )
                    signature = part.get("thoughtSignature") or part.get(
                        "thought_signature"
                    )
                    if isinstance(signature, str) and signature:
                        event["thought_signature"] = signature
                    events.append(event)
                    continue
                if isinstance(text, str) and text:
                    events.append({"type": "text_delta", "text": text})
        return events

    def flush(self):
        return []


class _ResponsesTurn:
    def __init__(self, provider):
        self.p = provider
        self.usage = {}
        self.reason = None
        self.tools = {}
        self._next = 0
        self._by_item = {}
        self._by_out = {}

    def _entry(self, item_id=None, output_index=None):
        key = self._by_item.get(item_id) if item_id else None
        if key is None and output_index is not None:
            key = self._by_out.get(output_index)
        if key is None:
            key = self._next
            self._next += 1
            self.tools[key] = {
                "id": "",
                "name": "",
                "raw": "",
                "emitted": False,
            }
        if item_id:
            self._by_item[item_id] = key
        if output_index is not None:
            self._by_out[output_index] = key
        return self.tools[key]

    @staticmethod
    def _update(entry, item):
        if item.get("call_id"):
            entry["id"] = item["call_id"]
        elif item.get("id"):
            entry["id"] = item["id"]
        if item.get("name"):
            entry["name"] = item["name"]
        if isinstance(item.get("arguments"), str) and item["arguments"]:
            entry["raw"] = item["arguments"]

    def _emit(self, entry):
        if entry["emitted"]:
            return None
        entry["emitted"] = True
        return _tool_call_event(entry["id"], entry["name"], entry["raw"])

    def feed(self, d):
        events = []
        typ = d.get("type", "")
        if d.get("error") or typ in ("error", "response.failed", "response.incomplete"):
            raise ModelError("模型报错或未完整生成")
        if typ == "response.output_text.delta":
            text = d.get("delta")
            if isinstance(text, str) and text:
                events.append({"type": "text_delta", "text": text})
        elif typ in (
            "response.reasoning_text.delta",
            "response.reasoning.delta",
            "response.reasoning_summary_text.delta",
        ):
            text = d.get("delta")
            if isinstance(text, str) and text:
                events.append({"type": "reasoning_delta", "text": text})
        elif typ == "response.output_item.added":
            item = d.get("item") or {}
            if item.get("type") == "function_call":
                entry = self._entry(item.get("id"), d.get("output_index"))
                self._update(entry, item)
        elif typ == "response.function_call_arguments.delta":
            entry = self._entry(d.get("item_id"), d.get("output_index"))
            delta = d.get("delta")
            if isinstance(delta, str):
                entry["raw"] += delta
        elif typ == "response.function_call_arguments.done":
            entry = self._entry(d.get("item_id"), d.get("output_index"))
            if isinstance(d.get("arguments"), str) and d["arguments"]:
                entry["raw"] = d["arguments"]
        elif typ == "response.output_item.done":
            item = d.get("item") or {}
            if item.get("type") == "function_call":
                entry = self._entry(item.get("id"), d.get("output_index"))
                self._update(entry, item)
                event = self._emit(entry)
                if event:
                    events.append(event)
        elif typ == "response.completed":
            resp = d.get("response") or {}
            if resp.get("usage"):
                self.usage = self.p.merge_usage(self.usage, resp["usage"])
            status = resp.get("status")
            self.reason = "stop" if status in (None, "completed") else status
            for idx, item in enumerate(resp.get("output") or []):
                if not isinstance(item, dict) or item.get("type") != "function_call":
                    continue
                entry = self._entry(item.get("id"), idx)
                self._update(entry, item)
                event = self._emit(entry)
                if event:
                    events.append(event)
        return events

    def flush(self):
        events = []
        for key in sorted(self.tools):
            entry = self.tools[key]
            if not entry["emitted"] and (
                entry["id"] or entry["name"] or entry["raw"]
            ):
                event = self._emit(entry)
                if event:
                    events.append(event)
        return events


def _turn_parser(provider):
    if provider.protocol == "anthropic":
        return _AnthropicTurn(provider)
    if provider.protocol == "gemini":
        return _GeminiTurn(provider)
    if provider.protocol == "responses":
        return _ResponsesTurn(provider)
    return _OpenAITurn(provider)


REASONING_EFFORTS = ("", "none", "low", "medium", "high")
_THINKING_BUDGETS = {
    "low": 1024,
    "medium": 4096,
    "high": 10240,
}


def normalize_reasoning_effort(value: str | None) -> str:
    raw = str(value or "").strip().lower()
    if raw in ("", "default", "auto"):
        return ""
    if raw in ("off", "disabled", "none", "minimal"):
        return "none"
    if raw in ("low", "medium", "high"):
        return raw
    return ""


class Provider:
    def __init__(self, p):
        self.s = p.settings
        self.protocol = self.s["protocol"]
        self.base = api_root(self.s["base_url"])
        self.model = self.s["model"]
        self.headers = {}
        if p.has_key:
            try:
                key = keyring.get_password(SERVICE, p.id)
            except Exception:
                raise ModelError("系统凭据不可用")
            if not key:
                raise ModelError("请重新设置密钥")
            self.headers = {"Authorization": "Bearer " + key}
            if self.protocol == "anthropic":
                self.headers = {"x-api-key": key}
            if self.protocol == "gemini":
                self.headers = {"x-goog-api-key": key}
        if self.protocol == "anthropic":
            self.headers["anthropic-version"] = "2023-06-01"

    def capabilities(self):
        return {
            "json": self.s["native_json"] and self.protocol != "anthropic",
            "stream": True,
            "tools": bool(self.s.get("native_tools", True)),
        }

    def request(self, prompt, structured=False, stream=True):
        native = structured and self.capabilities()["json"]
        temp = self.s["temperature"]
        n = self.s["max_tokens"]
        body = dict(model=self.model, temperature=temp, stream=stream)
        parts = bool(getattr(prompt, "parts", False))
        bible = getattr(prompt, "bible", "") if parts else ""
        rules = getattr(prompt, "rules", "") if parts else ""
        dynamic = getattr(prompt, "dynamic", "") if parts else ""
        stable = "\n\n".join(p for p in (bible, rules) if p)
        if self.protocol == "gemini":
            path = (
                "models/"
                + quote(self.model.removeprefix("models/"), safe="")
                + (":streamGenerateContent?alt=sse" if stream else ":generateContent")
            )
            cfg = dict(temperature=temp, maxOutputTokens=n)
            if native:
                cfg["responseMimeType"] = "application/json"
            body = {
                "contents": [
                    {
                        "role": "user",
                        "parts": [{"text": dynamic if parts else str(prompt)}],
                    }
                ],
                "generationConfig": cfg,
            }
            if parts and stable:
                body["systemInstruction"] = {
                    "parts": [
                        {"text": p} for p in (bible, rules) if p
                    ]
                }
        elif self.protocol == "responses":
            path = "responses"
            body.update(
                input=dynamic if parts else str(prompt),
                max_output_tokens=n,
                store=False,
            )
            if parts and stable:
                body["instructions"] = stable
            if native:
                body["text"] = {"format": {"type": "json_object"}}
        else:
            path = "messages" if self.protocol == "anthropic" else "chat/completions"
            if parts and self.protocol == "anthropic":
                system = []
                if bible:
                    system.append(
                        {
                            "type": "text",
                            "text": bible,
                            "cache_control": {"type": "ephemeral"},
                        }
                    )
                if rules:
                    system.append(
                        {
                            "type": "text",
                            "text": rules,
                            "cache_control": {"type": "ephemeral"},
                        }
                    )
                messages = [{"role": "user", "content": dynamic or " "}]
                if system:
                    body["system"] = system
                body["messages"] = messages
            elif parts and self.protocol == "openai":
                messages = []
                if stable:
                    messages.append({"role": "system", "content": stable})
                messages.append({"role": "user", "content": dynamic or " "})
                body["messages"] = messages
            else:
                # OpenAI-compatible endpoints vary in system-role support; the
                # single user message still preserves the stable prefix.
                body["messages"] = [{"role": "user", "content": str(prompt)}]
            body[
                "max_completion_tokens" if self.protocol == "openai" else "max_tokens"
            ] = n
            if native:
                body["response_format"] = {"type": "json_object"}
            if self.protocol == "openai" and stream:
                body["stream_options"] = {"include_usage": True}
        return self.base + "/" + path, body | self.s["extra"]

    def _apply_reasoning_effort(self, body: dict, effort: str) -> None:
        effort = normalize_reasoning_effort(effort)
        if not effort:
            return
        if self.protocol == "openai":
            body["reasoning_effort"] = effort
            return
        if self.protocol == "compatible":
            host = urlsplit(self.base).netloc.lower()
            model_lower = str(self.model or "").lower()
            if "deepseek.com" in host:
                body["thinking"] = {
                    "type": "disabled" if effort == "none" else "enabled"
                }
            elif "xiaomimimo.com" in host or "mimo.mi.com" in host:
                if effort == "none":
                    body["thinking"] = {"type": "disabled"}
                else:
                    body["thinking"] = {"type": "enabled"}
                    body["reasoning_effort"] = effort
            elif model_lower.startswith("deepseek") and "openrouter" not in host:
                body["thinking"] = {
                    "type": "disabled" if effort == "none" else "enabled"
                }
            else:
                body["reasoning_effort"] = effort
            return
        if self.protocol == "responses":
            body["reasoning"] = {"effort": effort}
            return
        if self.protocol == "anthropic":
            if effort == "none":
                body["thinking"] = {"type": "disabled"}
                return
            budget = _THINKING_BUDGETS[effort]
            cur_max = int(body.get("max_tokens") or 0)
            if cur_max <= budget:
                body["max_tokens"] = budget + max(1024, cur_max)
            # Anthropic requires temperature to be 1 (or omitted) when thinking is enabled.
            if body.get("temperature") != 1:
                body.pop("temperature", None)
            body["thinking"] = {"type": "enabled", "budget_tokens": budget}
            return
        if self.protocol == "gemini":
            gen_cfg = body.setdefault("generationConfig", {})
            if effort == "none":
                gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
            else:
                gen_cfg["thinkingConfig"] = {
                    "thinkingBudget": _THINKING_BUDGETS[effort],
                    "includeThoughts": True,
                }

    def build_turn_request(
        self,
        system_blocks: list[dict],
        messages: list[dict],
        tools: list[dict],
        tool_choice: str = "auto",
        stream: bool = True,
        reasoning_effort: str = "",
    ) -> tuple[str, dict]:
        fallback = bool(tools) and not self.capabilities()["tools"]
        sys_blocks = [
            b
            for b in (system_blocks or [])
            if isinstance(b, dict) and b.get("text")
        ]
        msgs = list(messages or [])
        req_tools = list(tools or [])
        if fallback:
            sys_blocks = sys_blocks + [
                {"text": _tool_instruction_text(req_tools), "cache": False}
            ]
            msgs = _fallback_messages(msgs)
            req_tools = []
        temp = self.s["temperature"]
        n = self.s["max_tokens"]
        parameters_default = {"type": "object", "properties": {}}
        if self.protocol in ("openai", "compatible"):
            url = self.base + "/chat/completions"
            out_msgs = []
            system_text = "\n\n".join(b["text"] for b in sys_blocks)
            if system_text:
                out_msgs.append({"role": "system", "content": system_text})
            for m in msgs:
                role = m.get("role")
                if role == "assistant":
                    tc_list = m.get("tool_calls") or []
                    item = {
                        "role": "assistant",
                        "content": m.get("content") or "",
                    }
                    if tc_list:
                        calls = []
                        for tc in tc_list:
                            args = tc.get("arguments")
                            if isinstance(args, dict):
                                raw = json.dumps(args, ensure_ascii=False)
                            elif isinstance(args, str):
                                raw = args
                            else:
                                raw = json.dumps(
                                    args or {}, ensure_ascii=False
                                )
                            calls.append(
                                {
                                    "id": tc.get("id")
                                    or f"call_{uid()[:12]}",
                                    "type": "function",
                                    "function": {
                                        "name": tc.get("name", ""),
                                        "arguments": raw,
                                    },
                                }
                            )
                        item["tool_calls"] = calls
                        reasoning = m.get("reasoning")
                        if isinstance(reasoning, str) and reasoning:
                            item["reasoning_content"] = reasoning
                    out_msgs.append(item)
                elif role == "tool":
                    out_msgs.append(
                        {
                            "role": "tool",
                            "tool_call_id": m.get("tool_call_id", ""),
                            "content": m.get("content", ""),
                        }
                    )
                else:
                    out_msgs.append(
                        {"role": "user", "content": m.get("content", "")}
                    )
            body = {
                "model": self.model,
                "temperature": temp,
                "stream": stream,
                "messages": out_msgs,
            }
            body[
                "max_completion_tokens"
                if self.protocol == "openai"
                else "max_tokens"
            ] = n
            if req_tools:
                body["tools"] = [
                    {
                        "type": "function",
                        "function": {
                            "name": t.get("name", ""),
                            "description": t.get("description", ""),
                            "parameters": t.get("parameters")
                            or parameters_default,
                        },
                    }
                    for t in req_tools
                ]
                if tool_choice:
                    body["tool_choice"] = tool_choice
            if self.protocol == "openai" and stream:
                body["stream_options"] = {"include_usage": True}
        elif self.protocol == "anthropic":
            url = self.base + "/messages"
            body = {
                "model": self.model,
                "max_tokens": n,
                "temperature": temp,
                "stream": stream,
            }
            if sys_blocks:
                last_cache_idx = max(
                    (idx for idx, b in enumerate(sys_blocks) if b.get("cache")),
                    default=-1,
                )
                body["system"] = [
                    {
                        "type": "text",
                        "text": b["text"],
                        **(
                            {"cache_control": {"type": "ephemeral"}}
                            if idx == last_cache_idx
                            else {}
                        ),
                    }
                    for idx, b in enumerate(sys_blocks)
                ]
            if req_tools:
                atools = [
                    {
                        "name": t.get("name", ""),
                        "description": t.get("description", ""),
                        "input_schema": t.get("parameters")
                        or parameters_default,
                    }
                    for t in req_tools
                ]
                atools[-1]["cache_control"] = {"type": "ephemeral"}
                body["tools"] = atools
                if tool_choice:
                    if isinstance(tool_choice, dict):
                        body["tool_choice"] = tool_choice
                    elif tool_choice == "auto":
                        body["tool_choice"] = {"type": "auto"}
                    elif tool_choice in ("any", "required"):
                        body["tool_choice"] = {"type": "any"}
                    elif tool_choice == "none":
                        body["tool_choice"] = {"type": "none"}
                    else:
                        body["tool_choice"] = {
                            "type": "tool",
                            "name": str(tool_choice),
                        }
            out_msgs = []
            i = 0
            while i < len(msgs):
                m = msgs[i]
                role = m.get("role")
                if role == "assistant":
                    blocks = []
                    for thinking in m.get("thinking_blocks") or []:
                        if not isinstance(thinking, dict):
                            continue
                        if thinking.get("type") == "thinking" and thinking.get(
                            "signature"
                        ):
                            blocks.append(
                                {
                                    "type": "thinking",
                                    "thinking": str(
                                        thinking.get("thinking") or ""
                                    ),
                                    "signature": str(thinking["signature"]),
                                }
                            )
                        elif thinking.get("type") == "redacted_thinking" and thinking.get(
                            "data"
                        ):
                            blocks.append(
                                {
                                    "type": "redacted_thinking",
                                    "data": str(thinking["data"]),
                                }
                            )
                    content = m.get("content")
                    if isinstance(content, str) and content:
                        blocks.append({"type": "text", "text": content})
                    for tc in m.get("tool_calls") or []:
                        block = {
                            "type": "tool_use",
                            "id": tc.get("id")
                            or f"call_{uid()[:12]}",
                            "name": tc.get("name", ""),
                            "input": _coerce_arguments(
                                tc.get("arguments")
                            ),
                        }
                        blocks.append(block)
                    if not blocks:
                        blocks.append({"type": "text", "text": ""})
                    out_msgs.append(
                        {"role": "assistant", "content": blocks}
                    )
                    i += 1
                elif role == "tool":
                    results = []
                    while i < len(msgs) and msgs[i].get("role") == "tool":
                        tm = msgs[i]
                        results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": tm.get("tool_call_id", ""),
                                "content": tm.get("content", ""),
                            }
                        )
                        i += 1
                    out_msgs.append({"role": "user", "content": results})
                else:
                    out_msgs.append(
                        {"role": "user", "content": m.get("content", "")}
                    )
                    i += 1
            # Place an ephemeral cache breakpoint on the latest conversation
            # turn when history is large enough to benefit from Anthropic
            # prompt caching (keeps total breakpoints <= 3: tools + system + msg).
            msg_chars = 0
            for om in out_msgs:
                oc = om.get("content")
                if isinstance(oc, str):
                    msg_chars += len(oc)
                elif isinstance(oc, list):
                    for blk in oc:
                        if isinstance(blk, dict):
                            msg_chars += len(
                                str(blk.get("text") or blk.get("content") or "")
                            )
            if out_msgs and msg_chars >= 1200:
                tail = out_msgs[-1]
                tc = tail.get("content")
                if isinstance(tc, str):
                    tail["content"] = [
                        {
                            "type": "text",
                            "text": tc,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ]
                elif isinstance(tc, list) and tc and isinstance(tc[-1], dict):
                    tc[-1]["cache_control"] = {"type": "ephemeral"}
            body["messages"] = out_msgs
        elif self.protocol == "gemini":
            model = quote(self.model.removeprefix("models/"), safe="")
            suffix = (
                ":streamGenerateContent?alt=sse"
                if stream
                else ":generateContent"
            )
            url = self.base + "/models/" + model + suffix
            body = {}
            if sys_blocks:
                body["systemInstruction"] = {
                    "parts": [{"text": b["text"]} for b in sys_blocks]
                }
            if req_tools:
                body["tools"] = [
                    {
                        "functionDeclarations": [
                            {
                                "name": t.get("name", ""),
                                "description": t.get("description", ""),
                                "parameters": t.get("parameters")
                                or parameters_default,
                            }
                            for t in req_tools
                        ]
                    }
                ]
            contents = []
            i = 0
            while i < len(msgs):
                m = msgs[i]
                role = m.get("role")
                if role == "assistant":
                    parts = []
                    content = m.get("content")
                    if isinstance(content, str) and content:
                        parts.append({"text": content})
                    for tc in m.get("tool_calls") or []:
                        part = {
                            "functionCall": {
                                "name": tc.get("name", ""),
                                "args": _coerce_arguments(
                                    tc.get("arguments")
                                ),
                            }
                        }
                        signature = tc.get("thought_signature")
                        if isinstance(signature, str) and signature:
                            part["thoughtSignature"] = signature
                        parts.append(part)
                    if not parts:
                        parts.append({"text": ""})
                    contents.append({"role": "model", "parts": parts})
                    i += 1
                elif role == "tool":
                    parts = []
                    while i < len(msgs) and msgs[i].get("role") == "tool":
                        tm = msgs[i]
                        parts.append(
                            {
                                "functionResponse": {
                                    "name": tm.get("name", ""),
                                    "response": {
                                        "result": tm.get("content", "")
                                    },
                                }
                            }
                        )
                        i += 1
                    contents.append({"role": "user", "parts": parts})
                else:
                    contents.append(
                        {
                            "role": "user",
                            "parts": [{"text": m.get("content", "")}],
                        }
                    )
                    i += 1
            body["contents"] = contents
            body["generationConfig"] = {
                "temperature": temp,
                "maxOutputTokens": n,
            }
        else:  # responses
            url = self.base + "/responses"
            body = {
                "model": self.model,
                "temperature": temp,
                "stream": stream,
                "max_output_tokens": n,
                "store": False,
            }
            instructions = "\n\n".join(b["text"] for b in sys_blocks)
            if instructions:
                body["instructions"] = instructions
            if req_tools:
                body["tools"] = [
                    {
                        "type": "function",
                        "name": t.get("name", ""),
                        "description": t.get("description", ""),
                        "parameters": t.get("parameters")
                        or parameters_default,
                    }
                    for t in req_tools
                ]
                if tool_choice:
                    body["tool_choice"] = tool_choice
            inp = []
            for m in msgs:
                role = m.get("role")
                if role == "assistant":
                    content = m.get("content")
                    if isinstance(content, str) and content:
                        inp.append(
                            {"role": "assistant", "content": content}
                        )
                    for tc in m.get("tool_calls") or []:
                        args = tc.get("arguments")
                        if isinstance(args, dict):
                            raw = json.dumps(args, ensure_ascii=False)
                        elif isinstance(args, str):
                            raw = args
                        else:
                            raw = json.dumps(
                                args or {}, ensure_ascii=False
                            )
                        inp.append(
                            {
                                "type": "function_call",
                                "call_id": tc.get("id")
                                or f"call_{uid()[:12]}",
                                "name": tc.get("name", ""),
                                "arguments": raw,
                            }
                        )
                elif role == "tool":
                    inp.append(
                        {
                            "type": "function_call_output",
                            "call_id": m.get("tool_call_id", ""),
                            "output": m.get("content", ""),
                        }
                    )
                else:
                    inp.append(
                        {"role": "user", "content": m.get("content", "")}
                    )
            body["input"] = inp
        self._apply_reasoning_effort(body, reasoning_effort)
        return url, {**self.s.get("extra", {}), **body}

    def merge_usage(self, acc, raw):
        normalized = normalize_usage(raw, self.protocol)
        if not normalized:
            return acc
        merged = dict(acc)
        for k, v in normalized.items():
            if k == "cache_hit":
                merged[k] = bool(merged.get(k)) or v
            elif isinstance(v, (int, float)):
                merged[k] = max(merged.get(k, 0), v)
            else:
                merged[k] = v
        merged["total_tokens"] = max(
            merged.get("total_tokens", 0),
            merged.get("input_tokens", 0) + merged.get("output_tokens", 0),
        )
        return merged

    def parse(self, d):
        typ = d.get("type", "")
        if d.get("error") or typ in ("error", "response.failed", "response.incomplete"):
            raise ModelError("模型报错或未完整生成")
        text = ""
        done = False
        usage = d.get("usage", {})
        reason = None
        if self.protocol == "gemini":
            usage = d.get("usageMetadata", {})
            for c in d.get("candidates", []):
                text += "".join(
                    p.get("text", "")
                    for p in c.get("content", {}).get("parts", [])
                    if not p.get("thought")
                )
                reason = c.get("finishReason")
        elif self.protocol == "anthropic":
            if typ == "content_block_delta":
                text = d["delta"].get("text", "")
            if typ == "message_start":
                usage = d["message"].get("usage", {})
            elif typ == "message_delta":
                usage = d.get("usage", {})
            reason = d.get("delta", {}).get("stop_reason")
            done = typ == "message_stop"
        elif self.protocol == "responses":
            if typ == "response.output_text.delta":
                text = d["delta"]
            if typ == "response.completed":
                done, usage = True, d["response"].get("usage", {})
        else:
            for c in d.get("choices", []):
                text += c.get("delta", {}).get("content") or ""
                reason = c.get("finish_reason")
            if not usage and d.get("usage"):
                usage = d["usage"]
        return (
            text,
            usage,
            done or reason in ("stop", "STOP", "end_turn", "stop_sequence"),
            reason,
        )

    async def stream(self, prompt, structured=False):
        url, body = self.request(prompt, structured)
        for attempt in range(self.s["retries"] + 1):
            started = done = False
            try:
                client = _shared_client()
                async with client.stream(
                    "POST",
                    url,
                    headers=self.headers,
                    json=body,
                    timeout=self.s["timeout"],
                ) as r:
                    r.raise_for_status()
                    async for line in r.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            done = True
                            break
                        delta, tokens, finished, reason = self.parse(json.loads(data))
                        if delta:
                            started = True
                        yield delta, tokens
                        if reason and not finished:
                            raise ModelError("生成被截断，请检查输出上限或内容限制")
                        done = done or finished
                    if not started or not done:
                        raise ModelError("未收到正文或流中断，已保存部分结果")
                    return
            except httpx.HTTPError as exc:
                retryable = not isinstance(exc, httpx.HTTPStatusError) or (
                    exc.response.status_code in (429, 500, 502, 503, 504)
                )
                if started or not retryable or attempt == self.s["retries"]:
                    raise upstream_error(exc) from None
                if callback := getattr(self, "on_retry", None):
                    await callback(str(upstream_error(exc)))
                delay = 2**attempt
                if isinstance(exc, httpx.HTTPStatusError):
                    retry_after = exc.response.headers.get("retry-after", "")
                    if retry_after.strip().isdigit():
                        delay = min(max(int(retry_after.strip()), 1), 60)
                await asyncio.sleep(delay)
            except (ValueError, KeyError, TypeError):
                raise ModelError("模型返回格式不符合所选协议")

    async def stream_turn(
        self,
        system_blocks: list[dict],
        messages: list[dict],
        tools: list[dict],
        tool_choice: str = "auto",
        reasoning_effort: str = "",
    ) -> AsyncIterator[dict]:
        url, body = self.build_turn_request(
            system_blocks,
            messages,
            tools,
            tool_choice,
            stream=True,
            reasoning_effort=reasoning_effort,
        )
        fallback = bool(tools) and not self.capabilities()["tools"]
        for attempt in range(self.s["retries"] + 1):
            started = False
            emitted_tool = False
            fallback_text = []
            try:
                parser = _turn_parser(self)
                client = _shared_client()
                async with client.stream(
                    "POST",
                    url,
                    headers=self.headers,
                    json=body,
                    timeout=self.s["timeout"],
                ) as r:
                    r.raise_for_status()
                    async for line in r.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if not data:
                            continue
                        if data == "[DONE]":
                            break
                        chunk = json.loads(data)
                        events = parser.feed(chunk)
                        if (
                            self.protocol in ("openai", "compatible")
                            and isinstance(chunk.get("usage"), dict)
                            and chunk["usage"]
                        ):
                            parser.usage = self.merge_usage(
                                parser.usage, chunk["usage"]
                            )
                        for ev in events:
                            if ev["type"] == "text_delta" and fallback:
                                fallback_text.append(ev["text"])
                                continue
                            if ev["type"] in (
                                "reasoning_delta",
                                "text_delta",
                                "tool_call",
                            ):
                                started = True
                            if ev["type"] == "tool_call":
                                emitted_tool = True
                            yield ev
                for ev in parser.flush():
                    if ev["type"] == "text_delta" and fallback:
                        fallback_text.append(ev["text"])
                        continue
                    if ev["type"] in (
                        "reasoning_delta",
                        "text_delta",
                        "tool_call",
                    ):
                        started = True
                    if ev["type"] == "tool_call":
                        emitted_tool = True
                    yield ev
                if fallback:
                    cleaned, calls = parse_fallback_tool_calls(
                        "".join(fallback_text)
                    )
                    if cleaned:
                        started = True
                        yield {"type": "text_delta", "text": cleaned}
                    for tc in calls:
                        started = True
                        emitted_tool = True
                        yield {
                            "type": "tool_call",
                            "id": tc.get("id")
                            or f"call_{uid()[:12]}",
                            "name": tc.get("name", ""),
                            "arguments": (
                                tc.get("arguments")
                                if isinstance(tc.get("arguments"), dict)
                                else {}
                            ),
                            "raw_arguments": tc.get("raw_arguments", ""),
                            "parse_error": tc.get("parse_error", ""),
                        }
                if parser.usage:
                    yield {"type": "usage", "usage": parser.usage}
                yield {
                    "type": "done",
                    "finish_reason": parser.reason
                    or ("tool_calls" if emitted_tool else "stop"),
                }
                return
            except httpx.HTTPError as exc:
                retryable = not isinstance(
                    exc, httpx.HTTPStatusError
                ) or (exc.response.status_code in (429, 500, 502, 503, 504))
                if started or not retryable or attempt == self.s["retries"]:
                    raise upstream_error(exc) from None
                if callback := getattr(self, "on_retry", None):
                    await callback(str(upstream_error(exc)))
                delay = 2**attempt
                if isinstance(exc, httpx.HTTPStatusError):
                    retry_after = exc.response.headers.get("retry-after", "")
                    if retry_after.strip().isdigit():
                        delay = min(max(int(retry_after.strip()), 1), 60)
                await asyncio.sleep(delay)
            except (ValueError, KeyError, TypeError, AttributeError):
                raise ModelError("模型返回格式不符合所选协议") from None

    async def generate(self, prompt):
        return "".join([s async for s, _ in self.stream(prompt)])

    async def test_connection(self):
        return {"ok": bool(await self.generate("Reply with OK only."))}

    async def list_models(self):
        try:
            client = _shared_client()
            r = await client.get(
                self.base + "/models", headers=self.headers, timeout=15
            )
            r.raise_for_status()
            d = r.json()
            items = d if isinstance(d, list) else d.get("data", d.get("models"))
            if not isinstance(items, list):
                raise ModelError("服务未返回模型列表，请检查 API 根地址或手动填写模型")
            models = []
            for item in items:
                name = (
                    item
                    if isinstance(item, str)
                    else item.get("id") or item.get("name")
                )
                if isinstance(name, str) and name.strip():
                    models.append(
                        name.removeprefix("models/")
                        if self.protocol == "gemini"
                        else name
                    )
            return list(dict.fromkeys(models))
        except httpx.HTTPError as exc:
            raise upstream_error(exc) from None
        except (ValueError, AttributeError, TypeError):
            raise ModelError(
                "模型列表格式错误，请检查 API 根地址或手动填写模型"
            ) from None


@router.get("")
async def profiles():
    async with Session() as db:
        return (await db.scalars(select(Profile).order_by(Profile.created))).all()


@router.post("")
async def configure(s: Settings, id: str = ""):
    try:
        s.base_url = api_root(s.base_url)
        u = urlsplit(s.base_url)
    except ValueError:
        raise HTTPException(422, "API 地址无效") from None
    check(
        u.scheme in ("http", "https")
        and u.hostname
        and not u.username
        and not u.query
        and not u.fragment,
        "请填写不含密钥的 API 地址",
        422,
    )
    check(s.context > s.max_tokens, "上下文必须大于输出上限", 422)
    check(
        not set(s.extra)
        & {
            "stream",
            "model",
            "input",
            "contents",
            "messages",
            "system",
            "instructions",
            "systemInstruction",
            "api_key",
            "key",
        },
        "额外参数不能覆盖请求主体或密钥",
        422,
    )
    async with write() as db:
        p = await get(db, Profile, id) if id else Profile(id=uid())
        if id and p.has_key and not s.api_key:
            check(
                api_root(p.settings["base_url"]) == s.base_url,
                "更换服务地址须重新填写密钥",
            )
        p.settings = s.model_dump(exclude={"api_key"})
        if s.api_key:
            try:
                keyring.set_password(SERVICE, p.id, s.api_key.get_secret_value())
            except Exception:
                raise HTTPException(422, "不能写入系统凭据管理器，未保存密钥")
            p.has_key = True
        db.add(p)
        return p


@router.post("/{id}/{action}")
async def test(id: str, action: Literal["test", "models"]):
    async with Session() as db:
        p = await get(db, Profile, id)
    try:
        client = Provider(p)
        return await (
            client.test_connection() if action == "test" else client.list_models()
        )
    except ModelError as e:
        raise HTTPException(502, str(e)) from None
    except Exception:
        raise HTTPException(422, "无法获取模型列表或建立连接，请检查配置")


@router.delete("/{id}")
async def remove_profile(id: str):
    async with write() as db:
        p = await get(db, Profile, id)
        projects = list(await db.scalars(select(Project)))
        for project in projects:
            info = project.info or {}
            refs = {info.get("default"), *(info.get("routes") or {}).values()}
            check(id not in refs, f"模型服务正被作品《{project.title}》使用，请先调整分配")
        await db.delete(p)
    if p.has_key:
        try:
            keyring.delete_password(SERVICE, id)
        except Exception:
            pass
    return {"ok": True}
