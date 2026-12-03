"""从精简明细计算报表口径，不读文件、不联网。"""
from collections import Counter, defaultdict
from fractions import Fraction
from statistics import mean

from app.core.agent import AgentRole, AgentRunStatus, AgentStepStatus

STATUS_LABELS = {
    AgentRunStatus.RUNNING: "运行中",
    AgentRunStatus.SUCCEEDED: "成功",
    AgentRunStatus.DEGRADED: "降级",
    AgentRunStatus.FAILED: "失败",
    AgentRunStatus.INTERRUPTED: "中断",
}
OUTCOME_STATUSES = {
    "success": AgentRunStatus.SUCCEEDED, "degraded": AgentRunStatus.DEGRADED,
    "failed": AgentRunStatus.FAILED, "interrupted": AgentRunStatus.INTERRUPTED,
}
TERMINAL_STEPS = {AgentStepStatus.SUCCEEDED, AgentStepStatus.FAILED, AgentStepStatus.SKIPPED}
REQUIRED_SEQUENCES = {1, 2, 3, 4}
ROLE_LABELS = {AgentRole.BRIEF: "取材", AgentRole.RETRIEVE: "查资料", AgentRole.DRAFT: "起草", AgentRole.VERIFY: "核对"}
PERCENTILES = {"p50_ms": 0.50, "p90_ms": 0.90}
CITED_RANGE_LIMIT = 3


# 做什么：计算允许无样本的比例
# 入参：分子和分母
# 返回：比例；分母为零时为空
def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


# 做什么：按口径去掉重复题次和工单
# 入参：按落盘顺序排列的行
# 返回：只保留各题次最后一行且工单编号唯一的明细，维持落盘顺序
def deduplicate(rows):
    seen_attempts = set()
    latest_attempts = []
    for row in reversed(rows):
        attempt = (row["case_id"], row["repeat"])
        if attempt not in seen_attempts:
            latest_attempts.append(row)
            seen_attempts.add(attempt)
    seen_runs = set()
    unique = []
    for row in latest_attempts:
        run_id = row["run_id"]
        if run_id is None or run_id not in seen_runs:
            unique.append(row)
            seen_runs.add(run_id)
    return list(reversed(unique))


# 做什么：以内插法计算耗时分位点
# 入参：升序耗时列表、0 到 1 的分位
# 返回：毫秒值；无耗时样本时为空
def percentile(sorted_values, fraction):
    if not sorted_values:
        return None
    index = (len(sorted_values) - 1) * fraction
    lower = int(index)
    upper = min(lower + 1, len(sorted_values) - 1)
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * (index - lower)


# 做什么：检查四个工序是否全部达到终态
# 入参：一次执行的精简明细
# 返回：齐全为真，含运行中或缺漏时为假
def four_terminal_steps(row):
    terminal = {step["seq"] for step in row["steps"] if step["status"] in TERMINAL_STEPS}
    return row["step_count"] == len(REQUIRED_SEQUENCES) and terminal == REQUIRED_SEQUENCES


# 做什么：计算 A 组可靠性
# 入参：去重明细
# 返回：终态计数、比例、四步齐全率、核对执行率和耗时分位
def reliability(rows):
    total = len(rows)
    counts = Counter(row["status"] for row in rows)
    elapsed = sorted(row["elapsed_ms"] for row in rows if row["status"] in (
        AgentRunStatus.SUCCEEDED, AgentRunStatus.DEGRADED,
    ) and row["elapsed_ms"] is not None)
    metrics = {f"{name}_count": counts[status] for name, status in OUTCOME_STATUSES.items()}
    metrics.update({f"{name}_rate": ratio(counts[status], total) for name, status in OUTCOME_STATUSES.items()})
    metrics["four_step_rate"] = ratio(sum(four_terminal_steps(row) for row in rows), total)
    metrics["verify_execution_rate"] = ratio(sum(row["verify"] is not None for row in rows), total)
    metrics.update({label: percentile(elapsed, point) for label, point in PERCENTILES.items()})
    return metrics


# 做什么：分母 M 纳入所有核对有资料的执行，期望只用于异常分类和分组展示
# 入参：一次评测明细
# 返回：有资料的核对结果，否则为空
def eligible_verify(row):
    verify = row["verify"]
    if verify and (verify["total"] or 0) > 0:
        return verify
    return None


# 做什么：用同一口径汇总全部执行或单个期望分组
# 入参：已计入引用分母的核对结果
# 返回：执行数、标注与资料计数、越界执行数和两项比例
def citation_totals(verifies):
    cited = sum(verify["cited"] for verify in verifies)
    supported = sum(verify["supported"] for verify in verifies)
    total = sum(verify["total"] for verify in verifies)
    return {
        "eligible_count": len(verifies), "cited": cited, "supported": supported, "total": total,
        "out_of_range_runs": sum(bool(verify["missing"]) for verify in verifies),
        "precision": ratio(supported, cited), "utilization": ratio(supported, total),
    }


