"""Helpers for anchoring AI proofreading issues to chapter paragraphs."""

import re

QUOTE = re.compile(r"[“「『‘\"']([^”」』’\"']{2,})[”」』’\"']")
SPLIT = re.compile(r"[，。；：、！？,.!?;:\n\t]|……|——|--")


def normalize(text):
    out = []
    for ch in str(text or "").lower():
        code = ord(ch)
        if (
            48 <= code <= 57
            or 97 <= code <= 122
            or 0x3400 <= code <= 0x4DBF
            or 0x4E00 <= code <= 0x9FFF
        ):
            out.append(ch)
    return "".join(out)


def _bigrams(text):
    return {text[i : i + 2] for i in range(max(0, len(text) - 1))}


def _overlap(a, b):
    if len(a) < 2 or len(b) < 2:
        return 0.0
    left, right = _bigrams(a), _bigrams(b)
    return len(left & right) / max(len(left), 1)


def score_line(line, evidence, suggestion):
    target = normalize(line)
    if not target:
        return 0.0
    score = 0.0
    for source in (evidence, suggestion):
        quotes = QUOTE.findall(str(source or ""))
        for quote in quotes:
            q = normalize(quote)
            if len(q) < 2:
                continue
            if q in target:
                score += 100 + len(q) * 10
            elif len(q) >= 4:
                score += _overlap(q, target) * min(80, len(q) * 4)
        value = normalize(source)
        if len(value) >= 2:
            if value in target:
                score += 120 + len(value) * 8
            elif target in value and len(target) >= 6:
                score += 40 + len(target) * 3
        for segment in SPLIT.split(str(source or "")):
            piece = normalize(segment)
            if len(piece) < 3:
                continue
            if piece in target:
                score += 30 + len(piece) * 6
            elif len(piece) >= 4:
                score += _overlap(piece, target) * min(30, len(piece) * 3)
    return score


def enrich_issues(body, issues):
    lines = str(body or "").split("\n")
    result = []
    for raw in issues or []:
        item = dict(raw) if isinstance(raw, dict) else {}
        evidence = str(item.get("evidence") or "")
        suggestion = str(item.get("suggestion") or "")
        try:
            given = int(item.get("paragraph") or 0)
        except (TypeError, ValueError):
            given = 0
        best = -1
        best_score = 0.0
        for index, line in enumerate(lines):
            if not line.strip():
                continue
            score = score_line(line, evidence, suggestion)
            if score > best_score:
                best_score, best = score, index
        if best >= 0 and best_score >= 12:
            paragraph = best
        elif 1 <= given <= len(lines) and lines[given - 1].strip():
            paragraph = given - 1
        elif lines:
            paragraph = 0
        else:
            paragraph = 0
        item["paragraph"] = paragraph + 1
        item["anchor"] = lines[paragraph].strip() if lines else ""
        result.append(item)
    return result
