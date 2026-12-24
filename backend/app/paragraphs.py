"""Stable per-paragraph IDs and ProseMirror document reconciliation."""

import copy
import difflib
import hashlib
from uuid import uuid4

PARAGRAPH_ID_PREFIX = "p_"


def new_paragraph_id(avoid: set[str] | None = None) -> str:
    """Return a globally unique paragraph ID that never collides with `avoid`."""
    blocked = avoid or set()
    while True:
        candidate = f"{PARAGRAPH_ID_PREFIX}{uuid4().hex[:12]}"
        if candidate not in blocked:
            return candidate


def _legacy_paragraph_id(entry_id: str, index: int, avoid: set[str]) -> str:
    """Deterministic fallback ID for legacy chapters created before paragraph IDs existed."""
    salt = 0
    while True:
        seed = f"{entry_id}:{index}" if salt == 0 else f"{entry_id}:{index}:{salt}"
        digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
        candidate = f"{PARAGRAPH_ID_PREFIX}{digest}"
        if candidate not in avoid:
            return candidate
        salt += 1


def _plain_node(node) -> str:
    if not isinstance(node, dict):
        return ""
    kind = node.get("type")
    if kind == "text":
        return str(node.get("text") or "")
    if kind == "hardBreak":
        return "\n"
    sep = "\n" if kind == "doc" else ""
    return sep.join(_plain_node(child) for child in node.get("content") or [])


def _node_id(node) -> str:
    if not isinstance(node, dict):
        return ""
    attrs = node.get("attrs")
    if not isinstance(attrs, dict):
        return ""
    raw = attrs.get("id")
    if not isinstance(raw, str):
        return ""
    return raw.strip()


def _make_paragraph_node(text: str, pid: str) -> dict:
    return {
        "type": "paragraph",
        "attrs": {"id": pid},
        "content": [{"type": "text", "text": text}] if text else [],
    }


def _with_paragraph_id(node: dict, pid: str) -> dict:
    cloned = copy.deepcopy(node)
    attrs = dict(cloned.get("attrs") or {}) if isinstance(cloned.get("attrs"), dict) else {}
    attrs["id"] = pid
    cloned["attrs"] = attrs
    return cloned


def _rich_paragraphs(rich: dict | None) -> list[dict]:
    if not isinstance(rich, dict) or rich.get("type") != "doc":
        return []
    content = rich.get("content")
    if not isinstance(content, list):
        return []
    return [node for node in content if isinstance(node, dict) and node.get("type") == "paragraph"]


def has_complete_paragraph_ids(rich: dict | None, body: str = "") -> bool:
    """True when `rich` is a valid doc matching `body` with unique IDs on every paragraph."""
    nodes = _rich_paragraphs(rich)
    if not nodes:
        return False
    if _plain_node(rich) != (body or ""):
        return False
    seen: set[str] = set()
    for node in nodes:
        pid = _node_id(node)
        if not pid or pid in seen:
            return False
        seen.add(pid)
    return True


def to_doc(body: str) -> dict:
    """Build a fresh ProseMirror doc with a unique ID on every paragraph."""
    text = body or ""
    used: set[str] = set()
    content = []
    for line in text.split("\n"):
        pid = new_paragraph_id(used)
        used.add(pid)
        content.append(_make_paragraph_node(line, pid))
    return {"type": "doc", "content": content}


def hydrate_doc(rich: dict | None, body: str = "", entry_id: str = "") -> dict:
    """Return a valid doc with unique IDs on every paragraph without mutating `rich`.

    Uses deterministic fallback IDs when `entry_id` is supplied for legacy chapters
    that were stored before paragraph IDs were introduced, so repeated reads see
    the same IDs until the first write persists them.
    """
    text = body or ""
    if has_complete_paragraph_ids(rich, text):
        return copy.deepcopy(rich)

    nodes = _rich_paragraphs(rich)
    if nodes and _plain_node(rich) == text:
        used: set[str] = set()
        rebuilt = []
        for idx, node in enumerate(nodes):
            pid = _node_id(node)
            if not pid or pid in used:
                pid = (
                    _legacy_paragraph_id(entry_id, idx, used)
                    if entry_id
                    else new_paragraph_id(used)
                )
            used.add(pid)
            rebuilt.append(_with_paragraph_id(node, pid))
        doc = copy.deepcopy(rich)
        doc["content"] = rebuilt
        return doc

    lines = text.split("\n")
    used = set()
    content = []
    for idx, line in enumerate(lines):
        pid = (
            _legacy_paragraph_id(entry_id, idx, used)
            if entry_id
            else new_paragraph_id(used)
        )
        used.add(pid)
        content.append(_make_paragraph_node(line, pid))
    return {"type": "doc", "content": content}


