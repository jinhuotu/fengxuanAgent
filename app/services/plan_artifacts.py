"""保存本人手工成果与已完成的助手回答，提供分页摘要和正文。"""
from sqlalchemy import and_, delete, func, select
from sqlalchemy.orm import Session

from app.core.chat import MessageRole, MessageStatus
from app.core.errors import BusinessError, PlanArtifactNotFoundError, PlanArtifactVersionNotFoundError
from app.core.logging import get_logger
from app.core.plan import (
    ARTIFACT_CHAT_TITLE_LENGTH, ARTIFACT_CONTENT_LENGTH, ARTIFACT_FALLBACK_TITLE,
    ARTIFACT_INVALID_MESSAGE, ARTIFACT_MAX_PAGE_SIZE, ARTIFACT_SUMMARY_LENGTH,
    ARTIFACT_TOO_LONG_MESSAGE, ARTIFACT_VERSION_LIMIT, ArtifactSource,
)
from app.models.chat import ChatMessage, ChatSession
from app.models.plan import IS_DELETED, IS_NOT_DELETED, PlanArtifact, PlanArtifactVersion, PlanProject
from app.schemas.plan import (
    ArtifactCreate, ArtifactFromMessage, ArtifactItem, ArtifactListResponse, ArtifactSummary, ArtifactUpdate,
    ArtifactVersionItem, ArtifactVersionPage, ArtifactVersionSummary,
)
from app.services.plan_artifact_index import drop_artifact_index, index_artifact
from app.services.plan_common import owned_filter, owned_project

logger = get_logger(__name__)


# 做什么：用一条查询返回成果及可见的计划标题
# 入参：当前用户编号
# 返回：查询表达式，成果没有有效计划时仍保留该行
def artifact_list_query(owner_id: int):
    # 新手注意：左连接像在清单旁补标签，找不到标签时也保留原条目。
    return (
        select().select_from(PlanArtifact)
        .outerjoin(PlanProject, and_(PlanProject.id == PlanArtifact.project_id, owned_filter(PlanProject, owner_id)))
        .where(owned_filter(PlanArtifact, owner_id))
        .order_by(PlanArtifact.created_at.desc(), PlanArtifact.id.desc())
    )


# 做什么：把标题或摘要中的换行压成空格
# 入参：截取的正文
# 返回：可在一行内展示的文本
def single_line(text: str) -> str:
    return " ".join(text.splitlines()).strip()


# 做什么：确认成果存在且归属本人
# 入参：数据库会话、用户编号、成果编号和是否加行锁
# 返回：成果行；不可见时抛 404/6007
def _owned_artifact(db_session: Session, owner_id: int, artifact_id: int, *, lock: bool = False) -> PlanArtifact:
    statement = select(PlanArtifact).where(PlanArtifact.id == artifact_id, owned_filter(PlanArtifact, owner_id))
    if lock:
        statement = statement.with_for_update()
    artifact = db_session.scalar(statement)
    if artifact is None:
        raise PlanArtifactNotFoundError()
    return artifact


# 做什么：将成果行、可见计划标题和正文转成详情
# 入参：数据库会话及已校验归属的成果
# 返回：包含完整正文与来源编号的详情
def _artifact_item(db_session: Session, artifact: PlanArtifact) -> ArtifactItem:
    project_title = None
    if artifact.project_id is not None:
        project_title = db_session.scalar(select(PlanProject.title).where(
            PlanProject.id == artifact.project_id, owned_filter(PlanProject, artifact.owner_id),
        ))
    return ArtifactItem(
        id=artifact.id, title=artifact.title, project_id=artifact.project_id, project_title=project_title,
        source_kind=artifact.source_kind, summary=single_line(artifact.content[:ARTIFACT_SUMMARY_LENGTH]),
        created_at=artifact.created_at, content=artifact.content, format=artifact.format,
        source_session_id=artifact.source_session_id, source_message_id=artifact.source_message_id,
        updated_at=artifact.updated_at,
    )


