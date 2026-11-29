"""公开本次应用启动时采集的媒体依赖状态。"""
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.core.errors import CODE_KNOWLEDGE_MEDIA_UNAVAILABLE, KnowledgeMediaUnavailableError
from app.utils.response import success

router = APIRouter(tags=["健康检查"])


# 做什么：发布媒体依赖的就绪状态与版本
# 入参：已完成启动检查的应用请求
# 返回：统一响应；缺失依赖时返回 503/4010 以及同样的状态字段
@router.get("/health/media", summary="媒体工具健康检查")
def media_health_check(request: Request) -> JSONResponse:
    health = request.app.state.media_health
    if health.ready:
        return JSONResponse(success(health.report))
    body = {"code": CODE_KNOWLEDGE_MEDIA_UNAVAILABLE, "message": KnowledgeMediaUnavailableError.message,
            "data": health.report}
    return JSONResponse(body, status_code=KnowledgeMediaUnavailableError.http_status)
