import asyncio
import json
from typing import Literal
from urllib.parse import quote, urlsplit

import httpx
import keyring
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import select

from .db import Profile, Project, Session, check, get, uid, write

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
        cache_write = 0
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
