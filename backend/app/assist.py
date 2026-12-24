"""Pre-project AI assistant for brainstorming a new work's title and genre."""

import re
import time
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from .db import Profile, Session
from .jsonutil import extract_json
from .providers import ModelError, Provider

router = APIRouter()

MAX_HISTORY_MESSAGES = 24
MAX_TITLE_OPTIONS = 5
MAX_GENRE_OPTIONS = 4

ASSIST_FORMAT = (
    '{"reply":"给作者的回复与必要追问（简洁自然）",'
    '"title":"最推荐的书名（不需要则空字符串）",'
    '"genre":"最推荐的作品类型（不需要则空字符串）",'
    '"title_options":["候选书名1","候选书名2"],'
    '"genre_options":["候选类型1","候选类型2"]}'
)

ASSIST_RULES = """你是小说创作初期的选题与书名策划助手，通过多轮对话帮助作者确定新作品的标题与类型（题材/类型）。
要求：
1. 结合当前作品表单、作者的创意与完整对话历史提出具体建议；作者提出新方向、修改意见或否定某方案时，应迭代调整，不重复已被否定的建议。
2. 信息不足时可以在 reply 中提出 1～2 个关键问题帮助澄清，同时尽量先给出可参考的候选，不要一次盘问过多。
3. title 为最推荐的书名：简洁、有记忆点，贴合创意，不含书名号与引号，尽量不超过 30 字；genre 为最推荐的作品类型，例如 悬疑小说、都市奇幻、科幻、古代言情、现实主义。
4. title_options 给出 2～5 个不同方向的候选书名（包含最推荐书名，去重）；genre_options 给出 1～4 个候选类型（包含最推荐类型，去重）。
5. reply 用于与作者对话：回应想法、说明推荐理由或追问偏好；不要在 reply 中复述整段 JSON 或解释输出格式。
6. 只输出合法 JSON，不要输出 Markdown 代码块或 JSON 之外的文字。"""


class AssistMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)

    @field_validator("content", mode="before")
    @classmethod
    def clean_content(cls, value):
        text = str(value or "").strip()
        if not text:
            raise ValueError("对话内容不能为空")
        return text


class ProjectAssistRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    messages: list[AssistMessage] = Field(min_length=1, max_length=40)
    title: str = Field("", max_length=200)
    genre: str = Field("", max_length=100)
    idea: str = Field("", max_length=6000)
    theme: str = Field("", max_length=1000)
    reader: str = Field("", max_length=500)
    pov: str = Field("", max_length=500)
    tone: str = Field("", max_length=500)
    constraints: str = Field("", max_length=1000)
    info: dict = Field(default_factory=dict)
    profile_id: str = Field("", max_length=100)


class ProjectAssistResult(BaseModel):
    reply: str = ""
    title: str = ""
    genre: str = ""
    title_options: list[str] = Field(default_factory=list)
    genre_options: list[str] = Field(default_factory=list)


def _collapse(value, limit):
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = " ".join(str(item) for item in value if item is not None)
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text[:limit]


def _clean_title(value):
    text = _collapse(value, 120)
    pairs = (("《", "》"), ('"', '"'), ("“", "”"), ("'", "'"), ("‘", "’"))
    changed = True
    while changed and len(text) >= 2:
        changed = False
        for left, right in pairs:
            if text.startswith(left) and text.endswith(right):
                text = text[1:-1].strip()
                changed = True
                break
    return text[:80]


def _clean_genre(value):
    return _collapse(value, 40)


def _option_texts(value, cleaner):
    if value is None:
        return []
    if isinstance(value, str):
        if not value.strip():
            return []
        parts = re.split(r"[\n;；]+", value)
    elif isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            if isinstance(item, dict):
                item = (
                    item.get("title")
                    or item.get("name")
                    or item.get("genre")
                    or item.get("value")
                    or ""
                )
            parts.append(item)
    else:
        return []
    result = []
    for part in parts:
        text = cleaner(part)
        if text and text not in result:
            result.append(text)
    return result


