"""Bounded literal comparison of stored paragraph bodies."""

from difflib import SequenceMatcher
from functools import lru_cache
import re

from .profiling import count, measure, timed
from .text_constraints import OPERATOR_PATTERN

BODY_EDGE_WHITESPACE = " \t\r\n\f\v"
MAX_ALIGN_CHARS = 16_384
MAX_CLAUSES = 256
MAX_CLAUSE_CHARS = 512
MAX_DIFF_WORK = 300_000
MAX_CACHED_DIFF_CHARS = 128
MAX_EVIDENCE = 4
EVIDENCE_CHARS = 100
NEAR_COVERAGE = 0.85
BOUNDARIES = "。！？!?；;\n"
CLAUSE_END = re.compile(r"(?<=[。！？!?；;\n])")
KEY_TERMS = re.compile(
    r"[+−-]?\d+(?:[.,]\d+)*(?:[ \t]*(?:(?i:[kmgt]i?b)|%|％|小时|分钟|工作日|天|日|个月|月|年|秒|元|米|公斤|克|次|个))?"
    r"|[零〇一二两三四五六七八九十百千万亿]+(?:小时|分钟|工作日|天|日|个月|月|年|秒|元|米|公斤|克|次|个)"
    rf"|{OPERATOR_PATTERN}"
    r"|不再|不得|禁止|无需|不必|不可|不能|不允许|不支持|未满|未|无|不"
    r"|仅限|仅|必须|至少|至多|除非"
)
RANKS = {"conflict": 5, "exact": 4, "contains": 3, "near": 2, "difference": 1, "review": 1, "local": 0}


def normalize_body(body):
    return (body or "").replace("\r\n", "\n").replace("\r", "\n").strip(BODY_EDGE_WHITESPACE)


def excerpt(text):
    if len(text) <= EVIDENCE_CHARS:
        return text
    half = EVIDENCE_CHARS // 2
    return text[:half] + "…" + text[-half:]


def bounded_containment(long_body, short_body):
    """Locate a complete clause, keeping a word embedded in a negation out."""
    start = 0
    for _ in range(64):
        start = long_body.find(short_body, start)
        if start < 0:
            return None
        end = start + len(short_body)
        before = start - 1
        while before >= 0 and long_body[before] in " \t":
            before -= 1
        after = end
        while after < len(long_body) and long_body[after] in " \t":
            after += 1
        if (before < 0 or long_body[before] in BOUNDARIES) and (
            after == len(long_body) or short_body[-1] in BOUNDARIES or long_body[after] in BOUNDARIES
        ):
            return start
        start += 1
    return None


@lru_cache(maxsize=2048)
def split_short_body(body):
    return CLAUSE_END.split(body)


def split_body(body):
    return split_short_body(body) if len(body) <= 4096 else CLAUSE_END.split(body)


def key_terms(clause):
    return [term.replace(" ", "").replace("\t", "") for term in KEY_TERMS.findall(clause)]


def common_edges(left, right):
    limit = min(len(left), len(right))
    prefix = suffix = 0
    while prefix < limit and left[prefix] == right[prefix]:
        prefix += 1
    while suffix < limit - prefix and left[-1 - suffix] == right[-1 - suffix]:
        suffix += 1
    return prefix, suffix


@lru_cache(maxsize=8192)
def short_diff(left, right):
    matcher = SequenceMatcher(None, left, right, autojunk=False)
    blocks = matcher.get_matching_blocks()
    return sum(block.size for block in blocks), tuple(matcher.get_opcodes())


