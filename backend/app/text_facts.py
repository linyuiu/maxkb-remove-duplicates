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

MAX_TEXT = 16_384
MAX_STATEMENTS = 256
MAX_STATEMENT = 512
BREAKS = re.compile(r"[。！？!?；;\n]+")
SPACES = re.compile(r"\s+")
POLARITY = re.compile(
    r"不支持|无法使用|禁止使用|允许使用|不允许|禁止|不得|不可(?!能)|不能|"
    r"支持|可以|允许|能否|可(?=退款|退货|导出|导入|申请|使用|访问)"
)
NEGATIVE = {"不支持", "无法使用", "禁止使用", "不允许", "禁止", "不得", "不可", "不能"}
SUPPORT = {"支持", "不支持"}
NUMBERS = re.compile(
    r"(?<![a-z0-9.])[-+]?\d+(?:\.\d+)?(?=[ \t]*(?:工作日|小时|分钟|秒|天|日|个月|月|年|人|元|次|个|%|gb|mb|tb))"
    r"|[零〇一二两三四五六七八九十百千]+(?=[ \t]*(?:工作日|小时|分钟|秒|天|日|个月|月|年|人|元|次|个))"
)
UNIT = re.compile(r"工作日|小时|分钟|秒|天|日|个月|月|年|人|元|次|个|%|gb|mb|tb")
QUANTITY_CONTEXT = re.compile(r"最多|最少|至少|至多|上限|下限|最大|最小|期限|保留|保存|有效期|有效|间隔|次数|限额|限制|时长|超时|价格|售价|费用|收取|限时|默认|内可|内需|内应|内提交|之内|以内|不超过|不低于")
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
    return (part.strip() for part in BREAKS.split(body[:MAX_TEXT], maxsplit=MAX_STATEMENTS)[:MAX_STATEMENTS])


def facts(body, title=""):
    title_scope = frozenset(SCOPE.findall(normalized(title or "")))
    heading_scope = frozenset()
    for sentence in statement_parts(body):
        if not 3 <= len(sentence) <= MAX_STATEMENT:
            continue
        text = SPACES.sub("", normalized(sentence)).strip(".,，、：:")
        tokens = SCOPE.findall(text)
        if sentence.startswith("#") or sentence.endswith(("：", ":")) or text in tokens:
            heading_scope = frozenset(tokens)
            continue
        if UNCERTAIN.search(sentence):
            continue
        scope = heading_scope | title_scope | frozenset(tokens)
        scope_spans = [match.span() for match in SCOPE.finditer(text)]
        for match in POLARITY.finditer(text):
            modal = match[0]
            dimension = "support" if modal in SUPPORT else "permission"
            frame = text[:match.start()] + "□" + text[match.end():]
            # For 允许使用/禁止使用, keep the action '使用' in the frame.
            if modal.endswith("使用"):
                frame = text[:match.start()] + "□使用" + text[match.end():]
            if len(frame) >= 3:
                yield Fact(frame, dimension, modal not in NEGATIVE, modal, sentence, scope)
        if QUANTITY_CONTEXT.search(text):
            for match in NUMBERS.finditer(text):
                unit = UNIT.match(text, match.end())
                if unit is None or any(start <= match.start() < end for start, end in scope_spans):
                    continue
                value, dimension = number_value(match[0]), unit[0]
                if dimension in TIME_UNITS:
                    value *= TIME_UNITS[dimension]
                    dimension = "秒"
                elif dimension == "日":
                    dimension = "天"
                elif dimension == "个月":
                    dimension = "月"
                frame = text[:match.start()] + "□" + text[unit.end():]
                yield Fact(frame, dimension, value, text[match.start():unit.end()], sentence, scope)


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
        result[fact.frame, fact.dimension, fact.scope].setdefault(fact.value, fact)
    return entries, result


@timed("fact_compare", "对照条款和冲突证据")
def find_conflicts(left, right, left_title="", right_title=""):
    _, left_facts = prepared_facts(left, left_title[:512])
    _, right_facts = prepared_facts(right, right_title[:512])
    if not left_facts or not right_facts:
        return []
    evidence, seen = [], set()
    for key, lhs in left_facts.items():
        rhs = right_facts.get(key)
        # Disjoint single values produce clearer evidence than lists or exceptions.
        if rhs is None or len(lhs) != 1 or len(rhs) != 1 or lhs.keys() == rhs.keys():
            continue
        a, b = next(iter(lhs.values())), next(iter(rhs.values()))
        sentences = (a.sentence, b.sentence)
        if sentences in seen:
            continue
        seen.add(sentences)
        reason = {"support": "支持结论相反", "permission": "允许与禁止的结论相反"}.get(a.dimension, "同一条款的数值不同")
        evidence.append({
            "reason": reason, "left": excerpt(a.sentence), "right": excerpt(b.sentence),
            "left_change": a.displayed, "right_change": b.displayed,
        })
        if len(evidence) == 4:
            break
    return evidence
