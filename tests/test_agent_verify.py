"""验证引用完整性报告、摘要文案和明细长度。"""
import json

from app.core.agent import BRIEF_DETAIL_LENGTH, AgentStepStatus
from app.services.agent_verify import collect_verdicts, serialize_verdicts, summarize_verdicts


# 做什么：核对全部资料均被有效引用的报告
# 入参：两处有对应编号的引用
# 返回：无；引用统计、判定或文案不符时失败
def test_all_citations_have_numbered_references():
    report = collect_verdicts("结论甲[1]，结论乙[2]。", [{"index": 1}, {"index": 2}])
    assert report["supported"] == 2
    assert report["missing"] == report["uncited"] == []
    assert summarize_verdicts(report) == (AgentStepStatus.SUCCEEDED, "核对完成：2 条引用均有据")


# 做什么：核对多出的引用编号和零号都没有对应资料
# 入参：已使用全部真实资料、额外引用了越界或零号的回答
# 返回：无；无对应资料的编号或单独越界摘要不符时失败
def test_citations_without_matching_reference():
    report = collect_verdicts("甲[1]，乙[3]。", [{"index": 1}])
    assert report["missing"] == [3]
    assert summarize_verdicts(report) == (AgentStepStatus.SUCCEEDED, "核对完成：1 处引用无对应资料")
    zero = collect_verdicts("不存在[0]。", [{"index": 1}])
    assert zero["missing"] == [0]


# 做什么：核对同一回答可同时存在越界引用和未使用资料
# 入参：引用了 1 和 3，但实际资料编号是 1 和 2
# 返回：无；漏报任一类情况时失败
def test_missing_and_uncited_references_are_summarized_together():
    report = collect_verdicts("甲[1]，乙[3]。", [{"index": 1}, {"index": 2}])
    assert report["missing"] == [3] and report["uncited"] == [2]
    assert summarize_verdicts(report) == (AgentStepStatus.SUCCEEDED, "核对完成：1 处引用无对应资料，1 条资料未引用")


# 做什么：核对有效但未被引用的资料按编号升序列出
# 入参：三条编号乱序的资料和只有一处引用的回答
# 返回：无；遗漏未引用资料、排序或文案不符时失败
def test_uncited_references_use_number_order():
    report = collect_verdicts("甲[1]。", [{"index": 3}, {"index": 1}, {"index": 2}])
    assert report["uncited"] == [2, 3]
    assert summarize_verdicts(report) == (AgentStepStatus.SUCCEEDED, "核对完成：1 条引用有据，2 条资料未引用")


# 做什么：核对有资料但回答没有标注引用的状态和文案
# 入参：无标注正文和两条资料
# 返回：无；缺少无标注文案或判断为跳过时失败
def test_answer_without_marks_when_references_exist():
    report = collect_verdicts("没有任何标注的正文。", [{"index": 1}, {"index": 2}])
    assert report["cited"] == 0
    assert summarize_verdicts(report) == (AgentStepStatus.SUCCEEDED, "核对完成：回答未标注引用，2 条资料未引用")


# 做什么：核对重复编号只记录一次，并保留第一次出现位置的上下文
# 入参：含重复引用和换行的回答
# 返回：无；编号重复、顺序或上下文与初次位置不同则失败
def test_repeated_marks_keep_the_first_context():
    report = collect_verdicts("[1][1][2]", [{"index": 1}, {"index": 2}])
    assert report["cited"] == len(report["verdicts"]) == 2
    assert [verdict["index"] for verdict in report["verdicts"]] == [1, 2]
    first = collect_verdicts("甲\n结论[2]。后来再说[2]。", [{"index": 2}])
    assert first["verdicts"] == [{"index": 2, "verdict": "supported", "at": "甲 结论"}]


# 做什么：核对无资料时仍记录正文中的编号，但工序标为跳过
# 入参：含标注的正文和空资料列表
# 返回：无；跳过状态、文案或报告内容有误时失败
def test_verification_skips_when_no_references_exist():
    report = collect_verdicts("正文[1]", [])
    assert report["total"] == 0 and report["missing"] == [1]
    assert summarize_verdicts(report) == (AgentStepStatus.SKIPPED, "核对跳过：本轮没有可核对资料")


# 做什么：核对回放明细只保存短上下文，且长报告仍能合法落库
# 入参：含多处引用的大段正文
# 返回：无；全文泄露、超出长度限制、截断破坏 JSON 或总数丢失时失败
def test_replay_detail_is_bounded_without_storing_the_answer():
    content = "".join(f"内部段落完整正文用于检查[{index}]\n" for index in range(1, 301))
    report = collect_verdicts(content, [{"index": 1}, {"index": 2}])
    detail = serialize_verdicts(report)
    assert len(detail) < BRIEF_DETAIL_LENGTH and content not in detail
    saved = json.loads(detail)
    assert saved["truncated"] and len(saved["verdicts"]) < report["cited"]
    assert (saved["total"], saved["cited"], saved["supported"]) == (2, 300, 2)
    assert saved["missing"] == report["missing"] == list(range(3, 301))
    assert all(len(verdict["at"]) <= 12 and "\n" not in verdict["at"] for verdict in saved["verdicts"])
