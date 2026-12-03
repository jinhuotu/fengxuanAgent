"""生成多智能体引用核对批次的 Markdown、JSON 与对比图。"""
import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from evals.common import REPORT_DIR, RUN_DIR, USAGE_DIR, EvalError, batch_id, read_rows, timestamp
from evals.eval_chart import format_percent, render_svg
from evals.eval_metrics import STATUS_LABELS, deduplicate, summarize

FOOTNOTE = (
    "M 为所有核对有资料（total>0）的执行，不限期望类型；核对只回答编号是否指向本轮资料，"
    "不判断资料是否支持该句；语义正确性另由 10 条人工抽检校验。"
)
CITATION_EXPECT_ORDER = ("citations", "empty_evidence", "open")
RATE_LABELS = {
    "A": {"success_rate": "成功率", "degraded_rate": "降级率", "failed_rate": "失败率", "interrupted_rate": "中断率",
          "four_step_rate": "四步齐全率", "verify_execution_rate": "核对执行率"},
    "B": {"annotation_rate": "标注率", "precision": "精确率", "out_of_range_rate": "越界率", "utilization": "资料利用率",
          "no_violation_rate": "无越界率", "full_pass_rate": "资料全用上率",
          "zero_annotation_rate": "零标注率", "skip_rate": "跳过率"},
}
ANOMALY_LABELS = {"unexpected_recall": "误召回", "missing_annotation": "漏标", "failed_or_interrupted": "失败/中断"}


# 做什么：格式化可为空的数量或时长
# 入参：可为空的数值及可选单位
# 返回：紧凑数值文字，缺失显示破折号
def format_number(value, unit=""):
    return "—" if value is None else f"{value:.2f}".rstrip("0").rstrip(".") + unit


# 做什么：转义 Markdown 表格单元格
# 入参：单元格值
# 返回：单行文字，保护管道符和反斜杠
def markdown_cell(value):
    if value is None:
        return "—"
    return " ".join(str(value).splitlines()).replace("\\", "\\\\").replace("|", "\\|")


# 做什么：将核对快照转为逐题判定
# 入参：第 4 步快照，可为空
# 返回：未执行、跳过、通过或部分通过标签
def verdict_label(verify):
    if verify is None or verify["total"] is None:
        return "未执行"
    if verify["total"] == 0:
        return "跳过"
    return "部分通过" if verify["missing"] or verify["uncited"] else "通过"


# 做什么：生成一行逐题结果
# 入参：本批次的一次去重执行
# 返回：Markdown 表格行
def detail_line(row):
    verify = row["verify"]
    marks, uncited = "—", "—"
    if verify is not None and verify["total"] is not None:
        marks = f"{verify['cited']}/{verify['supported']}/{len(verify['missing'])}"
        uncited = len(verify["uncited"])
    fields = (f"{row['case_id']}（第 {row['repeat']} 次）", row["expect"], STATUS_LABELS.get(row["status"], "未知"),
              row["step_count"], row["evidence_count"], marks, uncited, verdict_label(verify), row["run_id"])
    return "| " + " | ".join(markdown_cell(value) for value in fields) + " |"


# 做什么：在均匀执行次数时显示乘法，否则显示实际总数
# 入参：汇总里的题数、题次统计和执行条数
# 返回：批次题量描述
def execution_label(summary):
    case_count, total = summary["case_count"], summary["execution_count"]
    frequencies = set(summary["attempt_counts"].values())
    if len(frequencies) == 1:
        return f"{case_count} 题 × {next(iter(frequencies))} 次 = {total} 次执行"
    return f"{case_count} 题 · {total} 次执行"


# 做什么：将 A/B/C/D 分别渲染成一行总览
# 入参：报表汇总
# 返回：四行 Markdown 列表
def overview_lines(summary):
    reliability, citation = summary["A"], summary["B"]
    consistency, efficiency = summary["C"], summary["D"]
    rates = {}
    for section, labels in RATE_LABELS.items():
        rates[section] = " · ".join(f"{label} {format_percent(summary[section][key])}" for key, label in labels.items())
    ranges = "、".join(f"{markdown_cell(item['case_id'])}（{item['range']}）"
                      for item in consistency["largest_cited_ranges"]) or "—"
    shares = "、".join(f"{label} {format_percent(value)}" for label, value in efficiency["role_time_share"].items())
    return [
        f"- **A 可靠性** · {rates['A']} · P50 {format_number(reliability['p50_ms'], ' ms')} · "
        f"P90 {format_number(reliability['p90_ms'], ' ms')}",
        f"- **B 引用质量** · M={citation['eligible_count']} · "
        f"越界执行 {citation['out_of_range_runs']}/{citation['eligible_count']} · {rates['B']}",
        f"- **C 一致性** · 终态一致率 {format_percent(consistency['status_agreement'])} · "
        f"引用结论一致率 {format_percent(consistency['citation_agreement'])} · 标注数极差前三 {ranges}",
        f"- **D 效率** · 工单取材平均令牌数 {format_number(efficiency['mean_tokens'])}"
        f"（{efficiency['token_sample_count']} 次有用量） · {shares}",
    ]


