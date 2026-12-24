"""Helpers for AI-assisted chapter splitting of imported documents."""

import hashlib
import json
import re
from pathlib import Path

from pydantic import BaseModel, field_validator

SPLIT_FORMAT = '{"continues_previous":true,"chapters":[{"title":"章节标题","anchor":"本章开头在当前片段中逐字出现的原文摘录（建议5～30字，确保尽量唯一）"}]}'


class SplitMark(BaseModel):
    title: str = ""
    anchor: str = ""

    @field_validator("title", "anchor", mode="before")
    @classmethod
    def text_value(cls, value):
        return str(value or "").strip()


class SplitSegment(BaseModel):
    continues_previous: bool = False
    chapters: list[SplitMark] = []

    @field_validator("continues_previous", mode="before")
    @classmethod
    def bool_value(cls, value):
        if isinstance(value, str):
            return value.strip().lower() in ("true", "1", "yes", "是")
        return bool(value)

    @field_validator("chapters", mode="before")
    @classmethod
    def list_value(cls, value):
        return value if isinstance(value, list) else []


def document_text(doc):
    """Reconstruct document text and map each chunk to a global char span."""
    grouped = {}
    order = []
    for index, chunk in enumerate(doc.chunks or []):
        chapter = chunk.get("chapter", 0)
        if chapter not in grouped:
            grouped[chapter] = []
            order.append(chapter)
        grouped[chapter].append(index)
    full = ""
    regions = {}
    for position, chapter in enumerate(order):
        if position:
            full += "\n"
        chapter_start = len(full)
        local = 0
        parts = []
        for index in grouped[chapter]:
            text = (doc.chunks[index] or {}).get("text", "") or ""
            regions[index] = (chapter_start + local, chapter_start + local + len(text))
            local += len(text)
            parts.append(text)
        full += "".join(parts)
    return full, regions


def document_digest(doc):
    payload = json.dumps(doc.chunks or [], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _find_anchor(chunk_text, anchor):
    anchor = (anchor or "").strip()
    if not anchor:
        return -1
    candidates = [anchor]
    cleaned = anchor.strip("\"'“”‘’").rstrip("….").strip()
    if cleaned and cleaned != anchor:
        candidates.append(cleaned)
    lines = [line.strip() for line in anchor.splitlines() if line.strip()]
    if lines and lines[0] not in candidates:
        candidates.append(lines[0])
    if len(cleaned) > 30:
        candidates.append(cleaned[:30])
    for candidate in candidates:
        if not candidate:
            continue
        index = chunk_text.find(candidate)
        if index >= 0:
            return index
    collapsed = re.sub(r"\s+", "", anchor)
    if len(collapsed) >= 6:
        pattern = r"\s*".join(re.escape(ch) for ch in collapsed[:30])
        match = re.search(pattern, chunk_text)
        if match:
            return match.start()
    return -1


def _document_stem(doc):
    return Path(doc.name or "").stem


def _split_ranges(doc, selected, results):
    full, regions = document_text(doc)
    selected = list(selected)
    if not full.strip() or not selected:
        return full, []
    marks = []
    stem = _document_stem(doc)
    for position, index in enumerate(selected):
        if index not in regions or index >= len(doc.chunks):
            continue
        result = results.get(index) or {}
        if isinstance(result, BaseModel):
            result = result.model_dump()
        chunk = doc.chunks[index]
        chunk_text = chunk.get("text", "") or ""
        chunk_start, _chunk_end = regions[index]
        continues = bool(result.get("continues_previous"))
        entries = result.get("chapters") or []
        found = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            title = str(entry.get("title") or "").strip()
            anchor = str(entry.get("anchor") or "").strip()
            local = _find_anchor(chunk_text, anchor)
            if local < 0:
                continue
            absolute = chunk_start + local
            if position and continues and absolute == chunk_start:
                continue
            found.append((absolute, title))
        found.sort(key=lambda item: item[0])
        if position == 0:
            start_title = next(
                (title for pos, title in found if pos == 0 and title), ""
            )
            if not start_title:
                original = (chunk.get("title") or "").strip()
                start_title = (
                    original
                    if original and original != stem
                    else (found[0][1] if found and found[0][1] else "第1章")
                )
            if not any(pos == 0 for pos, _ in found):
                found.insert(0, (0, start_title))
            elif not any(pos == 0 and title for pos, title in found):
                found.append((0, start_title))
                found.sort(key=lambda item: item[0])
        else:
            if not continues and not any(pos == chunk_start for pos, _ in found):
                original = (chunk.get("title") or "").strip()
                if not original or original == stem:
                    original = found[0][1] if found and found[0][1] else ""
                fallback = original or f"第{position + 1}章"
                found.insert(0, (chunk_start, fallback))
        marks.extend(found)
    if not marks:
        return full, []
    merged = []
    for pos, title in sorted(marks, key=lambda item: item[0]):
        pos = max(0, min(len(full), pos))
        if merged and merged[-1][0] == pos:
            if not merged[-1][1] and title:
                merged[-1] = (pos, title)
            continue
        merged.append((pos, title))
    if merged[0][0] != 0:
        merged.insert(0, (0, merged[0][1] or "第1章"))
    ranges = []
    for order, (start, title) in enumerate(merged):
        end = merged[order + 1][0] if order + 1 < len(merged) else len(full)
        if full[start:end].strip():
            ranges.append({"start": start, "end": end, "title": title})
    return full, ranges


def _chapters_from_ranges(full, ranges):
    chapters = []
    for item in ranges:
        text = full[item["start"] : item["end"]].strip("\n")
        if not text.strip():
            continue
        title = (item.get("title") or "").strip() or f"第{len(chapters) + 1}章"
        first, _, rest = text.partition("\n")
        if first.strip() == title and rest.strip():
            text = rest.strip("\n")
        chapters.append({"title": title, "text": text})
    return chapters


def finalize_split_segments(doc, selected, results):
    """Turn per-chunk AI split marks into chapters on the document."""
    full, ranges = _split_ranges(doc, selected, results)
    return _chapters_from_ranges(full, ranges)


def ranges_to_chapters(full, ranges):
    return _chapters_from_ranges(full, ranges)


def chapters_to_chunks(chapters, chunk_size=5000):
    chunks = []
    for index, chapter in enumerate(chapters):
        title = (chapter.get("title") or "").strip() or f"第{index + 1}章"
        text = chapter.get("text") or ""
        for offset in range(0, max(1, len(text)), chunk_size):
            chunks.append(
                {
                    "title": title,
                    "chapter": index,
                    "offset": offset,
                    "text": text[offset : offset + chunk_size],
                }
            )
    return chunks


def finalize_ranges_from_full(doc, selected, results):
    full, ranges = _split_ranges(doc, selected, results)
    return _chapters_from_ranges(full, ranges), ranges
