import pytest

from app.text_candidates import search_keys
from app.text_facts import FactCache, find_conflicts, use_fact_cache
from app.text_refinement import classify


@pytest.mark.parametrize("left,right,reason", [
    ("至少10人", "最多5人", "上下限没有交集"),
    ("人数不少于10人", "人数<10人", "上下限没有交集"),
    ("人数不得少于10人", "人数不能超过9人", "上下限没有交集"),
    ("人数必须大于10人", "人数少于11人", "上下限没有交集"),
    ("人数在10到20人之间", "人数21至30人", "上下限没有交集"),
    ("人数10人至20人", "人数大于20人", "上下限没有交集"),
    ("人数不少于10人且不超过20人", "人数为25人", "数值不满足约束"),
    ("人数至少10人。人数至多20人", "人数为9人", "数值不满足约束"),
    ("人数为10人", "人数小于10人", "数值不满足约束"),
    ("标准版最多支持10人", "标准版最大支持20人", "同一条款的上限不同"),
    ("人数下限为10人", "人数最低为20人", "同一条款的下限不同"),
    ("容量≥1GiB", "容量小于1024MiB", "上下限没有交集"),
    ("保留时长1小时至2小时", "保留时长不超过59分钟", "上下限没有交集"),
    ("系统支持导出报表", "系统暂不支持导出报表", "支持结论不同，请核对生效时间"),
    ("用户可以修改密码", "不允许用户修改密码", "允许与禁止的结论相反"),
])
def test_conflicts_are_retrievable_and_symmetric(left, right, reason):
    cache = FactCache(1024**2, 50)
    with use_fact_cache(cache):
        a, b = search_keys(left), search_keys(right)
        assert any(k.startswith("f") and a[k] != b[k] for k in a.keys() & b.keys())
        assert not cache.rules_out_conflict((left, ""), (right, ""))
        for local in (False, True):
            result, group, _ = classify((left, ""), (right, ""), conflict_only=local)
            assert group == "conflict"
            evidence = result["conflicts"][0]
            assert evidence["reason"] == reason
            reverse = find_conflicts(right, left)[0]
            assert reverse["reason"] == reason
            for field in ("", "_change"):
                assert evidence["left" + field] == reverse["right" + field]
                assert evidence["right" + field] == reverse["left" + field]


@pytest.mark.parametrize("left,right", [
    ("至少10人", "最多20人"), ("最多100人", "不超过100人"),
    ("人数不超过10人", "人数小于10人"), ("人数至少10人", "人数至少20人"),
    ("人数10至20人", "人数20至30人"), ("人数10-20人", "人数为15人"),
    ("人数至少10人且不超过20人", "人数10人以上"),
    ("人数大于10人", "人数不超过11人"), ("金额大于10元", "金额小于11元"),
    ("人数10至20人", "人数至少15人且至多25人"),
    ("人数最多10人。人数最多20人", "人数最多30人"),
    ("人数至少20人。人数最多10人", "人数为5人"),
    ("人数上限为10人", "人数下限为10人"), ("容量<10GB", "容量≤10GB"),
    ("企业版人数≥10人", "个人版人数<10人"),
    ("管理员可以修改密码", "不允许用户修改密码"),
    ("系统暂不支持导出", "系统不支持导出"),
    ("人数至少10人？", "人数不足10人"), ("建议人数至少10人", "人数小于10人"),
    ("文件保留至少10天", "文件保留不超过5个工作日"),
    ("上传限制为1GB", "下载限制为2GB"),
])
def test_compatible_distinct_or_ambiguous_facts(left, right):
    assert not find_conflicts(left, right)
    assert not find_conflicts(right, left)


def test_interval_index_is_canonical_and_evidence_includes_open_boundary():
    def variants(text):
        return {k: v for k, v in search_keys(text).items() if k.startswith("f")}

    expected = variants("人数10至20人")
    assert expected and expected == variants("人数最多20人。人数至少10人。")
    assert expected == variants("人数至少10人且不超过20人")
    change = find_conflicts("人数<10人", "人数≥10人")[0]
    assert (change["left_change"], change["right_change"]) == ("<10人", ">=10人")


def test_different_boundaries_do_not_become_near_duplicates():
    prefix = "请仔细阅读以下条款并确认资料正确。" * 4
    result, group, _ = classify((prefix + "容量<10GB。", ""), (prefix + "容量≤10GB。", ""))
    assert result["kind"] == "difference" and group == "other"


def test_integer_constraints_match_enumeration():
    import operator

    conditions = []
    for symbol, predicate in (("<", operator.lt), ("<=", operator.le), (">", operator.gt),
                              (">=", operator.ge), ("=", operator.eq)):
        for value in range(2, 6):
            allowed = {i for i in range(0, 8) if predicate(i, value)}
            conditions.append((f"人数{symbol}{value}人", allowed))
    for left, xs in conditions:
        for right, ys in conditions:
            assert bool(find_conflicts(left, right)) == xs.isdisjoint(ys), (left, right)


def test_conditional_rules_and_examples_are_not_product_limits():
    assert not find_conflicts("如果人数大于10人则通知主管", "如果人数小于5人则通知主管")
    assert not find_conflicts("人数大约为10人", "人数大约为20人")
    assert not find_conflicts("人数至少10人", "人数最多5人", "v1版本", "v2版本")
