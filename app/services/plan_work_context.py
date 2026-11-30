"""以有界短查询生成对话可选的当前工作背景。"""
from datetime import date

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.core.plan import (
    WORK_CONTEXT_ARTIFACT_LIMIT, WORK_CONTEXT_LIMIT, WORK_CONTEXT_PROJECT_LIMIT, WORK_CONTEXT_TASK_LIMIT,
    PlanStatus, TaskPriority,
)
from app.models.plan import PlanDailyLog, PlanProject, PlanTask
from app.services.chat_history import SessionFactory
from app.services.plan_artifacts import single_line
from app.services.plan_common import owned_filter
from app.services.plan_overview import active_projects, open_task_query, recent_artifacts

logger = get_logger(__name__)
PRIORITY_LABELS = {TaskPriority.HIGH: "高", TaskPriority.MEDIUM: "中", TaskPriority.LOW: "低"}
DEFAULT_PRIORITY_LABEL = "中"


# 做什么：把任务转成带优先级和日期的单行条目
# 入参：未完成任务和今天
# 返回：今日到期、逾期天数或今日安排说明
def _task_text(task: PlanTask, today: date) -> str:
    timing = "今日安排"
    if task.due_date is not None and task.due_date <= today:
        days_late = (today - task.due_date).days
        timing = f"逾期 {days_late} 天" if days_late else "今天到期"
    return f"[{PRIORITY_LABELS.get(task.priority, DEFAULT_PRIORITY_LABEL)}] {single_line(task.title)}（{timing}）"


# 做什么：结果可能被上限截断时补一次总数查询
# 入参：短会话、模型类、过滤条件和已取条数、上限
# 返回：未截断时等于已取条数，截断时是真实总数
def _total_when_capped(
    db_session: Session, model: type, *conditions, fetched: int, limit: int,
) -> int:
    if fetched < limit:
        return fetched
    total = db_session.scalar(select(func.count()).select_from(model).where(*conditions))
    return total or fetched


# 做什么：加上日期并依次保留能放进上限的完整行
# 入参：按重要度排序的正文行与东八区日期
# 返回：有完整正文行时返回背景，无内容时返回空串
def _bounded_context(lines: list[str], today: date) -> str:
    # 新手注意：像按顺序把整张便签贴上墙，位置不够就停，不剪半张。
    context = f"【用户当前的工作背景】（{today}）"
    header = context
    for line in lines:
        if len(context) + len(line) + 1 > WORK_CONTEXT_LIMIT:
            break
        context = f"{context}\n{line}"
    return context if context != header else ""


# 做什么：准备背景各段，避免查询或拼接完整文档与成果正文
# 入参：短会话、用户编号、东八区日期
# 返回：有工作记录时给出完整行组成的背景
def _read_work_context(db_session: Session, owner_id: int, today: date) -> str:
    task_filter = or_(PlanTask.due_date <= today, PlanTask.planned_date == today)
    tasks = db_session.scalars(open_task_query(owner_id, WORK_CONTEXT_TASK_LIMIT).where(task_filter)).all()
    projects = active_projects(db_session, owner_id, WORK_CONTEXT_PROJECT_LIMIT)
    artifacts = recent_artifacts(db_session, owner_id, WORK_CONTEXT_ARTIFACT_LIMIT)
    log_saved = db_session.scalar(select(PlanDailyLog.id).where(
        owned_filter(PlanDailyLog, owner_id), PlanDailyLog.log_date == today,
    )) is not None
    if not (tasks or projects or artifacts or log_saved):
        return ""
    lines = []
    if tasks:
        # 条数说真实总数，避免只列 5 条时让模型以为只有 5 条。
        task_count = _total_when_capped(
            db_session, PlanTask, owned_filter(PlanTask, owner_id), task_filter,
            fetched=len(tasks), limit=WORK_CONTEXT_TASK_LIMIT,
        )
        task_items = [_task_text(task, today) for task in tasks]
        lines.append(f"- 今日与逾期未完成任务（{task_count}）：{'；'.join(task_items)}")
    if projects:
        project_count = _total_when_capped(
            db_session, PlanProject, owned_filter(PlanProject, owner_id), PlanProject.status == PlanStatus.ACTIVE,
            fetched=len(projects), limit=WORK_CONTEXT_PROJECT_LIMIT,
        )
        project_items = [
            f"{single_line(project.title)} {project.progress}%（{project.task_done}/{project.task_total}）"
            for project in projects
        ]
        lines.append(f"- 进行中计划（{project_count}）：{'；'.join(project_items)}")
    lines.append("- 今日记录：已填写" if log_saved else "- 今日记录：未填写")
    if artifacts:
        artifact_titles = [single_line(artifact.title) for artifact in artifacts]
        lines.append(f"- 最近成果（{len(artifacts)}）：{'；'.join(artifact_titles)}")
    return _bounded_context(lines, today)


# 做什么：在独立短会话内加载当前工作背景
# 入参：会话工厂、用户编号、东八区日期
# 返回：不超过字符上限的背景；无内容或查询失败时返回空串
def load_work_context(sessions: SessionFactory, owner_id: int, today: date) -> str:
    try:
        with sessions() as db_session:
            return _read_work_context(db_session, owner_id, today)
    except Exception as error:
        logger.warning("工作背景读取失败 | user_id=%s | error_type=%s", owner_id, type(error).__name__)
        return ""
