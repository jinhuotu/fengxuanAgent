"""登录用户的知识库与文档接口。"""
from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.db.session import get_db
from app.schemas.auth import UserInfo
from app.schemas.knowledge import (
    KnowledgeBaseCreate,
    KnowledgeBaseListQuery,
    KnowledgeBaseUpdate,
    KnowledgeChunkSearchRequest,
    KnowledgeDocumentCreate,
    KnowledgeDocumentUpdate,
)
from app.services import knowledge as knowledge_service
from app.services.knowledge_document_edits import update_document_title
from app.services.knowledge_upload import upload_knowledge_document
from app.utils.response import success

router = APIRouter(prefix="/knowledge-bases", tags=["知识库"])
chunk_router = APIRouter(prefix="/knowledge-chunks", tags=["知识库"])
FILE_UPLOAD_REQUEST = {"requestBody": {"required": True, "content": {
    "multipart/form-data": {"schema": {
        "type": "object", "required": ["file"], "properties": {"file": {"type": "string", "format": "binary"}},
    }},
}}}


# 做什么：按切片编号返回本人引用所指的原文片段
# 入参：路径中的切片编号、已登录用户及请求级数据库会话
# 返回：统一响应；未登录或切片不可见时返回对应错误
@chunk_router.get("/{chunk_id}", summary="查看本人知识库切片原文")
def get_knowledge_chunk(
    chunk_id: int,
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db),
) -> dict:
    detail = knowledge_service.get_knowledge_chunk(db_session, current_user.id, chunk_id)
    return success(detail.model_dump(mode="json"))


# 做什么：接收建库请求并返回新库的公开字段
# 入参：已校验的请求体、当前用户和独立写入会话
# 返回：统一响应；未登录返回 401，参数错误返回 422
@router.post("", summary="新建个人知识库")
def create_knowledge_base(
    payload: KnowledgeBaseCreate,
    current_user: UserInfo = Depends(get_current_user),
    # 新手注意：鉴权查询已经用了自己的草稿纸，另取一张给建库事务使用。
    db_session: Session = Depends(get_db, use_cache=False),
) -> dict:
    knowledge_base = knowledge_service.create_knowledge_base(db_session, current_user.id, payload)
    return success(knowledge_base.model_dump(mode="json"))


# 做什么：编辑本人知识库元数据
# 入参：库编号、经校验的补丁、当前用户和独立写入会话
# 返回：完整知识库公开条目；不可见或参数不合法时返回对应错误
@router.patch("/{knowledge_base_id}", summary="编辑本人知识库")
def patch_knowledge_base(
    knowledge_base_id: int, payload: KnowledgeBaseUpdate,
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db, use_cache=False),
) -> dict:
    item = knowledge_service.update_knowledge_base(db_session, current_user.id, knowledge_base_id, payload)
    return success(item.model_dump(mode="json"))


# 做什么：接收分页参数并返回当前用户的知识库
# 入参：已校验的分页参数、当前用户和请求级数据库会话
# 返回：统一分页响应；未登录返回 401，参数错误返回 422
@router.get("", summary="本库列表")
def list_knowledge_bases(
    query: KnowledgeBaseListQuery = Depends(),
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db),
) -> dict:
    knowledge_bases = knowledge_service.list_knowledge_bases(db_session, current_user.id, query)
    return success(knowledge_bases.model_dump(mode="json"))


# 做什么：返回当前可上传的文件类型，供前端渲染类型卡片
# 入参：已登录用户
# 返回：类型编号、名称、后缀、是否可用与未启用说明
@router.get("/file-types", summary="可上传的文件类型")
def list_knowledge_file_types(current_user: UserInfo = Depends(get_current_user)) -> dict:
    file_types = knowledge_service.list_file_types()
    return success([file_type.model_dump(mode="json") for file_type in file_types])


# 做什么：接收纯文本文档并返回创建结果
# 入参：知识库编号、已校验的请求体、当前用户和独立写入会话
# 返回：统一响应；未登录、库不可见或参数错误时返回对应错误
@router.post("/{knowledge_base_id}/documents", summary="上传纯文本文档")
def create_knowledge_document(
    knowledge_base_id: int,
    payload: KnowledgeDocumentCreate,
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db, use_cache=False),
) -> dict:
    document = knowledge_service.create_knowledge_document(
        db_session, current_user.id, knowledge_base_id, payload
    )
    return success(document.model_dump(mode="json"))


# 做什么：接收文件流并交给知识库上传服务
# 入参：库编号、上传请求、已登录用户和独立写入会话
# 返回：202 和待处理文档；归属、类型或接收错误沿用原业务错误
@router.post(
    "/{knowledge_base_id}/documents/file", status_code=status.HTTP_202_ACCEPTED,
    summary="上传知识库文件", openapi_extra=FILE_UPLOAD_REQUEST,
)
async def create_knowledge_document_from_file(
    knowledge_base_id: int,
    request: Request,
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db, use_cache=False),
) -> dict:
    document = await upload_knowledge_document(
        db_session, current_user.id, knowledge_base_id, request.headers.get("content-type", ""), request.stream(),
    )
    return success(document.model_dump(mode="json"))


