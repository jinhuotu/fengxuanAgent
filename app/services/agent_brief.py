"""读取有限的计划背景，并为取材模型准备入参。"""
from datetime import date, timedelta
from typing import TypedDict

from app.core.agent import (
    ARTIFACT_LIMIT, ARTIFACT_LOOKBACK_DAYS, ARTIFACT_TITLE_LENGTH, BRIEF_INPUT_LENGTH,
    PROJECT_DESCRIPTION_LENGTH, PROJECT_TITLE_LENGTH, TASK_LIMIT, TASK_LOOKBACK_DAYS, TASK_TITLE_LENGTH,
)
from app.llm.brief import format_brief_input
from app.schemas.plan import TaskItem
from app.services.chat_history import SessionFactory
from app.services.plan_artifacts import list_artifacts
from app.services.plan_common import owned_project, plan_today
from app.services.plan_tasks import list_tasks


class BriefInputs(TypedDict):
    plan_title: str
    plan_description: str
    tasks: list[str]
    artifacts: list[str]


# 做什么：初次读取计划标题供工单保留快照
# 入参：会话工厂、归属用户和计划编号
# 返回：限长标题；计划不存在或不可见时沿用计划异常
def load_project_title(sessions: SessionFactory, owner_id: int, project_id: int) -> str:
    with sessions() as db_session:
        return owned_project(db_session, owner_id, project_id).title[:PROJECT_TITLE_LENGTH]


# 做什么：找出任务在近七天内最近的计划日或完成日
# 入参：任务条目、窗口的第一天和最后一天
# 返回：最近相关日期；没有日期落在窗口内时返回 None
def _recent_task_date(task: TaskItem, first_day: date, today: date) -> date | None:
    completed_day = task.done_at.date() if task.done_at else None
    candidate_dates = (task.planned_date, completed_day)
    return max((day for day in candidate_dates if day is not None and first_day <= day <= today), default=None)


# 做什么：筛出近期任务并压缩成标题、状态和计划日三项
# 入参：限定到本人计划的任务列表和今天日期
# 返回：按近期活动倒序排列的限量摘要
def _recent_tasks(tasks: list[TaskItem], today: date) -> list[str]:
    first_day = today - timedelta(days=TASK_LOOKBACK_DAYS - 1)
    dated_tasks = []
    for task in tasks:
        activity_day = _recent_task_date(task, first_day, today)
        if activity_day is not None:
            dated_tasks.append((activity_day, task.id, task))
    dated_tasks.sort(reverse=True)
    return [
        f"{task.title[:TASK_TITLE_LENGTH]} | 状态 {task.status} | 计划日期 {task.planned_date or '未安排'}"
        for _activity_day, _task_id, task in dated_tasks[:TASK_LIMIT]
    ]


# 做什么：读本人计划、近七天任务和近三十天成果标题
# 入参：会话工厂、归属用户和计划编号
# 返回：模型入参中的结构化背景；计划不存在或不可见时抛计划异常
def build_brief_inputs(sessions: SessionFactory, owner_id: int, project_id: int) -> BriefInputs:
    today = plan_today()
    artifact_cutoff = today - timedelta(days=ARTIFACT_LOOKBACK_DAYS - 1)
    with sessions() as db_session:
        project = owned_project(db_session, owner_id, project_id)
        tasks = list_tasks(db_session, owner_id, project_id, None).items
        artifacts = list_artifacts(db_session, owner_id, project_id, page=1, page_size=ARTIFACT_LIMIT).items
        return BriefInputs(
            plan_title=project.title[:PROJECT_TITLE_LENGTH],
            plan_description=(project.description or "")[:PROJECT_DESCRIPTION_LENGTH],
            tasks=_recent_tasks(tasks, today),
            artifacts=[artifact.title[:ARTIFACT_TITLE_LENGTH] for artifact in artifacts
                       if artifact_cutoff <= artifact.created_at.date() <= today],
        )


# 做什么：先为计划材料留空间，再限制原问题长度
# 入参：已按字段裁剪的背景和原问题
# 返回：放入同一布局后不超过取材字符上限的问句
def bound_question(inputs: BriefInputs, question: str) -> str:
    background = format_brief_input(inputs["plan_title"], inputs["plan_description"],
                                    inputs["tasks"], inputs["artifacts"], "")
    return question[:max(0, BRIEF_INPUT_LENGTH - len(background))]


# 做什么：提供取材失败时的固定三段式
# 入参：无
# 返回：每次重新建立的三个子问题和检索词
def fallback_questions() -> list[dict[str, str]]:
    return [
        {"question": "本周完成了什么", "query": "完成 上线"},
        {"question": "当前有什么问题", "query": "问题 阻塞 延期"},
        {"question": "下一步计划是什么", "query": "计划 下周"},
    ]
