"""工作台成果路由，由计划路由统一挂载。"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.api.v1.plan_artifact_versions import router as versions_router
from app.core.plan import ARTIFACT_MAX_PAGE_SIZE, ARTIFACT_PAGE_SIZE
from app.db.session import get_db
from app.schemas.auth import UserInfo
from app.schemas.plan import ArtifactCreate, ArtifactFromMessage, ArtifactUpdate
from app.services import plan_artifacts
from app.utils.response import success

router = APIRouter()
router.include_router(versions_router)


# 做什么：保存手工成果
# 入参：请求体、当前用户与写会话
# 返回：成果详情；计划不可见时返回 404/6003
@router.post("/artifacts", summary="新建成果")
def create_artifact(
    payload: ArtifactCreate,
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db, use_cache=False),
) -> dict:
    artifact = plan_artifacts.create_artifact(db_session, current_user.id, payload)
    return success(artifact.model_dump(mode="json"))


# 做什么：保存助手回答
# 入参：来源请求体、当前用户与写会话
# 返回：成果详情；来源不可用时返回业务码 1000
@router.post("/artifacts/from-message", summary="把回答存为成果")
def create_artifact_from_message(
    payload: ArtifactFromMessage,
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db, use_cache=False),
) -> dict:
    artifact = plan_artifacts.create_artifact_from_message(db_session, current_user.id, payload)
    return success(artifact.model_dump(mode="json"))


# 做什么：分页列出个人成果摘要
# 入参：计划筛选、分页、当前用户与读会话
# 返回：成果摘要及分页信息
@router.get("/artifacts", summary="成果列表")
def list_artifacts(
    project_id: int | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=ARTIFACT_PAGE_SIZE, ge=1, le=ARTIFACT_MAX_PAGE_SIZE),
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db),
) -> dict:
    artifacts = plan_artifacts.list_artifacts(db_session, current_user.id, project_id, page, page_size)
    return success(artifacts.model_dump(mode="json"))


# 做什么：读取完整成果
# 入参：成果编号、当前用户与读会话
# 返回：成果详情；不可见时返回 404/6007
@router.get("/artifacts/{artifact_id}", summary="成果详情")
def get_artifact(
    artifact_id: int,
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db),
) -> dict:
    artifact = plan_artifacts.get_artifact(db_session, current_user.id, artifact_id)
    return success(artifact.model_dump(mode="json"))


# 做什么：更新成果的提交字段
# 入参：成果编号、请求体、当前用户与写会话
# 返回：成果详情；不可见时返回 404/6007
@router.patch("/artifacts/{artifact_id}", summary="修改成果")
def update_artifact(
    artifact_id: int,
    payload: ArtifactUpdate,
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db, use_cache=False),
) -> dict:
    artifact = plan_artifacts.update_artifact(db_session, current_user.id, artifact_id, payload)
    return success(artifact.model_dump(mode="json"))


# 做什么：软删除成果
# 入参：成果编号、当前用户与写会话
# 返回：删除确认；不可见时返回 404/6007
@router.delete("/artifacts/{artifact_id}", summary="删除成果")
def delete_artifact(
    artifact_id: int,
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db, use_cache=False),
) -> dict:
    plan_artifacts.delete_artifact(db_session, current_user.id, artifact_id)
    return success({"deleted": True})
