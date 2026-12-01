"""测试成果变更前快照、窗口、恢复和可见性。"""
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.plan import ARTIFACT_MAX_PAGE_SIZE, ARTIFACT_PAGE_SIZE, ARTIFACT_SUMMARY_LENGTH
from app.core.security import create_access_token
from app.db import session as database_session
from app.main import app
from app.models.plan import PlanArtifactVersion, PlanProject
from app.rag import artifact_index
from app.schemas.plan import ArtifactUpdate
from app.services import plan_artifacts
from tests.chat_support import file_chat_sessions
from tests.test_plan_artifact_search import OWNER_ID, OTHER_ID, fake_vectors, read_chunks, save_artifact

ORIGINAL = "初版接口说明。"
SECOND = "补充校验规则。"
THIRD = "加上返回样例。"
PROJECT_ID = 12


# 做什么：在两个测试用户的独立库上发真实鉴权请求
# 入参：隔离会话与 pytest 替换工具
# 返回：默认以成果所有者身份发请求的客户端
@pytest.fixture
def version_client(file_chat_sessions, monkeypatch):
    monkeypatch.setattr(database_session, "SessionLocal", file_chat_sessions)
    with TestClient(app, headers={"Authorization": f"Bearer {create_access_token(OWNER_ID)}"}) as client:
        yield client


# 做什么：从数据库核对成果实际保存的所有历史行
# 入参：隔离会话工厂和成果编号
# 返回：按版本号升序排列的历史行
def read_versions(sessions, artifact_id):
    with sessions() as db_session:
        statement = select(PlanArtifactVersion).where(
            PlanArtifactVersion.artifact_id == artifact_id,
        ).order_by(PlanArtifactVersion.version_no)
        return list(db_session.scalars(statement))


# 做什么：通过正常业务入口修改成果
# 入参：隔离会话工厂、成果编号、输入字段
# 返回：修改后的成果详情
def update(sessions, artifact_id, changes):
    with sessions() as db_session:
        return plan_artifacts.update_artifact(db_session, OWNER_ID, artifact_id, ArtifactUpdate.model_validate(changes))


# 做什么：确认两次改正文保留改动前的两份内容
# 入参：隔离会话工厂
# 返回：无；新建产生历史或快照内容不符时失败
def test_content_edits_keep_previous_versions(file_chat_sessions):
    artifact = save_artifact(file_chat_sessions, ORIGINAL)
    assert read_versions(file_chat_sessions, artifact.id) == []
    update(file_chat_sessions, artifact.id, {"content": SECOND})
    update(file_chat_sessions, artifact.id, {"content": THIRD})
    versions = read_versions(file_chat_sessions, artifact.id)
    assert [(version.version_no, version.owner_id, version.content) for version in versions] == [
        (1, OWNER_ID, ORIGINAL), (2, OWNER_ID, SECOND),
    ]


# 做什么：确认只改标题也会保留旧标题
# 入参：隔离会话工厂
# 返回：无；快照丢失标题、正文或格式时失败
def test_title_edit_keeps_previous_title(file_chat_sessions):
    artifact = save_artifact(file_chat_sessions, ORIGINAL)
    update(file_chat_sessions, artifact.id, {"title": "新标题"})
    (version,) = read_versions(file_chat_sessions, artifact.id)
    assert (version.version_no, version.title, version.content, version.format) == (
        1, artifact.title, ORIGINAL, artifact.format,
    )


# 做什么：确保正文标题不变的修改不生成历史
# 入参：隔离会话工厂和待测试的修改字段
# 返回：无；无关改动产生了历史时失败
@pytest.mark.parametrize("changes", [{"format": 2}, {"project_id": PROJECT_ID}, {}, {"content": ORIGINAL}])
def test_edits_without_title_or_content_change_skip_history(file_chat_sessions, changes):
    artifact = save_artifact(file_chat_sessions, ORIGINAL)
    with file_chat_sessions.begin() as db_session:
        db_session.add(PlanProject(id=PROJECT_ID, owner_id=OWNER_ID, title="版本验收计划"))
    updated = update(file_chat_sessions, artifact.id, changes)
    assert all(getattr(updated, field) == value for field, value in changes.items())
    assert read_versions(file_chat_sessions, artifact.id) == []


