"""测试共用夹具：每个用例独享 SQLite 文件库，并让接口读取同一个库。"""
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import URL, create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.db.base import Base
from app.models.user import User


# 做什么：创建每个用例独享的 SQLite 文件库并种两个用户
# 入参：pytest 提供的用例临时目录
# 返回：测试会话；结束或异常时关闭连接
@pytest.fixture
def plan_session(tmp_path: Path) -> Iterator[Session]:
    from app.core.security import hash_password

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
    from app.db import session as database_session
    from app.main import app

    monkeypatch.setattr(database_session, "SessionLocal", sessionmaker(bind=plan_session.bind))
    with TestClient(app) as client:
        yield client
