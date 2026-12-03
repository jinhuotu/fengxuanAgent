"""隔离验证工作进度平台：进度计算、复习档位、每日记录与归属校验。"""
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import URL, create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy import event

from app.core.security import create_access_token, hash_password
from app.core.config import get_settings
from app.core.plan import ARTIFACT_CONTENT_LENGTH, WORK_CONTEXT_LIMIT, PlanStatus
from app.db import session as database_session
from app.db.base import Base
from app.main import app
from app.llm.tokens import estimate_request_tokens
from app.models.chat import ChatMessage, ChatSession
from app.models.knowledge import KnowledgeBase, KnowledgeDocument
from app.models.plan import IS_DELETED, PlanArtifact, PlanArtifactChunk, PlanDailyLog, PlanProject, PlanTask
from app.models.user import User
from app.rag.context import ReferenceBundle, compose_question
from app.schemas.chat import ContextCandidates
from app.services import plan_work_context
from app.services.chat_budget import plan_context
from app.services.plan_common import plan_today
from app.services.plan_overview import build_overview

OWNER_HEADERS = {"Authorization": f"Bearer {create_access_token(1)}"}
OTHER_HEADERS = {"Authorization": f"Bearer {create_access_token(2)}"}


# 做什么：创建每个用例独享的 SQLite 文件库并种两个用户
# 入参：pytest 提供的用例临时目录
# 返回：测试会话；结束或异常时关闭连接
@pytest.fixture
def plan_session(tmp_path: Path) -> Iterator[Session]:
    database_url = URL.create("sqlite", database=str(tmp_path / "plan.sqlite3"))
    test_engine = create_engine(database_url)
    try:
        Base.metadata.create_all(test_engine)
        test_sessions = sessionmaker(bind=test_engine)
        with test_sessions.begin() as seed_session:
            seed_session.add(User(id=1, username="planner", password_hash=hash_password("isolated-test-password")))
            seed_session.add(User(id=2, username="observer", password_hash=hash_password("isolated-test-password")))
        with test_sessions() as test_session:
            yield test_session
    finally:
        test_engine.dispose()