# 做什么：校验计划并写入新成果
# 入参：事务内的数据库会话及新成果行
# 返回：新成果详情；计划不可见时抛 404/6003
def _insert_artifact(db_session: Session, artifact: PlanArtifact) -> ArtifactItem:
    if artifact.project_id is not None:
        # 只校验归属，不锁计划行：成果写入和计划行没有写冲突，加锁只会扩大争用面。
        owned_project(db_session, artifact.owner_id, artifact.project_id)
    db_session.add(artifact)
    db_session.flush()
    return _artifact_item(db_session, artifact)


# 做什么：成果已提交后尝试建立检索索引
# 入参：已结束写事务的会话与成果详情
# 返回：无；索引故障只记录成果编号和异常类型
def _try_index_artifact(db_session: Session, artifact: ArtifactItem) -> None:
    try:
        index_artifact(db_session, artifact)
    except Exception as error:
        logger.warning("成果索引失败 | artifact_id=%s | error_type=%s", artifact.id, type(error).__name__)


# 做什么：保存手工成果
# 入参：写会话、用户编号、已校验的请求
# 返回：新成果详情；失败时撤销写入
def create_artifact(db_session: Session, owner_id: int, payload: ArtifactCreate) -> ArtifactItem:
    artifact = PlanArtifact(
        owner_id=owner_id, title=payload.title, content=payload.content,
        project_id=payload.project_id, format=payload.format,
    )
    with db_session.begin():
        item = _insert_artifact(db_session, artifact)
    _try_index_artifact(db_session, item)
    return item


# 做什么：检查本人会话及已完成的助手消息
# 入参：数据库会话、用户编号和来源请求
# 返回：原回答正文；来源不可用时抛参数错误
def _load_answer(db_session: Session, owner_id: int, payload: ArtifactFromMessage) -> str:
    session_id = db_session.scalar(select(ChatSession.id).where(
        ChatSession.id == payload.session_id, ChatSession.user_id == owner_id,
        ChatSession.is_deleted == IS_NOT_DELETED,
    ))
    if session_id is None:
        raise BusinessError(ARTIFACT_INVALID_MESSAGE)
    content = db_session.scalar(select(ChatMessage.content).where(
        ChatMessage.id == payload.message_id, ChatMessage.session_id == session_id,
        ChatMessage.role == MessageRole.ASSISTANT, ChatMessage.status == MessageStatus.COMPLETED,
        ChatMessage.is_deleted == IS_NOT_DELETED,
    ))
    if content is None:
        raise BusinessError(ARTIFACT_INVALID_MESSAGE)
    return content


# 做什么：从完成的助手回答保存成果快照
# 入参：写会话、用户编号、来源消息及可选标题和计划
# 返回：新成果详情；来源不可用或正文超长时抛参数错误
def create_artifact_from_message(db_session: Session, owner_id: int, payload: ArtifactFromMessage) -> ArtifactItem:
    with db_session.begin():
        content = _load_answer(db_session, owner_id, payload)
        if len(content) > ARTIFACT_CONTENT_LENGTH:
            raise BusinessError(ARTIFACT_TOO_LONG_MESSAGE)
        default_title = single_line(content)[:ARTIFACT_CHAT_TITLE_LENGTH].strip() or ARTIFACT_FALLBACK_TITLE
        artifact = PlanArtifact(
            owner_id=owner_id, project_id=payload.project_id, title=payload.title or default_title, content=content,
            source_kind=ArtifactSource.CHAT, source_session_id=payload.session_id, source_message_id=payload.message_id,
        )
        item = _insert_artifact(db_session, artifact)
    _try_index_artifact(db_session, item)
    return item


