"""回放本人的编排工单。"""
from fastapi import APIRouter, Depends

from app.schemas.auth import UserInfo
from app.services.agent_runs import require_run_detail
from app.utils.response import success

router = APIRouter(tags=["智能体编排"])


# 做什么：把回放接口接到对话路由，并沿用对话的两个依赖
# 入参：对话鉴权依赖和会话工厂依赖
# 返回：无；回放接口注册到本模块路由
def register_agent_run_route(get_chat_user, get_chat_sessions) -> None:
    # 做什么：取得本人工单和工序的回放内容
    # 入参：工单编号、已验证用户及会话工厂
    # 返回：统一成功响应；越权或不存在由服务抛 404/7001
    @router.get("/runs/{run_id}", summary="回放本人编排记录")
    def get_run_endpoint(run_id: int, current_user: UserInfo = Depends(get_chat_user),
                         sessions=Depends(get_chat_sessions)) -> dict:
        return success(require_run_detail(sessions, current_user.id, run_id))
