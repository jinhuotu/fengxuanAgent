"""为每轮对话解析当前可见的文档检索范围。"""
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.errors import PlanProjectNotFoundError
from app.core.logging import get_logger
from app.core.plan import RETRIEVAL_BASE_LIMIT
from app.schemas.chat import PreparedTurn
from app.services.chat_history import SessionFactory
from app.services.plan_projects import list_project_bases

logger = get_logger(__name__)


# 做什么：将会话选库或选计划解析为有序且去重的知识库列表
# 入参：读会话、当前用户、可选的单库编号和计划编号
# 返回：生效的知识库编号；项目不存在、不可见或没有有效库时为空
def resolve_knowledge_base_ids(
    db_session: Session, owner_id: int, knowledge_base_id: int | None, plan_project_id: int | None,
) -> list[int]:
    if knowledge_base_id is not None:
        return [knowledge_base_id]
    if plan_project_id is None:
        return []
    try:
        base_ids = list_project_bases(db_session, owner_id, plan_project_id)
    except PlanProjectNotFoundError:
        return []
    return list(dict.fromkeys(base_ids))[:RETRIEVAL_BASE_LIMIT]


# 做什么：在调用线程自己的短会话内读取计划的库
# 入参：会话工厂、当前用户与计划编号
# 返回：已校验的库列表；数据库异常时记录日志并按空范围处理
def _load_plan_scope(sessions: SessionFactory, owner_id: int, project_id: int) -> list[int]:
    try:
        with sessions() as db_session:
            return resolve_knowledge_base_ids(db_session, owner_id, None, project_id)
    except SQLAlchemyError as error:
        logger.warning("计划检索范围读取失败 | owner_id=%s | project_id=%s | error_type=%s",
                       owner_id, project_id, type(error).__name__)
        return []


# 做什么：为当前轮次准备文档范围，只有按计划检索时才读库
# 入参：会话工厂和已接收的请求快照
# 返回：可直接交给两路检索的库列表
async def resolve_turn_knowledge_base_ids(sessions: SessionFactory, turn: PreparedTurn) -> list[int]:
    if turn.knowledge_base_id is not None:
        return [turn.knowledge_base_id]
    if turn.plan_project_id is None:
        return []
    return await run_in_threadpool(_load_plan_scope, sessions, turn.user_id, turn.plan_project_id)
