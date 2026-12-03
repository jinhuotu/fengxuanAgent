"""按东八区日期聚合工作台，复用计划进度与个人归属规则。"""
from datetime import date, timedelta

from sqlalchemy import and_, case, func, select
from sqlalchemy.orm import Session

from app.core.plan import (
    OPEN_TASK_STATUSES, OVERVIEW_ARTIFACT_LIMIT, OVERVIEW_DOCUMENT_LIMIT, OVERVIEW_PROJECT_LIMIT,
    OVERVIEW_TASK_LIMIT, PlanKind, PlanStatus, TaskStatus,
)
from app.models.knowledge import KnowledgeBase, KnowledgeDocument
from app.models.plan import PlanArtifact, PlanDailyLog, PlanProject, PlanTask
from app.schemas.plan import OverviewArtifact, OverviewDocument, OverviewProject, OverviewTask, OverviewToday, PlanOverview
from app.services.plan_artifacts import artifact_list_query
from app.services.plan_common import owned_filter
from app.services.plan_progress import project_percent
from app.services.plan_projects import load_project_titles, load_task_counts


# 做什么：统计今日待办、完成总数和日报状态
# 入参：数据库会话、用户编号与东八区日期
# 返回：不限于前几条的三个计数或状态
def _overview_today(db_session: Session, owner_id: int, today: date) -> OverviewToday:
    due = and_(PlanTask.status.in_(OPEN_TASK_STATUSES), PlanTask.due_date <= today)
    done = and_(
        PlanTask.status == TaskStatus.DONE, PlanTask.done_at >= today, PlanTask.done_at < today + timedelta(days=1),
    )
    daily_saved = select(PlanDailyLog.id).where(
        owned_filter(PlanDailyLog, owner_id), PlanDailyLog.log_date == today,
    ).exists()
    due_open, done_today, log_saved = db_session.execute(select(
        func.count(case((due, 1))), func.count(case((done, 1))), daily_saved,
    ).where(owned_filter(PlanTask, owner_id))).one()
    return OverviewToday(due_open=due_open, done=done_today, log_saved=log_saved)


# 做什么：构建本人未完成任务查询，统一优先级和截止日期排序
# 入参：用户编号与返回条数
# 返回：尚未指定日期条件的查询表达式
def open_task_query(owner_id: int, limit: int):
    return (
        select(PlanTask)
        .where(owned_filter(PlanTask, owner_id), PlanTask.status.in_(OPEN_TASK_STATUSES))
        .order_by(PlanTask.priority.desc(), PlanTask.due_date, PlanTask.id.desc())
        .limit(limit)
    )


# 做什么：按到期总数选择截止日或计划日，并为任务补上工作计划标题
# 入参：数据库会话、用户编号、今天与到期未完成总数
# 返回：有限条任务；有到期任务时仅显示到期任务
def _overview_tasks(db_session: Session, owner_id: int, today: date, due_open: int) -> list[OverviewTask]:
    date_filter = PlanTask.due_date <= today if due_open else PlanTask.planned_date == today
    statement = open_task_query(owner_id, OVERVIEW_TASK_LIMIT).where(date_filter)
    tasks = db_session.scalars(statement).all()
    if not tasks:
        return []
    titles = load_project_titles(db_session, owner_id, PlanKind.WORK)
    return [
        OverviewTask(id=task.id, title=task.title, priority=task.priority, status=task.status,
                     due_date=task.due_date, project_title=titles.get(task.project_id))
        for task in tasks
    ]


# 做什么：读取近期进行中的计划，并批量计算任务进度
# 入参：数据库会话、用户编号和上限
# 返回：按更新时间倒序的公开计划条目
def active_projects(db_session: Session, owner_id: int, limit: int) -> list[OverviewProject]:
    projects = db_session.scalars(
        select(PlanProject)
        .where(owned_filter(PlanProject, owner_id), PlanProject.status == PlanStatus.ACTIVE)
        .order_by(PlanProject.updated_at.desc(), PlanProject.id.desc()).limit(limit)
    ).all()
    if not projects:
        return []
    counts = load_task_counts(db_session, owner_id)
    items = []
    for project in projects:
        total, done = counts.get(project.id, (0, 0))
        items.append(OverviewProject(
            id=project.id, title=project.title, end_date=project.end_date,
            progress=project_percent(total, done), task_total=total, task_done=done,
        ))
    return items


# 做什么：读取最近更新的本人文档及库名
# 入参：数据库会话和用户编号
# 返回：含处理中状态的文档列表
def _recent_documents(db_session: Session, owner_id: int) -> list[OverviewDocument]:
    statement = (
        select(KnowledgeDocument.id, KnowledgeDocument.title, KnowledgeBase.name.label("knowledge_base_name"),
               KnowledgeDocument.status, KnowledgeDocument.updated_at)
        .join(KnowledgeBase, KnowledgeBase.id == KnowledgeDocument.knowledge_base_id)
        .where(owned_filter(KnowledgeDocument, owner_id), owned_filter(KnowledgeBase, owner_id))
        .order_by(KnowledgeDocument.updated_at.desc(), KnowledgeDocument.id.desc())
        .limit(OVERVIEW_DOCUMENT_LIMIT)
    )
    return [OverviewDocument.model_validate(row) for row in db_session.execute(statement).mappings()]


# 做什么：读取本人最近成果的标题和时间，可以按计划收窄
# 入参：数据库会话、用户编号、上限和可选计划编号
# 返回：不读取正文的简要成果列表，空计划编号时保持本人范围
def recent_artifacts(
    db_session: Session, owner_id: int, limit: int, project_id: int | None = None,
) -> list[OverviewArtifact]:
    statement = artifact_list_query(owner_id)
    if project_id is not None:
        statement = statement.where(PlanArtifact.project_id == project_id)
    statement = statement.add_columns(
        PlanArtifact.id, PlanArtifact.title, PlanProject.title.label("project_title"), PlanArtifact.created_at,
    ).limit(limit)
    return [OverviewArtifact.model_validate(row) for row in db_session.execute(statement).mappings()]


# 做什么：用最多七条查询构建首页概览
# 入参：数据库会话、用户编号、东八区日期
# 返回：今日计数及四组有限列表，空组返回空列表
def build_overview(db_session: Session, owner_id: int, today: date) -> PlanOverview:
    today_summary = _overview_today(db_session, owner_id, today)
    return PlanOverview(
        date=today, today=today_summary,
        tasks=_overview_tasks(db_session, owner_id, today, today_summary.due_open),
        projects=active_projects(db_session, owner_id, OVERVIEW_PROJECT_LIMIT),
        documents=_recent_documents(db_session, owner_id),
        artifacts=recent_artifacts(db_session, owner_id, OVERVIEW_ARTIFACT_LIMIT),
    )