# 做什么：将窗口缩为三条，检验旧版本物理删除
# 入参：隔离库和常量替换工具
# 返回：无；窗口大小或版本号有偏差时失败
def test_snapshot_limit_prunes_old_rows(file_chat_sessions, monkeypatch):
    monkeypatch.setattr(plan_artifacts, "ARTIFACT_VERSION_LIMIT", 3)
    artifact = save_artifact(file_chat_sessions, ORIGINAL)
    for number in range(1, 6):
        update(file_chat_sessions, artifact.id, {"content": f"第 {number} 次修改"})
    versions = read_versions(file_chat_sessions, artifact.id)
    assert [(version.version_no, version.content) for version in versions] == [
        (3, "第 2 次修改"), (4, "第 3 次修改"), (5, "第 4 次修改"),
    ]


# 做什么：通过 HTTP 恢复历史，并核对快照与最新索引
# 入参：隔离库、登录客户端以及替身向量客户端
# 返回：无；恢复失败、重建次数不符或无法撤销时失败
def test_restore_is_reversible_and_reindexes_once(file_chat_sessions, version_client, fake_vectors, monkeypatch):
    artifact = save_artifact(file_chat_sessions, ORIGINAL)
    update(file_chat_sessions, artifact.id, {"title": "新版", "content": SECOND, "format": 2})
    index_calls = Mock(wraps=artifact_index.upsert_artifact_chunks)
    monkeypatch.setattr(artifact_index, "upsert_artifact_chunks", index_calls)
    response = version_client.post(f"/plan/artifacts/{artifact.id}/versions/1/restore")
    assert response.status_code == 200
    restored = response.json()["data"]
    assert (restored["title"], restored["content"], restored["format"]) == (artifact.title, ORIGINAL, artifact.format)
    versions = read_versions(file_chat_sessions, artifact.id)
    assert [(version.version_no, version.title, version.content, version.format) for version in versions] == [
        (1, artifact.title, ORIGINAL, artifact.format), (2, "新版", SECOND, 2),
    ]
    index_calls.assert_called_once()
    assert [chunk.content for chunk in read_chunks(file_chat_sessions, artifact.id)] == [ORIGINAL]


# 做什么：确认删除成果后历史接口都返回不可见，库内依旧保留快照
# 入参：隔离库和登录客户端
# 返回：无；历史泄露或数据被误删时失败
def test_deleted_artifact_hides_all_version_endpoints(file_chat_sessions, version_client):
    artifact = save_artifact(file_chat_sessions, ORIGINAL)
    update(file_chat_sessions, artifact.id, {"content": SECOND})
    with file_chat_sessions() as db_session:
        plan_artifacts.delete_artifact(db_session, OWNER_ID, artifact.id)
    versions_url = f"/plan/artifacts/{artifact.id}/versions"
    responses = [
        version_client.get(versions_url), version_client.get(f"{versions_url}/1"),
        version_client.post(f"{versions_url}/1/restore"),
    ]
    assert [(reply.status_code, reply.json()["code"]) for reply in responses] == [(404, 6007)] * 3
    assert [version.content for version in read_versions(file_chat_sessions, artifact.id)] == [ORIGINAL]