def normalize_assist_result(parsed, limit_title=MAX_TITLE_OPTIONS, limit_genre=MAX_GENRE_OPTIONS):
    """Validate and normalize model JSON into the public response shape."""
    if not isinstance(parsed, dict):
        return None
    raw_reply = (
        parsed.get("reply")
        or parsed.get("message")
        or parsed.get("response")
        or parsed.get("text")
        or ""
    )
    raw_title = parsed.get("title") or parsed.get("book_title") or ""
    raw_genre = (
        parsed.get("genre")
        or parsed.get("type")
        or parsed.get("category")
        or ""
    )
    raw_titles = parsed.get("title_options")
    if raw_titles is None:
        raw_titles = (
            parsed.get("titles")
            or parsed.get("title_candidates")
            or parsed.get("book_titles")
            or []
        )
    raw_genres = parsed.get("genre_options")
    if raw_genres is None:
        raw_genres = (
            parsed.get("genres")
            or parsed.get("type_options")
            or parsed.get("genre_candidates")
            or []
        )
    reply = _collapse(raw_reply, 4000)
    title = _clean_title(raw_title)
    genre = _clean_genre(raw_genre)
    title_options = _option_texts(raw_titles, _clean_title)
    genre_options = _option_texts(raw_genres, _clean_genre)
    if not title and title_options:
        title = title_options[0]
    if not genre and genre_options:
        genre = genre_options[0]
    if title:
        title_options = [title] + [item for item in title_options if item != title]
    if genre:
        genre_options = [genre] + [item for item in genre_options if item != genre]
    title_options = title_options[:limit_title]
    genre_options = genre_options[:limit_genre]
    if not (reply or title or genre or title_options or genre_options):
        return None
    if not reply:
        if title and genre:
            reply = f"建议书名《{title}》，类型：{genre}。可以继续告诉我偏好，我再帮你调整。"
        elif title:
            reply = f"建议书名《{title}》。也可以继续告诉我想要的风格或类型。"
        elif genre:
            reply = f"建议类型：{genre}。告诉我更多故事想法，我可以再推荐书名。"
        else:
            reply = "请再告诉我一些故事想法、氛围或希望的类型，我来帮你推荐书名与类型。"
    return ProjectAssistResult(
        reply=reply,
        title=title,
        genre=genre,
        title_options=title_options,
        genre_options=genre_options,
    )


def _current_value(data, key):
    value = getattr(data, key, "")
    if isinstance(value, str) and value.strip():
        return value.strip()
    info = data.info if isinstance(data.info, dict) else {}
    fallback = info.get(key, "")
    if isinstance(fallback, (str, int, float)):
        return str(fallback).strip()
    return ""


def build_assist_prompt(data: ProjectAssistRequest):
    fields = [
        ("当前书名", _clean_title(_current_value(data, "title")) or "（未填写）"),
        ("当前类型", _clean_genre(_current_value(data, "genre")) or "（未填写）"),
        ("创意与简介", _current_value(data, "idea") or "（未填写）"),
        ("主题", _current_value(data, "theme") or "（未填写）"),
        ("目标读者", _current_value(data, "reader") or "（未填写）"),
        ("叙事视角", _current_value(data, "pov") or "（未填写）"),
        ("写作基调", _current_value(data, "tone") or "（未填写）"),
        ("创作限制", _current_value(data, "constraints") or "（未填写）"),
    ]
    history_lines = []
    for message in data.messages[-MAX_HISTORY_MESSAGES:]:
        label = "作者" if message.role == "user" else "AI助手"
        history_lines.append(f"{label}：{message.content}")
    return "\n\n".join(
        [
            ASSIST_RULES,
            "当前作品表单（作者可能已填写或留空）：\n"
            + "\n".join(f"- {label}：{value}" for label, value in fields),
            "对话历史（最后一条为作者最新消息）：\n" + "\n".join(history_lines),
            "请结合以上信息回复作者，并给出最新的书名与类型建议。\n"
            "仅输出合法 JSON，格式：" + ASSIST_FORMAT,
        ]
    )


async def request_assist(provider, data: ProjectAssistRequest):
    prompt = build_assist_prompt(data)
    usage = {}
    started = time.monotonic()
    for attempt in range(2):
        text = ""
        try:
            async for delta, tokens in provider.stream(prompt, structured=True):
                if delta:
                    text += delta
                if tokens:
                    usage = provider.merge_usage(usage, tokens)
            result = normalize_assist_result(extract_json(text))
            if result is None:
                raise ValueError("invalid assist json")
            return result, usage, int((time.monotonic() - started) * 1000)
        except ModelError:
            raise
        except (ValueError, TypeError):
            if attempt:
                break
            prompt += (
                "\n上次输出格式无效。请仅输出合法 JSON，字段为 reply、title、"
                "genre、title_options、genre_options。"
            )
    raise ModelError("模型返回格式无效，请重试")


@router.post("/projects/assist")
async def project_assist(data: ProjectAssistRequest):
    async with Session() as db:
        selected = data.profile_id.strip()
        if selected:
            profile = await db.get(Profile, selected)
            if profile is None:
                raise HTTPException(404, "模型服务不存在")
        else:
            profile = await db.scalar(select(Profile).order_by(Profile.created))
            if profile is None:
                raise HTTPException(422, "请先在设置中配置并保存模型服务")
    try:
        provider = Provider(profile)
    except ModelError as exc:
        raise HTTPException(502, str(exc)) from None
    try:
        result, usage, elapsed = await request_assist(provider, data)
    except ModelError as exc:
        raise HTTPException(502, str(exc)) from None
    return {
        **result.model_dump(),
        "model": provider.model,
        "usage": usage,
        "elapsed": elapsed,
    }