def extract_paragraphs(
    rich: dict | None, body: str = "", entry_id: str = ""
) -> list[dict]:
    """Return ordered 1-based paragraph descriptors: [{index, id, text}, ...]."""
    doc = hydrate_doc(rich, body, entry_id=entry_id)
    result = []
    for idx, node in enumerate(_rich_paragraphs(doc), 1):
        result.append(
            {
                "index": idx,
                "id": _node_id(node),
                "text": _plain_node(node),
            }
        )
    return result


def _text_similarity(a: str, b: str) -> float:
    a_s = a.strip()
    b_s = b.strip()
    if not a_s and not b_s:
        return 1.0
    if not a_s or not b_s:
        return 0.0
    if a_s == b_s:
        return 1.0
    return difflib.SequenceMatcher(None, a_s, b_s).ratio()


def _match_replace_block(old_texts: list[str], new_texts: list[str]) -> dict[int, int]:
    """Map new-slice index -> old-slice index within a diff `replace` block."""
    m = len(old_texts)
    n = len(new_texts)
    if m == 0 or n == 0:
        return {}
    if m == 1 and n == 1:
        return {0: 0}

    candidates: list[tuple[float, int, int]] = []
    for oi, old_t in enumerate(old_texts):
        for ni, new_t in enumerate(new_texts):
            sim = _text_similarity(old_t, new_t)
            # Small positional tie-breaker so identical/similar lines prefer same relative slot.
            pos_bonus = 0.03 * (1.0 - abs(oi / max(m, 1) - ni / max(n, 1)))
            candidates.append((sim + pos_bonus, sim, oi, ni))
    candidates.sort(key=lambda item: (-item[0], item[2], item[3]))

    mapping: dict[int, int] = {}
    used_old: set[int] = set()
    used_new: set[int] = set()
    for _score, sim, oi, ni in candidates:
        if oi in used_old or ni in used_new:
            continue
        if sim >= 0.15:
            mapping[ni] = oi
            used_old.add(oi)
            used_new.add(ni)

    if m == n and len(mapping) < n:
        rem_old = [i for i in range(m) if i not in used_old]
        rem_new = [j for j in range(n) if j not in used_new]
        for oi, ni in zip(rem_old, rem_new):
            mapping[ni] = oi
            used_old.add(oi)
            used_new.add(ni)
    elif not mapping and min(m, n) == 1:
        # Single-paragraph split or merge with heavy rewrite: keep ID on first non-empty match.
        oi = next((i for i, t in enumerate(old_texts) if t.strip()), 0)
        ni = next((j for j, t in enumerate(new_texts) if t.strip()), 0)
        mapping[ni] = oi

    return mapping


