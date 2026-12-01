"""在短事务内修改本人的会话选库。"""
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.core.chat_errors import ChatBusyError
from app.core.errors import KnowledgeBaseNotFoundError
from app.models.chat import ChatSession
from app.schemas.chat import ChatSessionItem
from app.services.chat_history import SessionFactory, owned_session, public_session
from app.services.knowledge import require_owned_knowledge_base
from app.services.plan_common import owned_project


# 做什么：在已锁定会话上写入互斥的检索范围并保留排序
# 入参：写会话、对话行、最终知识库编号和最终计划编号
# 返回：更新后的会话公开字段；保存失败交给外层事务回滚
def _save_selection(
    db_session: Session, chat_session: ChatSession, knowledge_base_id: int | None, plan_project_id: int | None,
) -> ChatSessionItem:
    if (chat_session.knowledge_base_id, chat_session.plan_project_id) != (knowledge_base_id, plan_project_id):
        chat_session.knowledge_base_id = knowledge_base_id
        chat_session.plan_project_id = plan_project_id
        # 显式保留更新时间，避免 ORM 的 onupdate 改变会话排序。
        flag_modified(chat_session, "updated_at")
        db_session.flush()
    return public_session(chat_session)


# 做什么：为本人的空闲会话选择或清除知识库
# 入参：会话工厂、用户编号、会话编号和可为空的知识库编号
# 返回：更新后的会话公开字段；会话不可见、忙碌或知识库不可见时抛对应异常
def set_session_knowledge_base(
    sessions: SessionFactory, user_id: int, session_id: int, knowledge_base_id: int | None
) -> ChatSessionItem:
    with sessions.begin() as db_session:
        base_error = None
        if knowledge_base_id is not None:
            # 与删库保持相同的加锁顺序，避免彼此等待。会话自身错误仍优先返回。
            try:
                require_owned_knowledge_base(db_session, user_id, knowledge_base_id)
            except KnowledgeBaseNotFoundError as error:
                base_error = error
        chat_session = owned_session(db_session, user_id, session_id, lock=True)
        if chat_session.active_request_id is not None:
            raise ChatBusyError()
        if base_error is not None:
            raise base_error
        plan_project_id = chat_session.plan_project_id if knowledge_base_id is None else None
        return _save_selection(db_session, chat_session, knowledge_base_id, plan_project_id)


# 做什么：为本人的空闲会话选择或清除计划
# 入参：会话工厂、用户编号、会话编号和可为空的计划编号
# 返回：更新后的会话；会话不可见、忙碌或计划不可见时抛对应异常
def set_session_plan_project(
    sessions: SessionFactory, user_id: int, session_id: int, project_id: int | None,
) -> ChatSessionItem:
    with sessions.begin() as db_session:
        chat_session = owned_session(db_session, user_id, session_id, lock=True)
        if chat_session.active_request_id is not None:
            raise ChatBusyError()
        if project_id is not None:
            owned_project(db_session, user_id, project_id, lock=True)
        knowledge_base_id = chat_session.knowledge_base_id if project_id is None else None
        return _save_selection(db_session, chat_session, knowledge_base_id, project_id)