# 做什么：按时间倒序分页列出成果摘要
# 入参：读会话、用户编号、可选计划、页码和每页条数
# 返回：当前页及总数；空页返回空列表
def list_artifacts(
    db_session: Session, owner_id: int, project_id: int | None, page: int, page_size: int,
) -> ArtifactListResponse:
    statement = artifact_list_query(owner_id).add_columns(
        PlanArtifact.id, PlanArtifact.title, PlanArtifact.project_id, PlanProject.title.label("project_title"),
        PlanArtifact.source_kind, PlanArtifact.created_at,
        func.substr(PlanArtifact.content, 1, ARTIFACT_SUMMARY_LENGTH).label("summary"),
    )
    count_statement = select(func.count()).select_from(PlanArtifact).where(owned_filter(PlanArtifact, owner_id))
    if project_id is not None:
        statement = statement.where(PlanArtifact.project_id == project_id)
        count_statement = count_statement.where(PlanArtifact.project_id == project_id)
    rows = db_session.execute(statement.offset((page - 1) * page_size).limit(page_size)).mappings()
    items = []
    for row in rows:
        item = ArtifactSummary.model_validate(row)
        item.summary = single_line(item.summary)
        items.append(item)
    return ArtifactListResponse(items=items, total=db_session.scalar(count_statement), page=page, page_size=page_size)


# 做什么：读取成果详情及其正文
# 入参：读会话、用户编号和成果编号
# 返回：本人可见的成果详情；不可见时抛 404/6007
def get_artifact(db_session: Session, owner_id: int, artifact_id: int) -> ArtifactItem:
    return _artifact_item(db_session, _owned_artifact(db_session, owner_id, artifact_id))


# 做什么：限定版本查询的成果和用户
# 入参：成果编号与当前用户编号
# 返回：版本表的查询条件
def _version_filter(owner_id: int, artifact_id: int):
    return and_(PlanArtifactVersion.owner_id == owner_id, PlanArtifactVersion.artifact_id == artifact_id)


# 做什么：在当前写事务内留存编辑前的成果，并裁剪最旧版本
# 入参：写会话和已经锁定的成果行
# 返回：无；失败时由调用者的事务整体回滚
def _snapshot_version(db_session: Session, artifact: PlanArtifact) -> None:
    scope = _version_filter(artifact.owner_id, artifact.id)
    latest = db_session.scalar(select(func.max(PlanArtifactVersion.version_no)).where(scope)) or 0
    version_no = latest + 1
    db_session.add(PlanArtifactVersion(
        artifact_id=artifact.id, owner_id=artifact.owner_id, version_no=version_no,
        title=artifact.title, content=artifact.content, format=artifact.format,
    ))
    db_session.flush()
    # 新手注意：只允许从队尾追加、从队首淘汰，版本号连续，所以可以直接算出淘汰线。
    cutoff = version_no - ARTIFACT_VERSION_LIMIT
    if cutoff > 0:
        db_session.execute(delete(PlanArtifactVersion).where(scope, PlanArtifactVersion.version_no <= cutoff))


# 做什么：更新提交的成果字段，允许将计划清空
# 入参：写会话、用户编号、成果编号及修改请求
# 返回：更新后的详情；成果或新计划不可见时抛业务错误
def update_artifact(db_session: Session, owner_id: int, artifact_id: int, payload: ArtifactUpdate) -> ArtifactItem:
    with db_session.begin():
        artifact = _owned_artifact(db_session, owner_id, artifact_id, lock=True)
        changes = payload.model_dump(exclude_unset=True, exclude_none=True)
        needs_index = changes.get("title", artifact.title) != artifact.title or (
            changes.get("content", artifact.content) != artifact.content
        )
        if "project_id" in payload.model_fields_set:
            if payload.project_id is not None:
                owned_project(db_session, owner_id, payload.project_id, lock=True)
            changes["project_id"] = payload.project_id
        if needs_index:
            _snapshot_version(db_session, artifact)
        for field_name, field_value in changes.items():
            setattr(artifact, field_name, field_value)
        db_session.flush()
        item = _artifact_item(db_session, artifact)
    if needs_index:
        _try_index_artifact(db_session, item)
    return item


