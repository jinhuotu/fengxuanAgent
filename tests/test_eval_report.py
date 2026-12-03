"""纯函数覆盖批次可靠性、引用指标、去重和渲染。"""
from copy import deepcopy
from xml.etree import ElementTree

from evals.eval_report import render_markdown, render_svg, summarize


# 做什么：构造不含正文的核对快照
# 入参：资料总数、标注、有据与两个编号列表
# 返回：一次第 4 步的扁平报告
def verification(total, cited, supported, missing=(), uncited=()):
    return {"step_status": 2 if total else 4, "summary": None, "total": total, "cited": cited,
            "supported": supported, "missing": list(missing), "uncited": list(uncited), "truncated": False}


# 做什么：构造一个供汇总的题次
# 入参：题号、终态、耗时、期望、核对结果以及期望证据数
# 返回：一次精简执行，默认使用四个终态工序
def execution(case_id, status, elapsed, expect, verify, evidence_count):
    steps = [{"seq": number, "role": number, "status": 2, "elapsed_ms": 10}
             for number in range(1, 5)]
    if verify is None:
        steps.pop()
    else:
        steps[-1]["status"] = verify["step_status"]
    return {"case_id": f"case-{case_id}", "repeat": 1, "run_id": case_id, "request_id": f"request-{case_id}",
            "status": status, "elapsed_ms": elapsed, "expect": expect, "verify": verify, "steps": steps,
            "step_count": len(steps), "evidence_count": evidence_count, "model": "eval-test-model"}


# 做什么：准备覆盖指标边界的八条手工样本
# 入参：无
# 返回：按题号排序的样本，含一种误召回与一种漏标
def sample_rows():
    truncated = verification(4, 3, 2, missing=[11], uncited=[3, 4])
    truncated.update(truncated=True, verdicts=[{"index": 11, "verdict": "missing"}])
    rows = [
        execution(1, 2, 100, "citations", verification(2, 2, 2), 2),
        execution(2, 2, 200, "citations", verification(2, 3, 2, missing=[9]), 2),
        execution(3, 2, 300, "citations", verification(3, 1, 1, uncited=[2, 3]), 3),
        execution(4, 2, 400, "citations", verification(2, 0, 0, uncited=[1, 2]), 2),
        execution(5, 3, 500, "empty_evidence", verification(0, 0, 0), 1),
        execution(6, 4, 900, "citations", None, 0),
        execution(7, 2, 600, "citations", truncated, 4),
        execution(8, 5, 950, "open", verification(5, 2, 2, uncited=[3, 4, 5]), 5),
    ]
    rows[-1]["steps"][-1]["status"] = 1
    return rows


# 做什么：验证八条样本的 A/B 组每项数值和异常命中
# 入参：无
# 返回：无；分母、分位数或异常口径错误时断言失败
def test_summarize_reliability_and_citation_rates():
    summary = summarize(sample_rows())
    assert summary["execution_count"] == summary["case_count"] == 8
    assert summary["A"] == {
        "success_count": 5, "degraded_count": 1, "failed_count": 1, "interrupted_count": 1,
        "success_rate": 5 / 8, "degraded_rate": 1 / 8, "failed_rate": 1 / 8, "interrupted_rate": 1 / 8,
        "four_step_rate": 6 / 8, "verify_execution_rate": 7 / 8, "p50_ms": 350, "p90_ms": 550,
    }
    assert summary["B"] == {
        "eligible_count": 6, "annotation_rate": 5 / 6, "precision": 9 / 11,
        "out_of_range_rate": 2 / 11, "utilization": 9 / 18, "no_violation_rate": 4 / 6,
        "full_pass_rate": 1 / 6, "zero_annotation_rate": 1 / 6, "skip_rate": 1 / 8,
        "out_of_range_runs": 2,
        "by_expect": {
            "citations": {"eligible_count": 5, "cited": 9, "supported": 7, "total": 13,
                          "out_of_range_runs": 2, "precision": 7 / 9, "utilization": 7 / 13},
            "open": {"eligible_count": 1, "cited": 2, "supported": 2, "total": 5,
                     "out_of_range_runs": 0, "precision": 1, "utilization": 2 / 5},
        },
    }
    expected = summary["anomalies"]
    assert [item["run_id"] for item in expected["unexpected_recall"]] == [5]
    assert [item["run_id"] for item in expected["missing_annotation"]] == [4]
    assert [item["run_id"] for item in expected["failed_or_interrupted"]] == [6, 8]
    markdown = render_markdown("batch", "2026-12-02T16:10:00", sample_rows(), summary)
    for label in ("通过", "部分通过", "跳过", "未执行"):
        assert f"| {label} |" in markdown
    assert_citation_breakdown_markdown(markdown)