# 做什么：让接口从同一个 SQLite 文件库取独立会话
# 入参：隔离会话和替换会话工厂的 monkeypatch
# 返回：可调用真实接口的测试客户端，请求结束后关闭
@pytest.fixture
def plan_client(plan_session: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(database_session, "SessionLocal", sessionmaker(bind=plan_session.bind))
    with TestClient(app) as client:
        yield client


# 做什么：建一个自动模式目标和一条关键结果
# 入参：测试客户端、目标标题、关键结果的目标值
# 返回：目标编号与关键结果编号
def create_goal_with_result(client: TestClient, title: str, target: float) -> tuple[int, int]:
    goal = client.post(
        "/plan/goals",
        headers=OWNER_HEADERS,
        json={"period_type": 2, "period_label": "2026 Q4", "title": title},
    )
    assert goal.status_code == 200
    goal_id = goal.json()["data"]["id"]
    key_result = client.post(
        f"/plan/goals/{goal_id}/key-results",
        headers=OWNER_HEADERS,
        json={"title": "完成初稿", "metric_unit": "篇", "target_value": target},
    )
    assert key_result.status_code == 200
    return goal_id, key_result.json()["data"]["id"]


# 做什么：建一个计划
# 入参：测试客户端、计划类型、标题、开始与截止日期（可为空）
# 返回：计划编号
def create_project(client: TestClient, kind: int, title: str, start=None, end=None) -> int:
    response = client.post(
        "/plan/projects",
        headers=OWNER_HEADERS,
        json={"kind": kind, "title": title, "start_date": start, "end_date": end},
    )
    assert response.status_code == 200
    return response.json()["data"]["id"]


# 做什么：验证关键结果按数值达成率折算，目标进度取平均
# 入参：测试客户端
# 返回：无；进度百分比不符时断言失败
def test_goal_progress_follows_key_results(plan_client: TestClient) -> None:
    goal_id, key_result_id = create_goal_with_result(plan_client, "把平台跑起来", 10)
    updated = plan_client.patch(
        f"/plan/key-results/{key_result_id}", headers=OWNER_HEADERS, json={"current_value": 3}
    )
    assert updated.json()["data"]["progress"] == 30
    goals = plan_client.get("/plan/goals", headers=OWNER_HEADERS).json()["data"]["items"]
    assert [(item["id"], item["progress"]) for item in goals] == [(goal_id, 30)]


# 做什么：验证手动模式忽略关键结果，直接用手填百分比
# 入参：测试客户端
# 返回：无；目标进度不等于手填值时报错
def test_manual_goal_progress_ignores_key_results(plan_client: TestClient) -> None:
    goal_id, _ = create_goal_with_result(plan_client, "写年度总结", 100)
    response = plan_client.patch(
        f"/plan/goals/{goal_id}", headers=OWNER_HEADERS, json={"progress_mode": 1, "manual_progress": 65}
    )
    assert response.status_code == 200
    assert response.json()["data"]["progress"] == 65


# 做什么：验证计划进度按任务完成数折算，放弃的任务不进分母
# 入参：测试客户端
# 返回：无；进度与计数不符时断言失败
def test_project_progress_counts_done_tasks(plan_client: TestClient) -> None:
    project_id = create_project(plan_client, 1, "上线工作进度平台")
    task_ids = [
        plan_client.post(
            "/plan/tasks", headers=OWNER_HEADERS, json={"project_id": project_id, "title": title}
        ).json()["data"]["id"]
        for title in ("建表", "写接口", "做页面")
    ]
    plan_client.patch(f"/plan/tasks/{task_ids[0]}", headers=OWNER_HEADERS, json={"status": 3})
    plan_client.patch(f"/plan/tasks/{task_ids[1]}", headers=OWNER_HEADERS, json={"status": 4})
    projects = plan_client.get("/plan/projects?kind=1", headers=OWNER_HEADERS).json()["data"]["items"]
    assert [(item["task_total"], item["task_done"], item["progress"]) for item in projects] == [(2, 1, 50)]


# 做什么：验证任务改成完成时补完成时间，改回待办时清空
# 入参：测试客户端
# 返回：无；完成时间为空或残留时报错
def test_task_done_time_follows_status(plan_client: TestClient) -> None:
    task_id = plan_client.post("/plan/tasks", headers=OWNER_HEADERS, json={"title": "写迁移"}).json()["data"]["id"]
    done = plan_client.patch(f"/plan/tasks/{task_id}", headers=OWNER_HEADERS, json={"status": 3})
    assert done.json()["data"]["done_at"] is not None
    reopened = plan_client.patch(f"/plan/tasks/{task_id}", headers=OWNER_HEADERS, json={"status": 1})
    assert reopened.json()["data"]["done_at"] is None


# 做什么：验证截止日期早于开始日期时拒绝写库
# 入参：测试客户端
# 返回：无；状态码或错误码不符时报错
def test_project_date_range_rejected(plan_client: TestClient) -> None:
    response = plan_client.post(
        "/plan/projects",
        headers=OWNER_HEADERS,
        json={"kind": 1, "title": "日期倒置", "start_date": "2026-12-20", "end_date": "2026-12-01"},
    )
    assert (response.status_code, response.json()["code"]) == (400, 6006)


# 做什么：验证复习答对升档、答错退档，并按档位排下次日期
# 入参：测试客户端
# 返回：无；档位或下次日期不符时报失败
def test_study_review_moves_stage(plan_client: TestClient) -> None:
    project_id = create_project(plan_client, 2, "RAG 精读")
    item_id = plan_client.post(
        "/plan/study/items", headers=OWNER_HEADERS, json={"project_id": project_id, "title": "召回与重排"}
    ).json()["data"]["id"]
    first = plan_client.post(
        f"/plan/study/items/{item_id}/review", headers=OWNER_HEADERS, json={"remembered": True}
    ).json()["data"]
    assert (first["review_stage"], first["mastery"]) == (1, 1)
    assert first["next_review_date"] == str(plan_today() + timedelta(days=3))
    wrong = plan_client.post(
        f"/plan/study/items/{item_id}/review", headers=OWNER_HEADERS, json={"remembered": False}
    ).json()["data"]
    assert (wrong["review_stage"], wrong["mastery"]) == (0, 0)


# 做什么：验证每日记录同一天覆盖而不是新增，并点亮本周打卡
# 入参：测试客户端
# 返回：无；记录内容、打卡或连续天数不符时报错
def test_daily_log_upsert_and_week_mark(plan_client: TestClient) -> None:
    project_id = create_project(plan_client, 2, "数据库专题")
    today = plan_today()
    body = {"note": "上午写了迁移", "study_minutes": 60, "study_gain": "先跑通再加功能", "study_project_ids": [project_id]}
    plan_client.put(f"/plan/daily/{today}", headers=OWNER_HEADERS, json=body)
    body["note"] = "下午补了测试"
    plan_client.put(f"/plan/daily/{today}", headers=OWNER_HEADERS, json=body)
    today_data = plan_client.get("/plan/daily/today", headers=OWNER_HEADERS).json()["data"]
    assert today_data["today"]["note"] == "下午补了测试"
    assert today_data["streak"] == 1
    assert [mark["has_log"] for mark in today_data["week"]].count(True) == 1


# 做什么：验证每日记录不接受别人的学习主题
# 入参：测试客户端
# 返回：无；错误码不符时报错
def test_daily_log_rejects_foreign_project(plan_client: TestClient) -> None:
    project_id = create_project(plan_client, 2, "只属于我")
    response = plan_client.put(
        f"/plan/daily/{plan_today()}",
        headers=OTHER_HEADERS,
        json={"note": "借用", "study_minutes": 10, "study_project_ids": [project_id]},
    )
    assert (response.status_code, response.json()["code"]) == (404, 6003)


# 做什么：验证另一个用户改不到我的计划，也看不到我的目标
# 入参：测试客户端
# 返回：无；归属校验失效时报错
def test_other_user_cannot_touch_my_project(plan_client: TestClient) -> None:
    project_id = create_project(plan_client, 1, "私有计划")
    create_goal_with_result(plan_client, "私有目标", 5)
    patch = plan_client.patch(f"/plan/projects/{project_id}", headers=OTHER_HEADERS, json={"title": "改名"})
    assert (patch.status_code, patch.json()["code"]) == (404, 6003)
    assert plan_client.get("/plan/goals", headers=OTHER_HEADERS).json()["data"]["items"] == []


# 做什么：验证关联库去重保序、替换幂等、越权和清空
# 入参：隔离客户端和种子会话
# 返回：无；任一规则失效时断言失败
def test_project_bases_full_replacement(plan_client: TestClient, plan_session: Session) -> None:
    project_id = create_project(plan_client, 1, "关联资料")
    url = f"/plan/projects/{project_id}/bases"
    plan_session.add_all(KnowledgeBase(id=number, owner_id=1, name=f"库{number}") for number in range(1, 12))
    plan_session.add(KnowledgeBase(id=12, owner_id=2, name="他人库"))
    plan_session.commit()
    assert plan_client.get(url, headers=OWNER_HEADERS).json()["data"] == {"knowledge_base_ids": []}
    for _ in range(2):
        result = plan_client.put(url, headers=OWNER_HEADERS, json={"knowledge_base_ids": [2, 1, 2]})
        assert result.json()["data"] == {"knowledge_base_ids": [2, 1]}
    oversized = plan_client.put(url, headers=OWNER_HEADERS, json={"knowledge_base_ids": list(range(1, 12))})
    assert oversized.json()["code"] == 1000
    foreign_base = plan_client.put(url, headers=OWNER_HEADERS, json={"knowledge_base_ids": [1, 12]})
    assert (foreign_base.status_code, foreign_base.json()["code"]) == (404, 4001)
    foreign_project = plan_client.put(url, headers=OTHER_HEADERS, json={"knowledge_base_ids": [12]})
    assert (foreign_project.status_code, foreign_project.json()["code"]) == (404, 6003)
    assert plan_client.get(url, headers=OWNER_HEADERS).json()["data"]["knowledge_base_ids"] == [2, 1]
    items = plan_client.get("/plan/projects", headers=OWNER_HEADERS).json()["data"]["items"]
    assert (items[0]["knowledge_base_count"], items[0]["knowledge_base_ids"]) == (2, [2, 1])
    assert plan_client.put(url, headers=OWNER_HEADERS, json={"knowledge_base_ids": []}).status_code == 200
    assert plan_client.get(url, headers=OWNER_HEADERS).json()["data"]["knowledge_base_ids"] == []


# 做什么：验证手工成果的正文、分页摘要、修改和软删除
# 入参：隔离客户端
# 返回：无；任何响应违反成果契约时失败
def test_artifact_crud(plan_client: TestClient) -> None:
    project_id = create_project(plan_client, 1, "交付计划")
    body = {"title": " 交付物 ", "project_id": project_id, "content": "第一行\n第二行" + "甲" * 200}
    created = plan_client.post("/plan/artifacts", headers=OWNER_HEADERS, json=body)
    artifact = created.json()["data"]
    url = f"/plan/artifacts/{artifact['id']}"
    assert artifact["title"] == "交付物"
    assert plan_client.get(url, headers=OWNER_HEADERS).json()["data"]["content"] == body["content"]
    listing = plan_client.get(f"/plan/artifacts?project_id={project_id}", headers=OWNER_HEADERS).json()["data"]
    summary = listing["items"][0]
    assert listing["total"] == 1
    assert summary["project_title"] == "交付计划"
    assert "content" not in summary and "\n" not in summary["summary"] and len(summary["summary"]) == 160
    foreign = plan_client.get(url, headers=OTHER_HEADERS)
    assert (foreign.status_code, foreign.json()["code"]) == (404, 6007)
    changed = plan_client.patch(url, headers=OWNER_HEADERS, json={"project_id": None, "format": 2}).json()["data"]
    assert changed["project_id"] is None and changed["format"] == 2 and changed["content"] == body["content"]
    assert plan_client.delete(url, headers=OWNER_HEADERS).status_code == 200
    assert plan_client.get("/plan/artifacts", headers=OWNER_HEADERS).json()["data"]["items"] == []
    deleted = plan_client.get(url, headers=OWNER_HEADERS)
    assert (deleted.status_code, deleted.json()["code"]) == (404, 6007)


# 做什么：验证软删计划会隐藏所属成果并退役切片，保留独立成果
# 入参：隔离客户端与查询切片的数据库会话
# 返回：无；成果可见性或切片状态不符时断言失败
def test_delete_project_removes_artifacts(plan_client: TestClient, plan_session: Session) -> None:
    project_id = create_project(plan_client, 1, "级联删除计划")
    content = "第一段内容" + "甲" * 200
    artifact_ids = []
    for title in ("计划成果一", "计划成果二"):
        created = plan_client.post(
            "/plan/artifacts", headers=OWNER_HEADERS,
            json={"title": title, "content": content, "project_id": project_id},
        )
        artifact_ids.append(created.json()["data"]["id"])
    standalone = plan_client.post(
        "/plan/artifacts", headers=OWNER_HEADERS, json={"title": "独立成果", "content": content},
    )
    standalone_id = standalone.json()["data"]["id"]
    project_listing = plan_client.get(f"/plan/artifacts?project_id={project_id}", headers=OWNER_HEADERS)
    assert project_listing.json()["data"]["total"] == 2
    assert plan_client.delete(f"/plan/projects/{project_id}", headers=OWNER_HEADERS).status_code == 200
    listing = plan_client.get("/plan/artifacts", headers=OWNER_HEADERS).json()["data"]
    assert listing["total"] == 1
    assert listing["items"][0]["id"] == standalone_id
    deleted = plan_client.get(f"/plan/artifacts/{artifact_ids[0]}", headers=OWNER_HEADERS)
    assert (deleted.status_code, deleted.json()["code"]) == (404, 6007)
    plan_session.expire_all()
    active_chunk_count = plan_session.scalar(select(func.count()).select_from(PlanArtifactChunk).where(
        PlanArtifactChunk.artifact_id.in_(artifact_ids), PlanArtifactChunk.is_deleted == 0,
    ))
    assert active_chunk_count == 0


# 做什么：验证标题正文去空白后的非空限制及正文长度上限
# 入参：隔离客户端、不合法的标题和正文
# 返回：无；未返回参数错误时断言失败
@pytest.mark.parametrize(("title", "content"), [(" ", "正文"), ("标题", " "), ("标题", "字" * (ARTIFACT_CONTENT_LENGTH + 1))])
def test_artifact_validation(plan_client: TestClient, title: str, content: str) -> None:
    response = plan_client.post("/plan/artifacts", headers=OWNER_HEADERS, json={"title": title, "content": content})
    assert (response.status_code, response.json()["code"]) == (422, 1000)


# 做什么：验证成果只接受本人会话内完成的助手回答
# 入参：隔离客户端和种子会话
# 返回：无；来源校验、正文快照或缺省标题不符时失败
def test_artifact_from_message(plan_client: TestClient, plan_session: Session) -> None:
    content = "甲" * 20 + "\n" + "乙" * 20
    plan_session.add_all([ChatSession(id=1, user_id=1), ChatSession(id=2, user_id=2)])
    plan_session.add_all([
        ChatMessage(id=number, session_id=session_id, request_id=str(uuid4()), role=role, status=status, content=content)
        for number, session_id, role, status in [(1, 1, 2, 2), (2, 1, 1, 2), (3, 1, 2, 1), (4, 2, 2, 2)]
    ])
    plan_session.commit()
    url = "/plan/artifacts/from-message"
    saved = plan_client.post(url, headers=OWNER_HEADERS, json={"session_id": 1, "message_id": 1}).json()["data"]
    assert (saved["source_kind"], saved["source_session_id"], saved["source_message_id"]) == (1, 1, 1)
    assert saved["content"] == content
    assert saved["title"] == "甲" * 20 + " " + "乙" * 9
    for session_id, message_id in [(1, 2), (1, 3), (2, 4), (1, 4)]:
        response = plan_client.post(url, headers=OWNER_HEADERS, json={"session_id": session_id, "message_id": message_id})
        assert response.json()["code"] == 1000


# 做什么：核对概览空态的全部计数和列表
# 入参：隔离客户端
# 返回：无；空态不是零值、空列表时失败
def test_overview_empty(plan_client: TestClient) -> None:
    overview = plan_client.get("/plan/overview", headers=OWNER_HEADERS).json()["data"]
    assert overview["date"] == str(plan_today())
    assert overview["today"] == {"due_open": 0, "done": 0, "log_saved": False}
    assert [overview[key] for key in ("tasks", "projects", "documents", "artifacts")] == [[], [], [], []]


# 做什么：验证概览排序、取数上限、今日真实总数和处理中资料
# 入参：隔离客户端和种子会话
# 返回：无；排序、范围、进度或查询次数不符时失败
def test_overview_populated(plan_client: TestClient, plan_session: Session) -> None:
    today = plan_today()
    plan_session.add_all(PlanProject(id=number, owner_id=1, title=f"计划{number}", status=2) for number in range(1, 7))
    plan_session.add_all(PlanTask(id=number, owner_id=1, project_id=6, title=f"待办{number}", due_date=today)
                         for number in range(1, 7))
    plan_session.add(PlanTask(owner_id=1, project_id=6, title="已做", status=3, done_at=datetime.combine(today, time.min)))
    plan_session.add(KnowledgeBase(id=1, owner_id=1, name="资料"))
    plan_session.add_all(KnowledgeDocument(id=number, owner_id=1, knowledge_base_id=1, title=f"文档{number}",
                                          status=2, raw_content="", char_count=0) for number in range(1, 7))
    plan_session.commit()
    plan_client.put(f"/plan/daily/{today}", headers=OWNER_HEADERS, json={"note": "已记"})
    with count_overview_queries(plan_session) as statements:
        overview = build_overview(plan_session, 1, today)
    assert statements == ["SELECT"] * 7
    assert overview.today.model_dump() == {"due_open": 6, "done": 1, "log_saved": True}
    assert [task.id for task in overview.tasks] == [6, 5, 4, 3, 2]
    assert overview.tasks[0].project_title == "计划6"
    assert [project.id for project in overview.projects] == [6, 5, 4, 3, 2]
    assert (overview.projects[0].task_total, overview.projects[0].task_done, overview.projects[0].progress) == (7, 1, 14)
    assert [(doc.id, doc.status, doc.knowledge_base_name) for doc in overview.documents] == [
        (number, 2, "资料") for number in (6, 5, 4, 3, 2)
    ]


# 做什么：统计概览调用发出的查询
# 入参：已绑定隔离引擎的会话
# 返回：已观察的语句类型；离开时移除监听器
@contextmanager
def count_overview_queries(plan_session: Session) -> Iterator[list[str]]:
    statements = []

    # 做什么：记录实际发出的语句类型
    # 入参：SQLAlchemy 执行事件携带的连接、游标、SQL、参数、上下文及多笔标记
    # 返回：无；将 SQL 动词追加到观测列表
    def record_statement(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.split()[0])

    event.listen(plan_session.bind, "before_cursor_execute", record_statement)
    try:
        yield statements
    finally:
        event.remove(plan_session.bind, "before_cursor_execute", record_statement)


# 做什么：验证工作背景空态、失败降级和按完整行裁剪
# 入参：隔离会话和替换工具
# 返回：无；产生半行、超限或泄漏异常时失败
def test_work_context_uses_bounded_lines(plan_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = sessionmaker(bind=plan_session.bind)
    today = plan_today()
    assert plan_work_context.load_work_context(sessions, 1, today) == ""
    plan_session.add_all(PlanTask(owner_id=1, title="字" * 120, due_date=today) for _ in range(5))
    plan_session.add_all(PlanProject(owner_id=1, title="项" * 80, status=2) for _ in range(5))
    plan_session.commit()
    monkeypatch.setattr(plan_work_context, "WORK_CONTEXT_LIMIT", 700)
    background = plan_work_context.load_work_context(sessions, 1, today)
    assert len(background) <= min(700, WORK_CONTEXT_LIMIT)
    assert background.splitlines()[-1].endswith("（今天到期）")
    assert "进行中计划" not in background
    plan_session.close()
    monkeypatch.setattr(plan_work_context, "_read_work_context", Mock(side_effect=RuntimeError("模拟失败")))
    assert plan_work_context.load_work_context(sessions, 1, today) == ""


# 做什么：准备两个计划各自的任务和成果，以及独立任务和本人今日记录
# 入参：隔离会话和东八区日期
# 返回：计划甲编号，供测试选择计划和未选计划两种口径
def seed_work_context_plans(plan_session: Session, today: date) -> int:
    plan_a = PlanProject(owner_id=1, title="计划甲", status=PlanStatus.ACTIVE)
    plan_b = PlanProject(owner_id=1, title="计划乙", status=PlanStatus.ACTIVE)
    plan_session.add_all([plan_a, plan_b])
    plan_session.flush()
    plan_a_id = plan_a.id
    plan_session.add_all([
        PlanTask(owner_id=1, project_id=plan_a.id, title="甲的今日任务", due_date=today),
        PlanTask(owner_id=1, project_id=plan_b.id, title="乙的今日任务", due_date=today),
        PlanTask(owner_id=1, title="独立待办", due_date=today),
        PlanArtifact(owner_id=1, project_id=plan_a.id, title="甲成果", content="甲"),
        PlanArtifact(owner_id=1, project_id=plan_b.id, title="乙成果", content="乙"),
        PlanDailyLog(owner_id=1, log_date=today, note="日报只显示状态"),
    ])
    plan_session.commit()
    return plan_a_id


# 做什么：确认选中计划后按该计划显示任务、进度和成果
# 入参：隔离会话和用于触发任务计数的替换工具
# 返回：无；串入其他计划、漏掉今日记录或任务总数不符时失败
def test_work_context_scopes_to_current_plan(plan_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = sessionmaker(bind=plan_session.bind)
    today = plan_today()
    plan_a_id = seed_work_context_plans(plan_session, today)
    monkeypatch.setattr(plan_work_context, "WORK_CONTEXT_TASK_LIMIT", 1)
    background = plan_work_context.load_work_context(sessions, 1, today, plan_a_id)
    assert "甲的今日任务" in background
    assert "乙的今日任务" not in background
    assert "独立待办" not in background
    assert "今日与逾期未完成任务（1）" in background
    assert "进行中计划（1）：计划甲 0%（0/1）" in background
    assert "计划乙" not in background
    assert "甲成果" in background
    assert "乙成果" not in background
    assert "今日记录：已填写" in background
    assert "日报只显示状态" not in background


# 做什么：确认未选计划时只查询本人的任务和今日记录
# 入参：含两个计划及独立待办的隔离会话
# 返回：无；出现计划或成果、缺少待办或多查表时失败
def test_work_context_without_plan_hides_plans_and_artifacts(plan_session: Session) -> None:
    sessions = sessionmaker(bind=plan_session.bind)
    today = plan_today()
    seed_work_context_plans(plan_session, today)
    with count_overview_queries(plan_session) as statements:
        background = plan_work_context.load_work_context(sessions, 1, today)
    assert "进行中计划" not in background
    assert "最近成果" not in background
    assert "甲成果" not in background
    assert "乙成果" not in background
    assert "甲的今日任务" in background
    assert "乙的今日任务" in background
    assert "独立待办" in background
    assert "今日记录：已填写" in background
    assert statements == ["SELECT", "SELECT"]


# 做什么：确认不可见计划静默返回空背景
# 入参：隔离会话和日志替换工具
# 返回：无；不存在、已删除或他人的计划有背景或产生告警时失败
def test_work_context_skips_invisible_plan(plan_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = sessionmaker(bind=plan_session.bind)
    today = plan_today()
    logger = Mock()
    monkeypatch.setattr(plan_work_context, "logger", logger)
    assert plan_work_context.load_work_context(sessions, 1, today, 999999) == ""
    deleted = PlanProject(owner_id=1, title="已删计划", status=PlanStatus.ACTIVE, is_deleted=IS_DELETED)
    foreign = PlanProject(owner_id=2, title="他人计划", status=PlanStatus.ACTIVE)
    plan_session.add_all([deleted, foreign])
    plan_session.commit()
    assert plan_work_context.load_work_context(sessions, 1, today, deleted.id) == ""
    assert plan_work_context.load_work_context(sessions, 1, today, foreign.id) == ""
    logger.warning.assert_not_called()


# 做什么：确认暂停计划仍显示该计划的任务
# 入参：用于准备暂停计划和今日任务的隔离会话
# 返回：无；任务缺失或错误显示进行中计划进度时失败
def test_work_context_lists_paused_plan_without_progress(plan_session: Session) -> None:
    sessions = sessionmaker(bind=plan_session.bind)
    today = plan_today()
    paused = PlanProject(owner_id=1, title="暂停计划", status=PlanStatus.PAUSED)
    plan_session.add(paused)
    plan_session.flush()
    plan_session.add(PlanTask(owner_id=1, project_id=paused.id, title="暂停计划的任务", due_date=today))
    plan_session.commit()
    background = plan_work_context.load_work_context(sessions, 1, today, paused.id)
    assert "暂停计划的任务" in background
    assert "进行中计划" not in background


# 做什么：验证空背景保持原文，背景超限时退回相同的引用和原问题
# 入参：pytest 的替换工具
# 返回：无；预算降级后保留背景或改变引用时失败
def test_chat_budget_discards_only_oversized_work_context(monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = ReferenceBundle(block="[1] 来源\n正文")
    system_prompt, question = "系统", "原问题"
    original_prompt = compose_question(bundle.block, question)
    assert compose_question(bundle.block, question, work_context="") == original_prompt
    base_budget = estimate_request_tokens(system_prompt, [], original_prompt)
    monkeypatch.setattr(get_settings(), "chat_input_token_budget", base_budget)
    candidates = ContextCandidates(messages=[], history_truncated=False, latest_round_omitted=False)
    plan = plan_context(candidates, system_prompt, question, bundle, work_context="背景" * WORK_CONTEXT_LIMIT)
    assert plan.work_context == ""
    assert plan.estimated_input_tokens == base_budget
