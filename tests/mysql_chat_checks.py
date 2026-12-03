"""显式运行的 MySQL 实测：在 chat_verify 隔离库核对迁移和并发占用。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text, func, select
from sqlalchemy.orm import sessionmaker

from app.core.chat_errors import ChatBusyError, ChatCapacityError
from app.core.config import get_settings
from app.models.chat import ChatSession
from app.services.chat_history import create_session, current_chat_time
from app.services.chat_turns import prepare_turn
from tests.smoke_support import PROJECT_ROOT, SMOKE_USER_ID, mysql_sessions  # noqa: F401


# 做什么：核对数据库已到迁移 head，逐列验证中文注释已经进入 MySQL
# 入参：独立 MySQL 会话工厂
# 返回：无；版本落后、缺少注释或存在物理外键时失败
def test_mysql_migration_matches_models_and_comments(mysql_sessions):
    with mysql_sessions() as db_session:
        connection = db_session.connection()
        # 新手注意：alembic_version 像安装记录，能区分完整迁移和手工拼出的库结构。
        migration_head = ScriptDirectory(str(PROJECT_ROOT / "alembic")).get_current_head()
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == migration_head
        statements = [
            ("SHOW FULL COLUMNS FROM chat_sessions", "SHOW CREATE TABLE chat_sessions"),
            ("SHOW FULL COLUMNS FROM chat_messages", "SHOW CREATE TABLE chat_messages"),
            ("SHOW FULL COLUMNS FROM chat_generation_gates", "SHOW CREATE TABLE chat_generation_gates"),
        ]
        for column_statement, definition_statement in statements:
            columns = connection.execute(text(column_statement))
            assert all(column["Comment"] for column in columns.mappings())
            definition = connection.execute(text(definition_statement)).one()[1]
            assert "COMMENT=" in definition
            assert "FOREIGN KEY" not in definition


# 做什么：让两个真实数据库连接同时竞争同一会话
# 入参：会话工厂、会话编号和同步屏障
# 返回：获得占用返回 accepted，另一个必须返回 busy
def competing_request(sessions, session_id, barrier):
    barrier.wait()
    try:
        prepare_turn(sessions, SMOKE_USER_ID, session_id, str(uuid4()), "并发问题")
        return "accepted"
    except ChatBusyError:
        return "busy"


# 做什么：证明 MySQL 行锁能跨连接防止同一会话重复生成
# 入参：独立 MySQL 会话工厂
# 返回：无；两边同时成功或死锁均失败
def test_mysql_serializes_concurrent_generation(mysql_sessions):
    chat_session = create_session(mysql_sessions, SMOKE_USER_ID)
    barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(competing_request, mysql_sessions, chat_session.id, barrier)
        second = executor.submit(competing_request, mysql_sessions, chat_session.id, barrier)
        outcomes = [first.result(timeout=10), second.result(timeout=10)]
    assert sorted(outcomes) == ["accepted", "busy"]


# 做什么：让不同连接同时申请不同会话的全站额度
# 入参：会话工厂、会话编号和同步屏障
# 返回：获得占用返回 accepted，满额返回 full
def competing_capacity_request(sessions, session_id, barrier):
    barrier.wait()
    try:
        prepare_turn(sessions, SMOKE_USER_ID, session_id, str(uuid4()), "不同会话并行")
        return "accepted"
    except ChatCapacityError:
        return "full"


# 做什么：证明不同连接池同时申请也只能放行剩余名额
# 入参：隔离 MySQL 工厂和配置替换工具
# 返回：无；超过全站上限或死锁时失败
def test_mysql_capacity_is_atomic_across_pools(mysql_sessions, monkeypatch):
    with mysql_sessions() as db_session:
        # 复用隔离库时，上一轮已到期的占用不会扣减当前可用名额。
        active_query = select(func.count()).select_from(ChatSession).where(
            ChatSession.is_deleted == 0,
            ChatSession.active_request_id.is_not(None),
            ChatSession.generation_expires_at > current_chat_time(),
        )
        occupied = db_session.scalar(active_query)
    monkeypatch.setattr(get_settings(), "chat_global_concurrency_limit", occupied + 3)
    other_engine = create_engine(get_settings().database_url, pool_pre_ping=True)
    other_sessions = sessionmaker(bind=other_engine, expire_on_commit=False)
    try:
        outcomes = run_capacity_race(mysql_sessions, other_sessions)
        assert outcomes.count("accepted") == 3
        assert outcomes.count("full") == 5
    finally:
        other_engine.dispose()


# 做什么：通过两个独立连接池发起八个同时竞争的请求
# 入参：两套指向同一隔离 MySQL 的工厂
# 返回：各请求结果；超时或数据库异常使测试失败
def run_capacity_race(first_sessions, second_sessions):
    session_ids = []
    for request_number in range(8):
        session_ids.append(create_session(first_sessions, SMOKE_USER_ID).id)
    barrier = Barrier(len(session_ids))
    futures = []
    with ThreadPoolExecutor(max_workers=len(session_ids)) as executor:
        for request_number, session_id in enumerate(session_ids):
            sessions = first_sessions if request_number % 2 == 0 else second_sessions
            futures.append(executor.submit(competing_capacity_request, sessions, session_id, barrier))
        return [future.result(timeout=15) for future in futures]

