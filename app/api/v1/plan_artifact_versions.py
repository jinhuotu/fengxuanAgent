"""工作台成果历史版本的列表、预览和恢复接口。"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.plan import ARTIFACT_PAGE_SIZE
from app.db.session import get_db
from app.schemas.auth import UserInfo
from app.services import plan_artifacts
from app.utils.response import success

router = APIRouter(prefix="/artifacts/{artifact_id}/versions")


# 做什么：分页读取成果的历史版本摘要
# 入参：成果编号、分页、当前用户与读会话
# 返回：历史版本摘要页；成果不可见时返回 404/6007
@router.get("", summary="成果历史版本列表")
def list_versions(
    artifact_id: int,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=ARTIFACT_PAGE_SIZE, ge=1),
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db),
) -> dict:
    versions = plan_artifacts.list_versions(db_session, current_user.id, artifact_id, page, page_size)
    return success(versions.model_dump(mode="json"))


# 做什么：预览某个版本的完整正文
# 入参：成果编号、版本号、当前用户与读会话
# 返回：完整版本；版本不存在时返回 404/6008
@router.get("/{version_no}", summary="成果历史版本详情")
def get_version(
    artifact_id: int,
    version_no: int,
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db),
) -> dict:
    version = plan_artifacts.get_version(db_session, current_user.id, artifact_id, version_no)
    return success(version.model_dump(mode="json"))


# 做什么：恢复某个版本并保留恢复前的成果
# 入参：成果编号、版本号、当前用户与独立写会话
# 返回：恢复后的成果详情；版本不存在时返回 404/6008
@router.post("/{version_no}/restore", summary="恢复成果历史版本")
def restore_version(
    artifact_id: int,
    version_no: int,
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db, use_cache=False),
) -> dict:
    artifact = plan_artifacts.restore_version(db_session, current_user.id, artifact_id, version_no)
    return success(artifact.model_dump(mode="json"))
