"""Resolve references against authorized summaries only. Never change task bindings."""

import re
from dataclasses import dataclass

from anlan.business_query.contracts import QueryReference

_UUID = re.compile(r"(?<![\w-])([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})(?![\w-])",
                   re.I | re.ASCII)
_ORDINAL = re.compile(r"第([一二两三四五六七八九十\d]+)(?:[个项份单条笔张]|(?=次?申请))")
_CHOICE = re.compile(r"(?:我选|选择|选)?\s*第?([一二两三四五六七八九十\d]{1,3})"
                     r"[个项份单条笔张]?[。！!]?")
_VAGUE = re.compile(r"之前|以前|上次|刚才|先前|前面|上一|最早|最近|那个|那项|那份|另[外一]|前一个")
_CURRENT = {"", "我", "我的", "这", "这个", "这项", "这份", "当前", "现在", "本次", "目前",
            "当前的", "这次", "我当前", "我现在", "这个的", "我的当前", "当前这份"}


def _number(value):
    if value.isascii():
        return int(value) if len(value) <= 3 else 0
    lookup = "零一二三四五六七八九"
    value = value.replace("两", "二")
    if "十" in value:
        high, _, low = value.partition("十")
        if len(high) <= 1 and len(low) <= 1 and high in lookup and low in lookup:
            return 10 * lookup.index(high or "一") + lookup.index(low or "零")
    return lookup.index(value) if len(value) == 1 and value in lookup else 0


def previous_choice(raw, text):
    """Only the immediately preceding completed turn can supply an ordered choice."""
    match = _CHOICE.fullmatch(text.strip())
    if not match:
        return None
    for message in reversed(raw["messages"]):
        if message["role"] != "user" or message["status"] == "pending":
            continue
        result = message.get("result") or {}
        if result.get("revision") != raw["revision"] - 1 or not result.get("query_reference"):
            return None
        ref = QueryReference.model_validate(result["query_reference"])
        if ref.candidate_task_ids:
            n = _number(match[1])
            target = (ref.candidate_task_ids[n - 1]
                      if 1 <= n <= len(ref.candidate_task_ids) else None)
            return ref.query_type, target
        return None
    return None


def session_order(raw):
    """First appearance in this conversation, independent of last update time."""
    ids = [((m.get("result") or {}).get("active_task_id")) for m in raw["messages"]
           if m["role"] == "user" and m["status"] == "completed"]
    return list(dict.fromkeys(t for t in ids if t))


@dataclass(frozen=True)
class Reference:
    name: str = ""
    ordinal: int | None = None

    def matches(self, items, order):
        if self.ordinal is not None:
            if not 1 <= self.ordinal <= len(order):
                return []
            return [i for i in items if i["task_id"] == order[self.ordinal - 1]]
        if not self.name:
            return []
        name = self.name.casefold()
        pattern = re.escape(name)
        if name.isascii():
            pattern = rf"(?<![a-z0-9]){pattern}(?![a-z0-9])"
        return [i for i in items if any(
            re.search(pattern, re.sub(r"\s+", "", i.get(k, "")).casefold())
            for k in ("location", "object"))]


def identify(text, proposed=None, hint=None):
    """Return (explicit id, reference). Only a truly unqualified query defaults to active."""
    clause = re.split(r"[？?。；;！!]", text, maxsplit=1)[0].strip()
    ids = list(dict.fromkeys(_UUID.findall(clause)))
    if ids:
        return (ids[0], None) if len(ids) == 1 else (None, Reference())
    explicit = re.search(r"(?:申请|任务)(?:编号)?\s+([A-Za-z0-9._:-]{2,100})(?![A-Za-z0-9._:-])",
                         clause)
    if explicit and "-" in explicit[1]:
        return explicit[1], None
    compact = re.sub(r"\s+", "", clause)
    ordinals = _ORDINAL.findall(compact)
    if ordinals:
        return None, Reference(ordinal=_number(ordinals[0]) if len(ordinals) == 1 else None)
    vague = _VAGUE.search(compact)
    prefix = re.sub(r"^(?:请问|麻烦|请|帮我|查一下|查询一下|查询|看看|查查|查|看一下|我想知道|"
                    r"之前|以前|上次|刚才|我之前|我的|我想了解|关于|帮忙|一下|告诉我|，)++",
                    "", compact)
    name = re.split(r"(?:动火作业|动火|作业|申请|任务|材料|处于|现在|当前|目前|进度|状态|怎么样|"
                    r"怎么提交|下一步|缺哪些|还缺|什么状态|轮到谁|为什么|如何|附件|不能|"
                    r"重新提交|怎么|谁在|是否|什么|审核|有进展)", prefix, maxsplit=1)[0]
    name = name.rstrip("的")
    if name and name not in _CURRENT and not _VAGUE.search(name):
        return None, Reference(name)
    if match := re.search(r"(?:申请|任务)([a-zA-Z0-9_-]+)", compact):
        return None, Reference(match[1])
    if hint and hint in clause:
        label = re.sub(r"\s+", "", hint).rstrip("的")
        if label not in _CURRENT and not _VAGUE.search(label):
            return None, Reference(label)
    if vague or (proposed and proposed in clause):
        return None, Reference()
    if re.search(r"(?:申请|任务)(?:编号|[：:])|[A-Za-z0-9]+(?:罐区|车间|库房)", compact):
        return None, Reference()
    return None, None


def named_write(text):
    """A named write must go through task selection before the active-task write flow."""
    clause = re.split(r"[。；;？?!！]", text, maxsplit=1)[0].strip()
    if not re.search(r"提交|修改|补充|更新|改成|改为", clause):
        return False
    if re.match(r"^(?:要求补充|重新提交申请|完成材料核查)[：:]", clause):
        return False
    if _UUID.search(clause) or _ORDINAL.search(clause) or _VAGUE.search(clause):
        return True
    if re.search(r"(?:申请|任务)\s*[A-Za-z0-9]", clause):
        return True
    prefix = re.sub(r"^(?:帮我|请|把|将|给|提交|修改|补充|更新|一下|为)++", "", clause)
    match = re.match(r"(.{1,100}?)(?:动火申请|申请|任务)", prefix)
    return bool(match and match[1].rstrip("的") not in _CURRENT | {"动火", "重新"})
