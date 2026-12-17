"""Character extraction schema and local identity evidence. IDs are stable within a run."""

import json
import re
import unicodedata
from itertools import combinations
from typing import Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

FIELDS = {
    "gender": "性别",
    "age": "年龄",
    "identity": "身份",
    "appearance": "外貌",
    "background": "背景经历",
    "personality": "性格",
    "language": "语言",
    "motivation": "动机",
    "secrets": "秘密",
    "relationships": "关系",
    "growth": "成长线",
    "initial": "初始状态",
    "evidence": "身份依据",
    "inference": "推测",
    "conflicts": "待核对",
}
CARD_FORMAT = (
    '{"items":[{"name":"正式姓名","aliases":["别名"],"content":"简要介绍",'
    + ",".join(f'"{k}":"{v}"' for k, v in FIELDS.items())
    + "}]}"
)
PERSON_FORMAT = (
    CARD_FORMAT + "。只提取本片段实际出现的人物，一人一项。姓名不要附加身份或括号。"
    '无人物返回 {"items":[]}。未知字段留空，明确事实与推测分开，身份依据引用短原文。按时间保留身份及状态变化。'
)


def unique(values):
    return list(dict.fromkeys(v for v in values if v))


def text(value):
    if isinstance(value, list):
        return "、".join(text(x) for x in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value or "").strip()


def names(value):
    return unique(
        v.strip(" *「」“”")
        for v in re.split(r"[、,，;；/|\n]", text(value))
        if v.strip()
        not in ("无", "不详", "未知", "暂无", "无明确别名", "未提及", "无别名")
    )


def clean(name):
    value = unicodedata.normalize("NFKC", name).strip(" *")
    value = re.sub(r"\([^()]*\)", "", value).strip() or value
    return re.sub(r"(?<=[一-龥])\s+(?=[一-龥])", "", value)


def key(name):
    return "".join(clean(name).casefold().split())


def generic(name):
    return len(name) < 2 or bool(
        re.search(
            r"某|未知|不详|无名|神秘|陌生|[男女老少]人$|[男女]子$|衣人$|先生$|小姐$|夫人$|师[兄姐弟妹父]$|师傅$|掌门$|长老$|大人$|医生$|老师$|老板$|侍卫$|父亲$|母亲$|男孩$|女孩$|陛下$|将军$|路人|^他$|^她$",
            name,
        )
    )


