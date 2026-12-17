"""Lenient JSON extraction for model/tool outputs."""

import json
import re


def extract_json(text):
    """Extract a JSON object/array, tolerating code fences and trailing commas."""
    if not isinstance(text, str):
        return None
    value = text.strip()
    fenced = re.findall(r"```(?:json)?\s*(.*?)```", value, re.S | re.I)
    if fenced:
        for candidate in fenced:
            parsed = extract_json(candidate)
            if parsed is not None:
                return parsed
    starts = [i for i in (value.find("{"), value.find("[")) if i >= 0]
    if not starts:
        return None
    start = min(starts)
    end = max(value.rfind("}"), value.rfind("]"))
    if end < start:
        return None
    raw = value[start : end + 1]
    try:
        return json.loads(raw)
    except ValueError:
        cleaned = re.sub(r",\s*([}\]])", r"\1", raw)
        try:
            return json.loads(cleaned)
        except ValueError:
            return None