# 做什么：核对总览的越界执行数和引用分母表
# 入参：八条手工样本生成的 Markdown
# 返回：无；小节位置、计数或比例不符时断言失败
def assert_citation_breakdown_markdown(markdown):
    assert "**B 引用质量** · M=6 · 越界执行 2/6" in markdown
    assert markdown.index("## 总览") < markdown.index("## 引用分母分解") < markdown.index("## 逐题")
    assert "| citations | 5 | 9/7 | 13 | 2 | 77.8% | 53.8% |" in markdown
    assert "| open | 1 | 2/2 | 5 | 0 | 100.0% | 40.0% |" in markdown


# 做什么：确认期望无资料的执行有核对资料时计入分母
# 入参：无
# 返回：无；未纳入分母或分组比例不符时断言失败
def test_empty_evidence_with_material_counts():
    row = execution(1, 3, 100, "empty_evidence", verification(2, 1, 1), 2)
    citation = summarize([row])["B"]
    assert citation["eligible_count"] == 1
    assert citation["precision"] == 1
    assert citation["by_expect"]["empty_evidence"]["eligible_count"] == 1
    assert citation["by_expect"]["empty_evidence"]["utilization"] == 1 / 2


# 做什么：证明逐条判定的截断情况不会影响任何指标分母
# 入参：无
# 返回：无；删除或增加回放明细后汇总应完全一致
def test_truncated_verdicts_use_flat_metrics():
    rows = sample_rows()
    baseline = summarize(rows)
    rows[6]["verify"]["verdicts"] = []
    assert summarize(rows) == baseline
    rows[6]["verify"]["verdicts"] = [{"index": 1, "verdict": "supported"}] * 20
    assert summarize(rows) == baseline


# 做什么：区分分母为零和实际比率为零，并验证 Markdown 显示
# 入参：无
# 返回：无；未知比例应显示为破折号，真实零值仍显示百分比
def test_zero_denominators_remain_unknown():
    empty = summarize([])
    assert empty["A"]["success_rate"] is None
    assert empty["A"]["p90_ms"] is None
    assert empty["B"]["annotation_rate"] is None
    assert empty["B"]["skip_rate"] is None
    assert empty["C"]["status_agreement"] is None
    assert empty["D"]["mean_tokens"] is None
    rows = [sample_rows()[3]]
    summary = summarize(rows)
    assert summary["B"]["annotation_rate"] == 0
    assert summary["B"]["precision"] is None
    assert summary["B"]["out_of_range_rate"] is None
    markdown = render_markdown("batch", "2026-12-02T16:10:00", rows, summary)
    assert "标注率 0.0%" in markdown
    assert "精确率 —" in markdown and "越界率 —" in markdown
    assert "核对只回答编号是否指向本轮资料，不判断资料是否支持该句；语义正确性另由 10 条人工抽检校验。" in markdown


# 做什么：检查对比图包含指标、批次、色值与合法的 XML
# 入参：无
# 返回：无；遗漏指标或为未知值画柱时断言失败
def test_svg_labels_and_missing_bars():
    svg = render_svg("batch-a", summarize(sample_rows()), "batch-b", summarize([]))
    root = ElementTree.fromstring(svg)
    for label in ("成功率", "四步齐全率", "标注率", "精确率", "资料利用率", "无越界率"):
        assert label in svg
    assert root.attrib["width"] == "900" and root.attrib["height"] == "420"
    assert "#2457cb" in svg and "#9aa1ad" in svg
    assert "batch-a" in svg and "batch-b" in svg and "100%" in svg
    assert "62.5%" in svg and svg.count(">—</text>") == 6
    rectangles = root.findall(".//{http://www.w3.org/2000/svg}rect")
    assert sum(node.attrib.get("fill") == "#9aa1ad" for node in rectangles) == 1


# 做什么：验证题次覆盖、跨题工单去重及 C/D 组观测值
# 入参：无
# 返回：无；旧行或缺失用量不得污染指标
def test_latest_attempts_consistency_and_efficiency():
    first, second = sample_rows()[:2]
    second["case_id"] = first["case_id"]
    second["repeat"] = 2
    second["status"] = 3
    duplicate = {**second, "case_id": "old-case"}
    stale = {**deepcopy(first), "run_id": 100, "request_id": "stale", "elapsed_ms": 1000}
    usage = {"request-1": {"prompt_tokens": 20, "completion_tokens": 10},
             "request-2": {"prompt_tokens": None, "completion_tokens": 100},
             "stale": {"prompt_tokens": 1000, "completion_tokens": 1000}}
    summary = summarize([stale, first, duplicate, second], usage)
    assert summary["execution_count"] == 2 and summary["case_count"] == 1
    assert summary["C"] == {
        "status_agreement": 0.5, "citation_agreement": 0,
        "largest_cited_ranges": [{"case_id": first["case_id"], "range": 1}],
    }
    assert summary["D"]["mean_tokens"] == 30
    assert summary["D"]["token_sample_count"] == 1
    assert list(summary["D"]["role_time_share"].values()) == [20 / 300] * 4