class Person(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(
        min_length=1, max_length=500, validation_alias=AliasChoices("name", "title")
    )
    aliases: list[str] = []
    content: str = ""
    gender: str = ""
    age: str = ""
    identity: str = ""
    appearance: str = ""
    background: str = ""
    personality: str = ""
    language: str = ""
    motivation: str = ""
    secrets: str = ""
    relationships: str = ""
    growth: str = ""
    initial: str = ""
    evidence: str = ""
    inference: str = ""
    conflicts: str = ""

    @field_validator("aliases", mode="before")
    @classmethod
    def aliases_list(cls, v):
        return names(v)

    @field_validator("content", *FIELDS, mode="before")
    @classmethod
    def string_value(cls, v):
        return text(v)

    @model_validator(mode="after")
    def legacy(self):
        for label, value in re.findall(
            r"(?:^|[\n；;])\s*[-*# \d.]*([^：:\n]{1,12})[：:]\s*([^\n；;]+)",
            self.content,
        ):
            label = label.strip(" *")
            if label in ("别名", "又名", "别称", "化名"):
                self.aliases = unique(self.aliases + names(value))
            for k, zh in FIELDS.items():
                if label == zh and not getattr(self, k):
                    setattr(self, k, value.strip(" *"))
        return self


class People(BaseModel):
    items: list[Person]


class Decision(BaseModel):
    ids: list[int] = Field(min_length=2)
    verdict: Literal["same", "possible", "different"]
    reason: str = Field(min_length=1)


class Decisions(BaseModel):
    decisions: list[Decision]


class Card(BaseModel):
    items: list[Person] = Field(min_length=1, max_length=1)


def local_card(records):
    people = [r["person"] for r in records]
    name = next(
        (clean(p["name"]) for p in people if not generic(key(p["name"]))),
        clean(people[0]["name"]),
    )
    aliases = unique(
        v
        for p in people
        for v in [clean(p["name"]), *p["aliases"]]
        if key(v) != key(name)
    )
    card = {"name": name, "aliases": aliases}
    for k in ["content", *FIELDS]:
        card[k] = "\n".join(unique(p.get(k) for p in people))
    for k in ("gender", "identity", "age"):
        if "\n" in card[k]:
            card["conflicts"] += (
                "\n" + FIELDS[k] + "有多个记录，请核对时间及身份：" + card[k]
            )
    return card


def details(card):
    return {"别名": "、".join(card["aliases"])} | {
        label: card[k] for k, label in FIELDS.items() if card.get(k)
    }


def mentioned(p):
    return {key(v) for v in [p["name"], *p["aliases"]] if key(v)}


def incompatible(a, b):
    def label(person):
        return re.findall(
            r"\(([^()]*)\)", unicodedata.normalize("NFKC", person["name"])
        )

    return bool(label(a) and label(b) and label(a) != label(b)) or any(
        a.get(k) and b.get(k) and a[k] != b[k] for k in ("gender", "identity", "age")
    )


def group_people(records, decisions=()):
    # A negative decision anywhere in a pair of clusters vetoes transitive joins.
    persons = [r["person"] for r in records]
    owners = list(range(len(records)))
    groups = {i: {"members": [i], "reasons": [], "warnings": []} for i in owners}
    blocked = set()

    def pair(i, j):
        return min(i, j), max(i, j)

    def join(i, j, why, semantic=False):
        a, b = sorted((owners[i], owners[j]))
        if a == b:
            return
        left, right = groups[a], groups[b]
        for x in left["members"]:
            for y in right["members"]:
                px, py = persons[x], persons[y]
                if (
                    pair(x, y) in blocked
                    or (px["gender"] and py["gender"] and px["gender"] != py["gender"])
                    or (not semantic and incompatible(px, py))
                ):
                    note = f"{px['name']} / {py['name']} 的身份信息待核对"
                    for g in (left, right):
                        g["warnings"].append(note)
                    return
        for n in right["members"]:
            owners[n] = a
        left["members"] += right["members"]
        left["reasons"] += right["reasons"] + [why]
        left["warnings"] += right["warnings"]
        del groups[b]

    for dec in decisions:
        if dec["verdict"] == "same":
            continue
        for i, j in combinations(dec["ids"], 2):
            blocked.add(pair(i, j))
            for n in (i, j):
                groups[n][
                    "warnings" if dec["verdict"] == "possible" else "reasons"
                ].append(
                    (
                        "疑似同一人，待核对："
                        if dec["verdict"] == "possible"
                        else "分别保留："
                    )
                    + dec["reason"]
                )
    by_name = {}
    for i, p in enumerate(persons):
        k = (records[i]["copy"], key(p["name"]))
        if not generic(k[1]):
            for j in by_name.setdefault(k, []):
                # Same name alone is insufficient when both records describe distinct identities.
                if not incompatible(p, persons[j]):
                    join(j, i, "姓名一致：" + clean(p["name"]))
            by_name[k].append(i)
    # Only use explicit unambiguous aliases locally when supported by matching identity.
    aliases = {}
    for i, p in enumerate(persons):
        for alias in p["aliases"]:
            aliases.setdefault((records[i]["copy"], key(alias)), set()).add(owners[i])
    for alias, claimants in aliases.items():
        if len(claimants) != 1 or generic(alias[1]):
            continue
        i = next(iter(claimants))
        for j in by_name.get(alias, []):
            p, q = persons[i], persons[j]
            if (
                p["identity"]
                and p["identity"] == q["identity"]
                and not incompatible(p, q)
            ):
                join(i, j, "明确别名及身份一致：" + alias[1])
    for dec in decisions:
        if dec["verdict"] == "same":
            for i in dec["ids"][1:]:
                join(dec["ids"][0], i, dec["reason"], True)
    for same in by_name.values():
        if len({owners[i] for i in same}) > 1:
            for i in same:
                if any(
                    owners[i] != owners[j] and pair(i, j) not in blocked for j in same
                ):
                    groups[owners[i]]["warnings"].append(
                        "存在同名但身份信息不同的人物，请核对"
                    )
    for (copy, alias), claimants in aliases.items():
        related = {owners[i] for i in claimants} | {
            owners[i] for i in by_name.get((copy, alias), [])
        }
        if len(related) > 1:
            for i in related:
                if any(pair(i, j) not in blocked for j in related if j != i):
                    groups[i]["warnings"].append(
                        f"别名「{alias}」与其他候选重叠，请核对"
                    )
    for g in groups.values():
        g["members"].sort()
        g["reasons"] = unique(g["reasons"])
        g["warnings"] = unique(g["warnings"])
    return list(groups.values())