def reconcile_body_to_doc(
    old_rich: dict | None,
    old_body: str,
    new_body: str,
    entry_id: str = "",
) -> dict:
    """Reconcile a plain-text `new_body` against `old_rich` preserving stable paragraph IDs.

    - Unchanged paragraphs keep their exact ID (and inline rich node structure).
    - In-place modified paragraphs keep their exact ID.
    - Deleted paragraphs drop their IDs, which are never reused for newly inserted paragraphs.
    - Newly inserted paragraphs receive fresh unique IDs.
    """
    new_lines = (new_body or "").split("\n")
    if not old_rich and not old_body:
        if entry_id:
            # First write on an uninitialized chapter: generate fresh unique random IDs.
            return to_doc(new_body or "")
        return to_doc(new_body or "")

    base_doc = hydrate_doc(old_rich, old_body or "", entry_id=entry_id)
    old_nodes = _rich_paragraphs(base_doc)
    old_ids = [_node_id(node) for node in old_nodes]
    old_texts = [_plain_node(node) for node in old_nodes]

    # Never reuse any previously assigned ID for a newly created paragraph.
    forbidden: set[str] = set(old_ids)
    used: set[str] = set()
    result_nodes: list[dict] = []

    matcher = difflib.SequenceMatcher(None, old_texts, new_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                node = old_nodes[i1 + offset]
                pid = old_ids[i1 + offset]
                if not pid or pid in used:
                    pid = new_paragraph_id(used | forbidden)
                used.add(pid)
                result_nodes.append(_with_paragraph_id(node, pid))
        elif tag == "delete":
            continue
        elif tag == "insert":
            for j in range(j1, j2):
                pid = new_paragraph_id(used | forbidden)
                used.add(pid)
                result_nodes.append(_make_paragraph_node(new_lines[j], pid))
        elif tag == "replace":
            pair_map = _match_replace_block(old_texts[i1:i2], new_lines[j1:j2])
            for offset in range(j2 - j1):
                text_val = new_lines[j1 + offset]
                if offset in pair_map:
                    pid = old_ids[i1 + pair_map[offset]]
                    if not pid or pid in used:
                        pid = new_paragraph_id(used | forbidden)
                else:
                    pid = new_paragraph_id(used | forbidden)
                used.add(pid)
                result_nodes.append(_make_paragraph_node(text_val, pid))

    return {"type": "doc", "content": result_nodes}


def ensure_doc_ids(
    doc: dict,
    old_rich: dict | None = None,
    old_body: str = "",
    entry_id: str = "",
) -> dict:
    """Validate and normalize a caller-supplied ProseMirror doc so every paragraph has a unique ID.

    - Valid unique IDs supplied in `doc` are preserved verbatim.
    - Duplicate IDs (e.g. from paragraph split/paste) keep the best-matching/first node
      and assign fresh unique IDs to duplicates.
    - Missing IDs (e.g. legacy client payload) are reconciled against `old_rich` when
      possible, otherwise given fresh unique IDs.
    """
    cloned = copy.deepcopy(doc)
    content = cloned.get("content")
    if not isinstance(content, list):
        return cloned

    old_paras = (
        extract_paragraphs(old_rich, old_body or "", entry_id=entry_id)
        if (old_rich or old_body)
        else []
    )
    old_by_id = {p["id"]: p["text"] for p in old_paras}
    forbidden: set[str] = set(old_by_id.keys())

    # Pass 1: inspect incoming paragraph IDs and resolve duplicates.
    para_positions: list[int] = []
    by_id: dict[str, list[int]] = {}
    for idx, node in enumerate(content):
        if isinstance(node, dict) and node.get("type") == "paragraph":
            para_positions.append(idx)
            pid = _node_id(node)
            if pid:
                by_id.setdefault(pid, []).append(idx)

    keep_at: dict[int, str] = {}
    used: set[str] = set()
    for pid, positions in by_id.items():
        if len(positions) == 1:
            keep_at[positions[0]] = pid
            used.add(pid)
            continue
        # Multiple paragraphs share `pid`: prefer the one best matching the old text.
        old_text = old_by_id.get(pid, "")
        winner = positions[0]
        if old_text:
            best_score = -1.0
            for pos in positions:
                score = _text_similarity(old_text, _plain_node(content[pos]))
                if score > best_score:
                    best_score = score
                    winner = pos
        keep_at[winner] = pid
        used.add(pid)

    # Pass 2: if any paragraphs lack an ID (e.g. client sent doc without attrs.id),
    # try matching them against unused old paragraphs before minting new IDs.
    missing_positions = [pos for pos in para_positions if pos not in keep_at]
    if missing_positions and old_paras:
        available_old = [p for p in old_paras if p["id"] not in used]
        if available_old:
            missing_texts = [_plain_node(content[pos]) for pos in missing_positions]
            old_texts = [p["text"] for p in available_old]
            matcher = difflib.SequenceMatcher(None, old_texts, missing_texts, autojunk=False)
            for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                if tag == "equal":
                    for off in range(i2 - i1):
                        pos = missing_positions[j1 + off]
                        pid = available_old[i1 + off]["id"]
                        if pid not in used:
                            keep_at[pos] = pid
                            used.add(pid)
                elif tag == "replace":
                    pair_map = _match_replace_block(old_texts[i1:i2], missing_texts[j1:j2])
                    for off, oi in pair_map.items():
                        pos = missing_positions[j1 + off]
                        pid = available_old[i1 + oi]["id"]
                        if pid not in used:
                            keep_at[pos] = pid
                            used.add(pid)

    # Pass 3: mint fresh unique IDs for any remaining unassigned paragraphs.
    for pos in para_positions:
        pid = keep_at.get(pos)
        if not pid:
            pid = new_paragraph_id(used | forbidden)
            used.add(pid)
        content[pos] = _with_paragraph_id(content[pos], pid)

    cloned["content"] = content
    return cloned


def format_paragraph_index(
    rich: dict | None,
    body: str = "",
    entry_id: str = "",
    *,
    include_ids: bool = True,
    max_preview: int = 48,
) -> str:
    """Format a compact 1-based paragraph index (with optional IDs) for AI prompts."""
    if include_ids:
        paras = extract_paragraphs(rich, body, entry_id=entry_id)
    else:
        paras = [
            {"index": i, "id": "", "text": line}
            for i, line in enumerate((body or "").split("\n"), 1)
        ]
    lines = []
    for item in paras:
        text = item["text"].strip()
        if not text:
            preview = "（空段）"
        elif len(text) > max_preview:
            preview = text[:max_preview].rstrip() + "…"
        else:
            preview = text
        if include_ids and item["id"]:
            lines.append(f"第{item['index']}段 [{item['id']}]：{preview}")
        else:
            lines.append(f"第{item['index']}段：{preview}")
    return "\n".join(lines)
