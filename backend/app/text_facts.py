"""Bounded sentence signatures for finding potentially incompatible statements."""

from collections import Counter, OrderedDict, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from sys import getsizeof
from threading import Lock
import re
import unicodedata

from .profiling import timed
from .text_comparison import excerpt
from .text_constraints import OPERATOR_PATTERN, conflict_reason, quantity_frame, valid_group

MAX_TEXT = 16_384
MAX_STATEMENTS = 256
MAX_STATEMENT = 512
BREAKS = re.compile(r"[。！？!?；;\n]+")
SPACES = re.compile(r"\s+")
POLARITY = re.compile(
    r"暂不支持|不支持|不可以|无法使用|禁止使用|允许使用|不允许|禁止|不得|不可(?!能)|不能|"
    r"支持|可以|允许|能否|可(?=退款|退货|导出|导入|申请|使用|访问)"
)
NEGATIVE = {"暂不支持", "不支持", "不可以", "无法使用", "禁止使用", "不允许", "禁止", "不得", "不可", "不能"}
SUPPORT = {"支持", "不支持", "暂不支持"}
PERMISSION_SUBJECT = re.compile(r"(管理员|用户|访客|员工|成员)(?=修改|使用|导入|导出|查看|上传|下载|访问|申请|退款|登录)")
STORAGE_BYTES = {
    "kb": 1000, "mb": 1000**2, "gb": 1000**3, "tb": 1000**4,
    "kib": 1024, "mib": 1024**2, "gib": 1024**3, "tib": 1024**4,
}
NUMBER = r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|[零〇一二两三四五六七八九十百千]+"
UNIT = r"工作日|小时|分钟|秒|天|日|个月|月|年|人|元|次|个|%|[kmgt]i?b(?![a-z])"
NUMBERS = re.compile(
    rf"(?<![a-z0-9.])(?<!\d,)(?:(?P<low>{NUMBER})(?P<low_unit>{UNIT})?(?:至|到|~|—|-))?"
    rf"(?P<number>{NUMBER})(?P<unit>{UNIT})"
)
QUANTITY_CONTEXT = re.compile(
    rf"{OPERATOR_PATTERN}|人数|数量|容量|大小|金额|以上|以下|期限|保留|保存|有效期|有效|间隔|次数|限额|限制|时长|超时|价格|售价|费用|收取|限时|默认"
    r"|内可|内需|内应|内提交|之内|以内|[0-9一二三四五六七八九十百千人次个元天日秒时%gb](?:至|到|~|—|-)"
)
JOIN_BOUNDS = re.compile(r"^,?(?:并且|且|并|同时)")
AMBIGUOUS_QUANTITY = re.compile(r"约为|大约|左右|不等于|≠|或|如果|若|当.+时|则|约[0-9]")
UNCERTAIN = re.compile(r"是否|能否|视情况|不一定|有可能|例如|举例|假设|比如|建议|可选|[？?]")
SCOPE = re.compile(
    r"(?<![a-z0-9])v\d+(?:\.\d+)*(?![0-9.])|\d+(?:\.\d+)*版(?:本)?"
    r"|[\u4e00-\u9fff]{1,5}(?:版(?!本)|会员)|(?:试用|付费|免费|企业|个人|新|老)用户"
    r"|\d{4}年(?:\d{1,2}月(?:\d{1,2}日)?)?|(?:云端|本地|离线|在线|单机|集群)(?:环境|模式|部署)"
)
DIGITS = dict(zip("零〇一二两三四五六七八九", (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
SCALES = {"十": 10, "百": 100, "千": 1000}
TIME_UNITS = {"小时": 3600, "分钟": 60, "秒": 1}


@dataclass(frozen=True, slots=True)
class Fact:
    frame: str
    dimension: str
    value: Decimal | bool
    displayed: str
    sentence: str
    scope: frozenset
    op: str = "="
    declared: bool = False


def normalized(text):
    return unicodedata.normalize("NFKC", text).lower()


def number_value(text):
    if any(char in SCALES for char in text):
        total, digit = 0, None
        for char in text:
            if char in SCALES:
                total += (1 if digit is None else digit) * SCALES[char]
                digit = None
            else:
                digit = DIGITS[char]
        return Decimal(total + (digit or 0))
    if text[0] in DIGITS:
        return Decimal("".join(str(DIGITS[char]) for char in text))
    return Decimal(text)


def statement_parts(body):
    # Keep source sentences intact for evidence. Bound even malformed giant lines.
    text = body[:MAX_TEXT]
    start = 0
    for index, boundary in enumerate(BREAKS.finditer(text)):
        if index >= MAX_STATEMENTS:
            return
        if "？" not in boundary[0] and "?" not in boundary[0]:
            yield text[start:boundary.start()].strip()
        start = boundary.end()
        if index + 1 == MAX_STATEMENTS:
            return
    yield text[start:].strip()


def quantity(number, unit):
    value = number_value(number.replace(",", ""))
    if unit in STORAGE_BYTES:
        return value * STORAGE_BYTES[unit], "byte"
    if unit in TIME_UNITS:
        return value * TIME_UNITS[unit], "秒"
    return value, {"日": "天", "个月": "月"}.get(unit, unit)


def quantity_facts(text, sentence, scope, scope_spans):
    matches = [m for m in NUMBERS.finditer(text)
               if not any(start < m.end() and m.start() < end for start, end in scope_spans)]
    # Only merge clauses explicitly linked as a conjunction, never alternatives.
    if len(matches) == 2 and not any(m["low"] for m in matches):
        first, second = matches
        connector = text[first.end():second.start()]
        join = JOIN_BOUNDS.match(connector)
        if join and second.end() == len(text):
            frame, op, _ = quantity_frame(text[:first.start()], "")
            other, op2, _ = quantity_frame(connector[join.end():], "")
            v, dim = quantity(first["number"], first["unit"])
            w, dim2 = quantity(second["number"], second["unit"])
            if other == "□" and dim == dim2 and {op[0], op2[0]} == {"<", ">"}:
                yield Fact(frame, dim, v, first[0], sentence, scope, op)
                yield Fact(frame, dim, w, second[0], sentence, scope, op2)
                return
    for match in matches:
        prefix, suffix = text[:match.start()], text[match.end():]
        frame, op, declared = quantity_frame(prefix, suffix)
        value, dimension = quantity(match["number"], match["unit"])
        if match["low"]:
            unit = match["low_unit"] or match["unit"]
            low, low_dim = quantity(match["low"], unit)
            if op != "=" or low_dim != dimension or low > value:
                continue
            yield Fact(frame, dimension, low, match["low"] + unit, sentence, scope, ">=")
            yield Fact(frame, dimension, value, match["number"] + match["unit"], sentence, scope, "<=")
        else:
            yield Fact(frame, dimension, value, match[0], sentence, scope, op, declared)


def facts(body, title=""):
    title_scope = frozenset(SCOPE.findall(normalized(title or "")))
    heading_scope = frozenset()
    for sentence in statement_parts(body):
        if not 3 <= len(sentence) <= MAX_STATEMENT:
            continue
        text = SPACES.sub("", normalized(sentence)).strip(".,，、：:")
        scopes = list(SCOPE.finditer(text))
        tokens = [match[0] for match in scopes]
        if sentence.startswith("#") or sentence.endswith(("：", ":")) or text in tokens:
            heading_scope = frozenset(tokens)
            continue
        if UNCERTAIN.search(sentence):
            continue
        scope = heading_scope | title_scope | frozenset(tokens)
        for match in POLARITY.finditer(text):
            modal = match[0]
            dimension = "support" if modal in SUPPORT else "permission"
            frame = text[:match.start()] + "□" + text[match.end():]
            # For 允许使用/禁止使用, keep the action '使用' in the frame.
            if modal.endswith("使用"):
                frame = text[:match.start()] + "□使用" + text[match.end():]
            if not match.start() and modal in {"允许", "不允许", "禁止"}:
                # “不允许用户导出” and “用户可以导出” share the same actor and action.
                actor = PERMISSION_SUBJECT.match(text, match.end())
                if actor:
                    frame = actor[0] + "□" + text[actor.end():]
            if len(frame) >= 3:
                yield Fact(frame, dimension, modal not in NEGATIVE, modal, sentence, scope)
        if QUANTITY_CONTEXT.search(text) and not AMBIGUOUS_QUANTITY.search(text):
            yield from quantity_facts(text, sentence, scope, [match.span() for match in scopes])


FACT_CACHE_BYTES = 16 * 1024**2
FACT_CACHE_INPUT = MAX_TEXT + 512


class FactCache:
    def __init__(self, max_bytes, max_entries, *, track=False):
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        self.entries = OrderedDict()
        self.bytes = self.peak_bytes = 0
        self.lock = Lock()
        self.stats = Counter() if track else None

    def rules_out_conflict(self, left, right):
        """A missing cache entry is unknown. An empty fact index is conclusive."""
        with self.lock:
            a = self.entries.get((left[0][:MAX_TEXT], left[1][:512]))
            b = self.entries.get((right[0][:MAX_TEXT], right[1][:512]))
        # Published indexes are immutable. Use the same frame, unit and scope
        # keys as find_conflicts, without loading or reparsing a cold body.
        lhs = a[0][1] if a is not None else None
        rhs = b[0][1] if b is not None else None
        if (lhs is not None and not lhs) or (rhs is not None and not rhs):
            return True
        return lhs is not None and rhs is not None and lhs.keys().isdisjoint(rhs)

    def get(self, body, title):
        key = body, title
        with self.lock:
            if key in self.entries:
                self.entries.move_to_end(key)
                if self.stats is not None:
                    self.stats["fact_cache_hits"] += 1
                return self.entries[key][0]
            if self.stats is not None:
                self.stats["fact_cache_misses"] += 1
        prepared = build_fact_index(body, title)
        entries, index = prepared
        # Count the retained inputs, containers and evidence conservatively.
        size = getsizeof(body) + getsizeof(title) + getsizeof(entries) + getsizeof(index)
        size += sum(getsizeof(fact) + sum(map(getsizeof, (
            fact.frame, fact.dimension, fact.value, fact.displayed, fact.sentence, fact.scope,
        ))) + sum(map(getsizeof, fact.scope)) for fact in entries)
        size += sum(getsizeof(frame) + getsizeof(values) for frame, values in index.items())
        if size <= self.max_bytes:
            with self.lock:
                if key in self.entries:
                    return self.entries[key][0]
                while len(self.entries) >= self.max_entries or self.bytes + size > self.max_bytes:
                    _, (_, evicted_size) = self.entries.popitem(last=False)
                    self.bytes -= evicted_size
                    if self.stats is not None:
                        self.stats["fact_cache_evictions"] += 1
                self.entries[key] = prepared, size
                self.bytes += size
                self.peak_bytes = max(self.peak_bytes, self.bytes)
        return prepared


_default_fact_cache = FactCache(FACT_CACHE_BYTES, 512)
_run_fact_cache = ContextVar("run_fact_cache", default=None)


@contextmanager
def use_fact_cache(cache):
    token = _run_fact_cache.set(cache)
    try:
        yield
    finally:
        _run_fact_cache.reset(token)


def prepared_facts(body, title):
    body = body[:MAX_TEXT]
    cache = _run_fact_cache.get()
    if cache is not None:
        return cache.get(body, title)
    if len(body) + len(title) > FACT_CACHE_INPUT:
        return build_fact_index(body, title)
    return _default_fact_cache.get(body, title)


@timed("fact_extract", "提取条款与适用范围")
def build_fact_index(body, title):
    entries = tuple(facts(body, title))
    result = defaultdict(dict)
    for fact in entries:
        group = result[fact.frame, fact.dimension, fact.scope]
        identity = fact.op, fact.value
        if identity not in group or fact.declared:
            group[identity] = fact
    # Both retrieval and verification must reject ambiguous or inconsistent lists.
    index = {key: tuple(group.values()) for key, group in result.items() if valid_group(group.values())}
    return entries, index


@timed("fact_compare", "对照条款和冲突证据")
def find_conflicts(left, right, left_title="", right_title=""):
    _, left_facts = prepared_facts(left, left_title[:512])
    _, right_facts = prepared_facts(right, right_title[:512])
    if not left_facts or not right_facts:
        return []
    evidence, seen = [], set()
    for key, lhs in left_facts.items():
        rhs = right_facts.get(key)
        if rhs is None:
            continue
        # Each group has at most one lower and one upper bound.
        reason = None
        for a in lhs:
            for b in rhs:
                reason = conflict_reason(a, b, compare_specs=len(lhs) == len(rhs) == 1)
                if reason:
                    break
            if reason:
                break
        if not reason:
            continue
        sentences = (a.sentence, b.sentence)
        if sentences in seen:
            continue
        seen.add(sentences)
        show_bounds = a.op != b.op
        evidence.append({
            "reason": reason, "left": excerpt(a.sentence), "right": excerpt(b.sentence),
            "left_change": (a.op if show_bounds else "") + a.displayed,
            "right_change": (b.op if show_bounds else "") + b.displayed,
        })
        if len(evidence) == 4:
            break
    return evidence