# 做什么：计算 B 组引用质量和无证据跳过率
# 入参：去重明细
# 返回：引用指标与期望分解，分母为零时相应比例为空
def citation_quality(rows):
    eligible = []
    grouped = defaultdict(list)
    for row in rows:
        verify = eligible_verify(row)
        if verify is not None:
            eligible.append(verify)
            grouped[row["expect"]].append(verify)
    totals = citation_totals(eligible)
    missing = sum(len(verify["missing"]) for verify in eligible)
    passes = sum(not verify["missing"] and not verify["uncited"] for verify in eligible)
    skips = sum(row["verify"] is not None and row["verify"]["total"] == 0 for row in rows)
    return {
        "eligible_count": totals["eligible_count"],
        "annotation_rate": ratio(sum(verify["cited"] > 0 for verify in eligible), len(eligible)),
        "precision": totals["precision"], "out_of_range_rate": ratio(missing, totals["cited"]),
        "utilization": totals["utilization"],
        # 无越界：只看有没有编造编号，这是引用可信度的底线指标。
        "no_violation_rate": ratio(len(eligible) - totals["out_of_range_runs"], len(eligible)),
        # 资料全用上：只有把每条证据都引用才会记通过，多资料场景几乎不可达，仅作参考。
        "full_pass_rate": ratio(passes, len(eligible)),
        "zero_annotation_rate": ratio(sum(verify["cited"] == 0 for verify in eligible), len(eligible)),
        "skip_rate": ratio(skips, len(rows)),
        "out_of_range_runs": totals["out_of_range_runs"],
        "by_expect": {expect: citation_totals(verifies) for expect, verifies in grouped.items()},
    }


# 做什么：对同题多次执行计算引用结论
# 入参：扁平核对结果
# 返回：用于精确比较的分数；没有标注时为空
def citation_conclusion(verify):
    if verify is None or not verify["cited"]:
        return None
    return Fraction(verify["supported"], verify["cited"])


# 做什么：计算 C 组终态和引用结论一致性
# 入参：题号到该题所有评测行的映射
# 返回：两项一致率及已观测标注数极差最大的三题
def consistency(grouped):
    status_agreement = []
    conclusion_agreement = []
    ranges = []
    for case_id, attempts in grouped.items():
        modes = Counter(row["status"] for row in attempts)
        status_agreement.append(max(modes.values()) / len(attempts))
        verifies = [row["verify"] for row in attempts]
        conclusions = {citation_conclusion(verify) for verify in verifies}
        conclusion_agreement.append(len(conclusions) == 1)
        cited = [verify["cited"] for verify in verifies if verify is not None and verify["cited"] is not None]
        if cited:
            ranges.append({"case_id": case_id, "range": max(cited) - min(cited)})
    ranges.sort(key=lambda entry: (-entry["range"], entry["case_id"]))
    return {"status_agreement": mean(status_agreement) if grouped else None,
            "citation_agreement": mean(conclusion_agreement) if grouped else None,
            "largest_cited_ranges": ranges[:CITED_RANGE_LIMIT]}


# 做什么：计算 D 组工单令牌均值和角色耗时比例
# 入参：去重行，按请求编号索引的令牌计数
# 返回：可观测令牌均值、样本数和每个角色的耗时比例
def efficiency(rows, usage_by_request):
    totals = []
    role_elapsed = Counter()
    elapsed = 0
    for row in rows:
        usage = usage_by_request.get(row.get("request_id"), {})
        prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if prompt is not None and completion is not None:
            totals.append(prompt + completion)
        if row["elapsed_ms"] is None:
            continue
        elapsed += row["elapsed_ms"]
        for step in row["steps"]:
            role_elapsed[step["role"]] += step["elapsed_ms"] or 0
    return {"mean_tokens": mean(totals) if totals else None, "token_sample_count": len(totals),
            "role_time_share": {label: ratio(role_elapsed[role], elapsed) for role, label in ROLE_LABELS.items()}}


# 做什么：按三类异常记录可以定位回放的编号
# 入参：去重的明细
# 返回：误召回、漏标和失败或中断清单
def anomalies(rows):
    result = {"unexpected_recall": [], "missing_annotation": [], "failed_or_interrupted": []}
    for row in rows:
        entry = {key: row[key] for key in ("case_id", "repeat", "run_id", "status")}
        verify = eligible_verify(row)
        # 证据数与实际送模的编号资料可能不一致，任一非空都算召回。
        recalled = (row["evidence_count"] or 0) > 0 or (row["verify"] or {}).get("total", 0) or 0
        if row["expect"] == "empty_evidence" and recalled > 0:
            result["unexpected_recall"].append(entry)
        if verify is not None and verify["cited"] == 0:
            result["missing_annotation"].append(entry)
        if row["status"] in (AgentRunStatus.FAILED, AgentRunStatus.INTERRUPTED):
            result["failed_or_interrupted"].append(entry)
    return result


# 做什么：汇总一批评测的数量、A/B/C/D 指标和异常
# 入参：按顺序读取的明细和可选的真实令牌计数
# 返回：无需外部依赖的可序列化汇总对象
def summarize(rows, usage_by_request=None):
    rows = deduplicate(rows)
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["case_id"]].append(row)
    return {
        "execution_count": len(rows), "case_count": len(grouped),
        "attempt_counts": {case_id: len(attempts) for case_id, attempts in grouped.items()},
        "models": sorted({row["model"] for row in rows if row.get("model")}),
        "A": reliability(rows), "B": citation_quality(rows), "C": consistency(grouped),
        "D": efficiency(rows, usage_by_request or {}), "anomalies": anomalies(rows),
    }