@timed("body_compare", "正文一致、包含与重合判断")
def compare_bodies(left, right, *, duplicates_only=False):
    """Compare normalized bodies, with comparison coverage for each side."""
    if not left or not right:
        return {"kind": "review", "reason": "empty"}
    if left == right:
        return {"kind": "exact", "left_coverage": 1, "right_coverage": 1}

    if len(left) != len(right):
        left_longer = len(left) > len(right)
        long_body, short_body = (left, right) if left_longer else (right, left)
        start = bounded_containment(long_body, short_body)
        if start is not None:
            end = start + len(short_body)
            coverage = len(short_body) / len(long_body)
            return {
                "kind": "contains",
                "containing_side": "left" if left_longer else "right",
                "left_coverage": coverage if left_longer else 1,
                "right_coverage": 1 if left_longer else coverage,
                "location": [start, end],
                "match": excerpt(short_body),
                "before": long_body[max(0, start - EVIDENCE_CHARS):start],
                "after": long_body[end:end + EVIDENCE_CHARS],
            }

    if max(len(left), len(right)) > MAX_ALIGN_CHARS:
        return {"kind": "review", "reason": "limit"}
    # After containment, common characters cannot exceed the shorter length.
    below_near_length_bound = min(len(left), len(right)) * 20 < max(len(left), len(right)) * 17
    if below_near_length_bound:
        count("near_length_bound_candidates")
        if duplicates_only:
            count("supplement_alignment_skipped")
            return None
    with measure("clause_align", "分句对齐"):
        left_clauses = split_body(left)
        right_clauses = split_body(right)
        if max(len(left_clauses), len(right_clauses)) <= MAX_CLAUSES:
            clauses = SequenceMatcher(None, left_clauses, right_clauses, autojunk=False).get_opcodes()
        else:
            clauses = None
    if clauses is None:
        return {"kind": "review", "reason": "limit"}

    common = 0
    work_left = MAX_DIFF_WORK
    limited = False
    changes = []
    critical = []
    for tag, i, j, k, m in clauses:
        if tag == "equal":
            common += sum(map(len, left_clauses[i:j]))
            continue
        if tag != "replace":
            removed, added = "".join(left_clauses[i:j]), "".join(right_clauses[k:m])
            found = critical if KEY_TERMS.search(removed or added) else changes
            if len(found) < MAX_EVIDENCE:
                found.append({"left_change": excerpt(removed), "right_change": excerpt(added)})
            continue
        changed = zip(left_clauses[i:j], right_clauses[k:m]) if j - i == m - k else [
            ("".join(left_clauses[i:j]), "".join(right_clauses[k:m])),
        ]
        for a, b in changed:
            prefix, suffix = common_edges(a, b)
            a_middle = a[prefix:len(a) - suffix]
            b_middle = b[prefix:len(b) - suffix]
            common += prefix + suffix
            work = len(a_middle) * len(b_middle)
            if max(len(a_middle), len(b_middle)) > MAX_CLAUSE_CHARS or work > work_left:
                limited = True
                continue
            work_left -= work
            # With one empty side, there is no shared middle and the change
            # has one known span. Avoid allocating a character matcher.
            diff = None
            opcodes = None
            shared_middle = 0
            if a_middle and b_middle:
                with measure("char_align", "变化片段字符对齐"):
                    if len(a_middle) + len(b_middle) <= MAX_CACHED_DIFF_CHARS:
                        shared_middle, opcodes = short_diff(a_middle, b_middle)
                    else:
                        diff = SequenceMatcher(None, a_middle, b_middle, autojunk=False)
                        shared_middle = sum(block.size for block in diff.get_matching_blocks())
            common += shared_middle
            same = prefix + suffix + shared_middle
            important = 2 * same >= 0.55 * (len(a) + len(b)) and key_terms(a) != key_terms(b)
            found = critical if important else changes
            if len(found) >= MAX_EVIDENCE or (not a_middle and not b_middle):
                continue
            if opcodes is None:
                with measure("diff_evidence", "生成差异定位"):
                    opcodes = (diff.get_opcodes() if diff is not None else
                               [("replace", 0, len(a_middle), 0, len(b_middle))])
            for op, a_start, a_end, b_start, b_end in opcodes:
                if op == "equal" or len(found) >= MAX_EVIDENCE:
                    continue
                a_start, a_end = a_start + prefix, a_end + prefix
                b_start, b_end = b_start + prefix, b_end + prefix
                found.append({
                    "left": excerpt(a[max(0, a_start - 22):min(len(a), a_end + 22)]),
                    "right": excerpt(b[max(0, b_start - 22):min(len(b), b_end + 22)]),
                    "left_change": excerpt(a[a_start:a_end]),
                    "right_change": excerpt(b[b_start:b_end]),
                })

    left_coverage, right_coverage = common / len(left), common / len(right)
    if critical:
        kind = "difference"
    elif limited:
        kind = "review"
    elif min(left_coverage, right_coverage) >= NEAR_COVERAGE:
        kind = "near"
    else:
        kind = "local"
        if below_near_length_bound:
            count("near_length_bound_local")
    return {
        "kind": kind,
        "reason": "limit" if limited else None,
        "left_coverage": None if limited else left_coverage,
        "right_coverage": None if limited else right_coverage,
        "differences": critical + changes[:MAX_EVIDENCE - len(critical)],
        "critical": len(critical),
    }