# 做什么：校验历史分页、摘要和用户归属
# 入参：隔离库和登录客户端
# 返回：无；越权、排序、摘要或分页上限错误时失败
def test_version_pagination_and_ownership(file_chat_sessions, version_client):
    original = "第一行\n" + "字" * ARTIFACT_SUMMARY_LENGTH
    artifact = save_artifact(file_chat_sessions, original)
    update(file_chat_sessions, artifact.id, {"content": SECOND})
    update(file_chat_sessions, artifact.id, {"content": THIRD})
    versions_url = f"/plan/artifacts/{artifact.id}/versions"
    default = version_client.get(versions_url).json()["data"]
    assert default["page_size"] == ARTIFACT_PAGE_SIZE
    capped = version_client.get(versions_url, params={"page_size": ARTIFACT_MAX_PAGE_SIZE + 1}).json()["data"]
    assert capped["page_size"] == ARTIFACT_MAX_PAGE_SIZE and capped["total"] == 2
    assert [item["version_no"] for item in capped["items"]] == [2, 1]
    page = version_client.get(versions_url, params={"page": 2, "page_size": 1}).json()["data"]
    (summary,) = page["items"]
    assert summary["version_no"] == 1 and len(summary["summary"]) == ARTIFACT_SUMMARY_LENGTH
    assert summary["summary"].startswith("第一行 ") and "\n" not in summary["summary"]
    assert set(summary) == {"version_no", "title", "summary", "created_at"}
    detail = version_client.get(f"{versions_url}/1").json()["data"]
    assert detail["content"] == original and detail["format"] == artifact.format
    assert set(detail) == {"version_no", "title", "content", "format", "created_at"}
    other_headers = {"Authorization": f"Bearer {create_access_token(OTHER_ID)}"}
    forbidden = version_client.get(versions_url, headers=other_headers)
    assert forbidden.status_code == 404 and forbidden.json()["code"] == 6007


# 做什么：读取和恢复不存在的版本时返回同一业务错误
# 入参：隔离库和登录客户端
# 返回：无；错误码不符或失败后产生快照时报错
def test_missing_version_returns_6008(file_chat_sessions, version_client):
    artifact = save_artifact(file_chat_sessions, ORIGINAL)
    version_url = f"/plan/artifacts/{artifact.id}/versions/1"
    responses = [version_client.get(version_url), version_client.post(f"{version_url}/restore")]
    assert [(reply.status_code, reply.json()["code"]) for reply in responses] == [(404, 6008)] * 2
    assert all(reply.json()["message"] == "成果版本不存在" for reply in responses)
    assert read_versions(file_chat_sessions, artifact.id) == []


# 做什么：检查服务在两处写入后遇到异常时事务整体回滚
# 入参：隔离库和替换工具
# 返回：无；正文、历史或索引被失败写入影响时失败
def test_snapshot_and_update_roll_back_together(file_chat_sessions, monkeypatch):
    artifact = save_artifact(file_chat_sessions, ORIGINAL)
    reindex = Mock()
    monkeypatch.setattr(plan_artifacts, "_try_index_artifact", reindex)
    with monkeypatch.context() as patch:
        patch.setattr(plan_artifacts, "_artifact_item", Mock(side_effect=RuntimeError("模拟提交前故障")))
        with pytest.raises(RuntimeError, match="模拟提交前故障"):
            update(file_chat_sessions, artifact.id, {"content": SECOND})
    with file_chat_sessions() as db_session:
        current = plan_artifacts.get_artifact(db_session, OWNER_ID, artifact.id)
    assert current.content == ORIGINAL and read_versions(file_chat_sessions, artifact.id) == []
    reindex.assert_not_called()


# 做什么：验证恢复窗口中最旧版本时，先取出的原文仍可恢复
# 入参：隔离库和窗口常量替换工具
# 返回：无；裁剪影响恢复，或恢复前快照丢失时失败
def test_restore_can_use_oldest_version_while_pruning(file_chat_sessions, monkeypatch):
    monkeypatch.setattr(plan_artifacts, "ARTIFACT_VERSION_LIMIT", 2)
    artifact = save_artifact(file_chat_sessions, ORIGINAL)
    update(file_chat_sessions, artifact.id, {"content": SECOND})
    update(file_chat_sessions, artifact.id, {"content": THIRD})
    with file_chat_sessions() as db_session:
        restored = plan_artifacts.restore_version(db_session, OWNER_ID, artifact.id, 1)
    assert restored.content == ORIGINAL
    assert [(version.version_no, version.content) for version in read_versions(file_chat_sessions, artifact.id)] == [
        (2, SECOND), (3, THIRD),
    ]