# 做什么：按约定顺序展示各期望类型在引用分母中的贡献
# 入参：按期望类型汇总的引用计数和比例
# 返回：引用分母分解小节，缺少的期望类型跳过
def citation_breakdown_lines(grouped):
    lines = [
        "", "## 引用分母分解", "",
        "| 期望 | 执行数 | 标注/有据 | 资料 | 越界执行 | 精确率 | 利用率 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for expect in CITATION_EXPECT_ORDER:
        if expect not in grouped:
            continue
        metrics = grouped[expect]
        marks = f"{format_number(metrics['cited'])}/{format_number(metrics['supported'])}"
        fields = (expect, format_number(metrics["eligible_count"]), marks, format_number(metrics["total"]),
                  format_number(metrics["out_of_range_runs"]), format_percent(metrics["precision"]),
                  format_percent(metrics["utilization"]))
        lines.append("| " + " | ".join(fields) + " |")
    return lines


# 做什么：列出异常种类和每条异常的回放工单
# 入参：按异常种类分组的记录
# 返回：Markdown 小节和明细
def anomaly_lines(grouped):
    lines = []
    for key, label in ANOMALY_LABELS.items():
        lines.extend((f"### {label}（{len(grouped[key])}）", ""))
        for entry in grouped[key]:
            status = STATUS_LABELS.get(entry["status"], "未知")
            lines.append(f"- {markdown_cell(entry['case_id'])} 第 {entry['repeat']} 次 · "
                         f"{status} · run_id {markdown_cell(entry['run_id'])}")
        lines.append("")
    return lines


# 做什么：生成完整批次 Markdown 报告
# 入参：批次编号、生成时间、明细、汇总
# 返回：可直接写入文件的 Markdown
def render_markdown(batch, generated_at, rows, summary):
    models = "、".join(markdown_cell(model) for model in summary["models"]) or "—"
    lines = [f"# 批次 {batch}", "", f"- {execution_label(summary)} · {generated_at} · 模型 {models}", "", "## 总览", ""]
    lines.extend(overview_lines(summary))
    lines.extend(citation_breakdown_lines(summary["B"]["by_expect"]))
    lines.extend(("", "## 逐题", "",
                  "| 题号 | 期望 | 终态 | 步数 | 证据 | 标注/有据/越界 | 未引用 | 判定 | run_id |",
                  "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"))
    lines.extend(detail_line(row) for row in sorted(deduplicate(rows), key=lambda row: (row["case_id"], row["repeat"])))
    lines.extend(("", "## 异常", ""))
    lines.extend(anomaly_lines(summary["anomalies"]))
    lines.extend(("## 脚注", "", FOOTNOTE, ""))
    return "\n".join(lines)


# 做什么：加载指定批次明细与可选的令牌用量
# 入参：安全的批次编号
# 返回：明细和汇总；文件不存在或不合法时由调用方报错
def load_batch(batch):
    path = RUN_DIR / f"{batch}.jsonl"
    rows = read_rows(path)
    usage_path = USAGE_DIR / path.name
    usage_rows = read_rows(usage_path) if usage_path.exists() else []
    usage_by_request = {usage["request_id"]: usage for usage in usage_rows}
    return rows, summarize(rows, usage_by_request)


# 做什么：写出本批次报表和可选的对比图
# 入参：主批次编号及对比批次编号，可为空
# 返回：生成的文件路径
def write_reports(batch, compare):
    rows, summary = load_batch(batch)
    previous = load_batch(compare)[1] if compare else None
    generated_at = timestamp()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    markdown = REPORT_DIR / f"{batch}.md"
    metrics = REPORT_DIR / f"{batch}.json"
    markdown.write_text(render_markdown(batch, generated_at, rows, summary), encoding="utf-8")
    payload = {"batch_id": batch, "generated_at": generated_at, **summary}
    metrics.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    written = [markdown, metrics]
    if previous is not None:
        chart = REPORT_DIR / f"compare-{batch}-{compare}.svg"
        chart.write_text(render_svg(batch, summary, compare, previous), encoding="utf-8")
        written.append(chart)
    return written


# 做什么：解析参数并运行报告命令
# 入参：本进程命令行参数
# 返回：成功为 0，找不到批次或明细无效时退出并报错
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", required=True, type=batch_id)
    parser.add_argument("--compare", type=batch_id)
    options = parser.parse_args()
    try:
        for path in write_reports(options.batch, options.compare):
            print(path)
    except (EvalError, OSError) as error:
        parser.exit(1, f"{error}\n")
    except (ValueError, TypeError, KeyError) as error:
        parser.exit(1, f"明细格式无效（{type(error).__name__}）\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