# 做什么：软删除一个成果
# 入参：写会话、用户编号和成果编号
# 返回：无；成果不可见时抛 404/6007
def delete_artifact(db_session: Session, owner_id: int, artifact_id: int) -> None:
    with db_session.begin():
        artifact = _owned_artifact(db_session, owner_id, artifact_id, lock=True)
        artifact.is_deleted = IS_DELETED
    try:
        drop_artifact_index(db_session, artifact_id)
    except Exception as error:
        logger.warning("成果索引清理失败 | artifact_id=%s | error_type=%s", artifact_id, type(error).__name__)


# 做什么：按版本号倒序分页查询本人可见成果的历史摘要
# 入参：读会话、用户编号、成果编号与请求的分页参数
# 返回：历史摘要页；成果不可见时抛 404/6007
def list_versions(db_session: Session, owner_id: int, artifact_id: int, page: int, page_size: int) -> ArtifactVersionPage:
    _owned_artifact(db_session, owner_id, artifact_id)
    scope = _version_filter(owner_id, artifact_id)
    page_size = min(page_size, ARTIFACT_MAX_PAGE_SIZE)
    total = db_session.scalar(select(func.count()).select_from(PlanArtifactVersion).where(scope))
    offset = (page - 1) * page_size
    if offset >= total:
        return ArtifactVersionPage(items=[], total=total, page=page, page_size=page_size)
    statement = select(
        PlanArtifactVersion.version_no, PlanArtifactVersion.title, PlanArtifactVersion.created_at,
        func.substr(PlanArtifactVersion.content, 1, ARTIFACT_SUMMARY_LENGTH).label("summary"),
    ).where(scope).order_by(PlanArtifactVersion.version_no.desc()).offset(offset).limit(page_size)
    items = [
        ArtifactVersionSummary(version_no=row.version_no, title=row.title,
                               summary=single_line(row.summary), created_at=row.created_at)
        for row in db_session.execute(statement)
    ]
    return ArtifactVersionPage(items=items, total=total, page=page, page_size=page_size)


# 做什么：读取已校验可见成果中的指定版本
# 入参：数据库会话、已校验的成果行和版本号
# 返回：历史版本；找不到时抛 404/6008
def _load_version(db_session: Session, artifact: PlanArtifact, version_no: int) -> PlanArtifactVersion:
    version = db_session.scalar(select(PlanArtifactVersion).where(
        _version_filter(artifact.owner_id, artifact.id), PlanArtifactVersion.version_no == version_no,
    ))
    if version is None:
        raise PlanArtifactVersionNotFoundError()
    return version


# 做什么：读取本人成果某个版本的完整标题、正文和格式
# 入参：读会话、用户编号、成果编号和版本号
# 返回：历史版本详情；成果或版本不可见时抛相应业务错误
def get_version(db_session: Session, owner_id: int, artifact_id: int, version_no: int) -> ArtifactVersionItem:
    artifact = _owned_artifact(db_session, owner_id, artifact_id)
    return ArtifactVersionItem.model_validate(_load_version(db_session, artifact, version_no))


# 做什么：保留当前版本并在同一事务恢复目标版本
# 入参：写会话、用户编号、成果编号和目标版本号
# 返回：恢复后的成果详情；成果或版本不可见时抛相应业务错误
def restore_version(db_session: Session, owner_id: int, artifact_id: int, version_no: int) -> ArtifactItem:
    with db_session.begin():
        artifact = _owned_artifact(db_session, owner_id, artifact_id, lock=True)
        version = _load_version(db_session, artifact, version_no)
        # 目标版本可能因本次快照而被裁剪，先取出要恢复的字段。
        title, content, artifact_format = version.title, version.content, version.format
        needs_index = (artifact.title, artifact.content) != (title, content)
        _snapshot_version(db_session, artifact)
        artifact.title = title
        artifact.content = content
        artifact.format = artifact_format
        db_session.flush()
        item = _artifact_item(db_session, artifact)
    if needs_index:
        _try_index_artifact(db_session, item)
    return item