# 做什么：查询本人文档当前已提交的任务状态
# 入参：库和文档编号、响应头、已登录用户、请求级会话
# 返回：统一响应；未登录为 401，文档不可见为 404/4002
@router.get("/{knowledge_base_id}/documents/{document_id}/status", summary="查询知识库文档处理状态")
def get_knowledge_document_status(
    knowledge_base_id: int, document_id: int, response: Response,
    current_user: UserInfo = Depends(get_current_user), db_session: Session = Depends(get_db),
) -> dict:
    task = knowledge_service.get_knowledge_document_status(db_session, current_user.id, knowledge_base_id, document_id)
    response.headers["Cache-Control"] = "no-store"
    return success(task.model_dump(mode="json"))


# 做什么：编辑本人文档标题
# 入参：库和文档编号、标题、当前用户和独立写入会话
# 返回：文档公开条目；处理中返回 409/4013
@router.patch("/{knowledge_base_id}/documents/{document_id}", summary="修改本人文档标题")
def patch_knowledge_document(
    knowledge_base_id: int, document_id: int, payload: KnowledgeDocumentUpdate,
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db, use_cache=False),
) -> dict:
    item = update_document_title(db_session, current_user.id, knowledge_base_id, document_id, payload.title)
    return success(item.model_dump(mode="json"))


# 做什么：重新排队本人失败的文档或报告其已有排队状态
# 入参：库和文档编号、响应及已登录用户
# 返回：新入队为 202，已排队为 200；不可见或不可重试时抛业务错误
@router.post(
    "/{knowledge_base_id}/documents/{document_id}/retry",
    status_code=status.HTTP_202_ACCEPTED, summary="重试知识库文档任务",
    responses={status.HTTP_200_OK: {"description": "文档已在队列中"}},
)
def retry_knowledge_document(
    knowledge_base_id: int, document_id: int, response: Response,
    current_user: UserInfo = Depends(get_current_user),
) -> dict:
    accepted, task = knowledge_service.retry_knowledge_document(current_user.id, knowledge_base_id, document_id)
    response.status_code = status.HTTP_202_ACCEPTED if accepted else status.HTTP_200_OK
    return success(task.model_dump(mode="json"))


# 做什么：接收分页参数并返回指定知识库的文档列表
# 入参：知识库编号、已校验的分页参数、当前用户和请求级数据库会话
# 返回：统一分页响应；未登录、库不可见或参数错误时返回对应错误
@router.get("/{knowledge_base_id}/documents", summary="知识库文档列表")
def list_knowledge_documents(
    knowledge_base_id: int,
    query: KnowledgeBaseListQuery = Depends(),
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db),
) -> dict:
    documents = knowledge_service.list_knowledge_documents(
        db_session, current_user.id, knowledge_base_id, query
    )
    return success(documents.model_dump(mode="json"))


# 做什么：接收知识库搜索请求并返回命中的切片
# 入参：知识库编号、已校验的查询请求、当前用户和数据库会话
# 返回：统一响应；未登录、知识库不可见或参数不合法时返回对应错误
@router.post("/{knowledge_base_id}/search", summary="检索本人知识库切片")
def search_knowledge_chunks(
    knowledge_base_id: int,
    payload: KnowledgeChunkSearchRequest,
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db),
) -> dict:
    matches = knowledge_service.search_knowledge_chunks(
        db_session, current_user.id, knowledge_base_id, payload
    )
    return success(matches.model_dump(mode="json"))


# 做什么：删除当前用户指定的知识库
# 入参：知识库编号、已登录用户和独立写入会话
# 返回：统一响应及删除计数；未登录或库不可见时返回对应错误
@router.delete("/{knowledge_base_id}", summary="删除个人知识库")
def delete_knowledge_base(
    knowledge_base_id: int,
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db, use_cache=False),
) -> dict:
    result = knowledge_service.delete_knowledge_base(db_session, current_user.id, knowledge_base_id)
    return success(result.model_dump(mode="json"))


# 做什么：删除当前用户指定的知识库文档
# 入参：知识库编号、文档编号、已登录用户和独立写入会话
# 返回：统一响应及删除切片数；库或文档不可见时返回对应错误
@router.delete("/{knowledge_base_id}/documents/{document_id}", summary="删除知识库文档")
def delete_knowledge_document(
    knowledge_base_id: int,
    document_id: int,
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db, use_cache=False),
) -> dict:
    result = knowledge_service.delete_knowledge_document(db_session, current_user.id, knowledge_base_id, document_id)
    return success(result.model_dump(mode="json"))


# 做什么：分页返回知识库文档的原文切片
# 入参：库编号、文档编号、分页参数、已登录用户和数据库会话
# 返回：统一分页响应；库或文档不可见时返回对应错误
@router.get("/{knowledge_base_id}/documents/{document_id}/chunks", summary="分页查看文档原文切片")
def list_knowledge_document_chunks(
    knowledge_base_id: int,
    document_id: int,
    query: KnowledgeBaseListQuery = Depends(),
    current_user: UserInfo = Depends(get_current_user),
    db_session: Session = Depends(get_db),
) -> dict:
    chunks = knowledge_service.list_knowledge_document_chunks(
        db_session, current_user.id, knowledge_base_id, document_id, query,
    )
    return success(chunks.model_dump(mode="json"))
