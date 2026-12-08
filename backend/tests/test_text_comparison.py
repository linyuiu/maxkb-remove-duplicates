import pytest

from app import text_comparison


def compare(left, right):
    return text_comparison.compare_bodies(
        text_comparison.normalize_body(left), text_comparison.normalize_body(right),
    )


def test_full_body_fast_paths_avoid_alignment_even_for_large_text(monkeypatch):
    def unexpected_alignment(*args, **kwargs):
        pytest.fail("Full equality and containment should not need alignment")

    monkeypatch.setattr(text_comparison, "SequenceMatcher", unexpected_alignment)
    body = "办理说明。\n" * 10_000
    assert compare(body.replace("\n", "\r\n"), body)["kind"] == "exact"
    contained = compare(body + "退款期限为七天。", body)
    assert contained["kind"] == "contains" and contained["containing_side"] == "left"
    assert contained["right_coverage"] == 1
    assert contained["left_coverage"] < 1
    assert "退款期限为七天" in contained["after"]


@pytest.mark.parametrize("left,right", [
    ("签收后7天内可以申请退款。", "签收后30天内可以申请退款。"),
    ("签收后7天内可以申请退款。", "签收后7小时内可以申请退款。"),
    ("可退款。", "不可退款。"),
    ("可退款。", "仅黄金会员可退款。"),
    ("退款期限为七天。", "退款期限为三十天。"),
])
def test_critical_change_beats_near_similarity_and_word_substrings(left, right):
    result = compare(left, right)
    assert result["kind"] == "difference"
    assert result["critical"] and result["differences"]


def test_alignment_reports_both_coverage_values_and_difference():
    result = compare("签收后可以申请退款，请在工作时间联系销售人员办理。",
                     "签收后可申请退款，请在工作时间联系销售人员办理。")
    assert result["kind"] == "near"
    assert result["left_coverage"] < result["right_coverage"]
    assert result["differences"][0]["left_change"] == "以"
    assert result["differences"][0]["right_change"] == ""


def test_shared_template_has_low_full_body_coverage():
    result = compare("请遵守操作规范。液体采样设备在通风柜中运行。",
                     "请遵守操作规范。服务台提供工资税费报表。")
    assert result["kind"] == "local"
    assert 0 < result["left_coverage"] < 0.85
    assert 0 < result["right_coverage"] < 0.85


def test_alignment_budget_preserves_candidates_for_manual_review(monkeypatch):
    monkeypatch.setattr(text_comparison, "MAX_DIFF_WORK", 20)
    assert compare("签收后由售后服务管理中心申请退款。", "签收后由运营值班部门申请退款。")["reason"] == "limit"
    assert compare("左" * 17_000, "右" * 17_000) == {"kind": "review", "reason": "limit"}


def test_large_unbroken_clause_aligns_only_the_changed_number():
    tail = "请根据账户提示提交凭证并填写订单资料" * 200
    result = compare("退款期限为7天" + tail, "退款期限为30天" + tail)
    assert result["kind"] == "difference"
    assert result["differences"][0]["left_change"] == "7"
    assert result["differences"][0]["right_change"] == "30"


def test_conflicts_use_local_statement_even_with_unrelated_paragraph_content():
    from app.text_refinement import classify

    lhs = "请登录控制台查看日常报表。" * 20 + "标准版最多支持10人。"
    rhs = "工单由现场服务人员处理并转交其他部门。" * 20 + "标准版最多支持20人。"
    result, group, _ = classify((lhs, ""), (rhs, ""))
    assert group == "conflict"
    assert result["left_coverage"] < 0.20
    evidence = result["conflicts"][0]
    assert (evidence["left_change"], evidence["right_change"]) == ("10人", "20人")


@pytest.mark.parametrize("lhs,rhs,left_title,right_title", [
    ("标准版最多支持10人。", "专业版最多支持20人。", "", ""),
    ("支持导出。", "不支持导出。", "v1导出", "v2导出"),
    ("## 试用用户\n支持导出。", "## 付费用户\n不支持导出。", "", ""),
    ("## 云端部署\n支持导出。", "## 本地部署\n不支持导出。", "", ""),
    ("保存期限为七天。", "保存期限为7日。", "", ""),
    ("文件保留60分钟。", "文件保留1小时。", "", ""),
    ("最多支持10人。最多支持20人。", "最多支持10人。", "", ""),
])
def test_conflicts_do_not_treat_scope_or_equivalent_values_as_disagreements(lhs, rhs, left_title, right_title):
    from app.text_facts import find_conflicts

    assert find_conflicts(lhs, rhs, left_title, right_title) == []


def test_text_search_can_retrieve_polarity_variants_without_shared_trigrams():
    from app.text_candidates import search_keys

    lhs = search_keys("可退款。")
    rhs = search_keys("不可退款。")
    assert any(key.startswith("f") for key in set(lhs) & set(rhs))


def test_model_evidence_requires_verbatim_quotes(monkeypatch):
    import json

    import httpx
    from app import text_semantic_review

    result = {"relation": "conflict", "left_quote": "可以预览", "right_quote": "仅提供下载"}

    def answer(request):
        assert json.loads(request.content)["stream"] is False
        return httpx.Response(200, json={"response": json.dumps(result)})

    make_client = httpx.Client
    monkeypatch.setattr(text_semantic_review.httpx, "Client",
                        lambda **_: make_client(transport=httpx.MockTransport(answer)))
    model = ("http://localhost:11434/api/generate", "local-model")
    left, right = ("可以预览当前文件。", ""), ("仅提供下载功能。", "")
    assert text_semantic_review.review(model, left, right, [])[0]["source"] == "model"
    result["left_quote"] = "原文没有这句"
    assert text_semantic_review.review(model, left, right, []) == []
