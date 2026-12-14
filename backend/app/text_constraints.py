"""Normalize explicit quantity constraints without discarding subject or scope."""

import re

OPERATORS = {
    "<=": ("不超过", "不得超过", "不能超过", "不得高于", "不得大于", "不能大于", "不能高于",
           "不高于", "不大于", "小于等于", "至多", "最多", "上限", "最高", "最大值", "最大", "<=", "≤"),
    ">=": ("不低于", "不得低于", "不得小于", "不得少于", "不能低于", "不能少于", "不能小于",
           "不少于", "不小于", "大于等于", "至少", "最少", "下限", "最低", "最小值", "最小", ">=", "≥"),
    "<": ("低于", "小于", "少于", "不足", "<"),
    ">": ("高于", "大于", "超过", "多于", ">"),
    "=": ("等于", "="),
}
OPERATOR = {word: op for op, words in OPERATORS.items() for word in words}
OPERATOR_PATTERN = "|".join(map(re.escape, sorted(OPERATOR, key=len, reverse=True)))
BOUND = re.compile(rf"(?P<word>{OPERATOR_PATTERN})(?:为|是|:)?(?P<verb>支持|允许|保留|保存|容纳|使用|上传|下载|导出|导入)?$")
DECLARED = {"最高", "最低", "上限", "下限", "最大", "最小", "最大值", "最小值", "最多", "最少"}
INTEGER_UNITS = {"人", "次", "个"}


def quantity_frame(prefix, suffix):
    """Keep the action in the key even when it occurs after the operator."""
    if prefix.endswith("在") and suffix.startswith("之间"):
        return prefix[:-1] + "□" + suffix[2:], "=", False
    bound = BOUND.search(prefix)
    if bound:
        word = bound["word"]
        subject = prefix[:bound.start()].removesuffix("为").removesuffix("必须")
        if subject.endswith(("不", "非", "未", "不能", "不得")):
            return prefix + "□" + suffix, "=", False
        verb = bound["verb"] or ""
        return subject + verb + "□" + suffix, OPERATOR[word], word in DECLARED
    for ending, op in (("以上", ">="), ("以下", "<="), ("以内", "<=")):
        if suffix.startswith(ending):
            return prefix + "□" + suffix[len(ending):], op, False
    return prefix.removesuffix("为") + "□" + suffix, "=", False


def disjoint(lower, upper):
    if lower.value == upper.value:
        return lower.op == ">" or upper.op == "<"
    if lower.value > upper.value:
        return True
    # Consecutive integer endpoints with both ends open contain no count.
    return (lower.dimension in INTEGER_UNITS and lower.op == ">" and upper.op == "<"
            and lower.value == int(lower.value) and upper.value - lower.value == 1)


def valid_group(values):
    """Allow one unambiguous interval. Lists of alternatives stay unclassified."""
    if len(values) == 1:
        return True
    if len(values) != 2:
        return False
    a, b = values
    if a.op.startswith("<"):
        a, b = b, a
    return a.op.startswith(">") and b.op.startswith("<") and not disjoint(a, b)


def conflict_reason(a, b, *, compare_specs):
    if a.op == b.op == "=":
        if a.value == b.value:
            return None
        if "暂不支持" in (a.displayed, b.displayed):
            return "支持结论不同，请核对生效时间"
        return {"support": "支持结论相反", "permission": "允许与禁止的结论相反"}.get(
            a.dimension, "同一条款的数值不同",
        )
    if a.op[0] == b.op[0]:
        # Ordinary requirements can be satisfied together. A declared maximum
        # or minimum is itself a specification, so compare its stated value.
        if compare_specs and a.declared and b.declared and a.value != b.value:
            return "同一条款的上限不同" if a.op[0] == "<" else "同一条款的下限不同"
        return None
    if a.op.startswith("<") or b.op.startswith(">"):
        a, b = b, a
    if disjoint(a, b):
        return "数值不满足约束" if "=" in (a.op, b.op) else "上下限没有交集"
    return None
