"""把业务异常和请求校验错误转换为统一响应。"""
import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.core import errors

logger = logging.getLogger(errors.__name__)


# 做什么：按原有协议返回业务异常，并记录可用于排查的请求信息
# 入参：请求和服务抛出的业务异常
# 返回：异常指定的 HTTP 状态码和业务码
async def _handle_business_error(request: Request, error: errors.BusinessError) -> JSONResponse:
    if error.code not in errors.CODE_NOT_LOGGED:
        logger.info(
            "业务错误 | %s %s | code=%s | http=%s | user_id=%s",
            request.method, request.url.path, error.code, error.http_status,
            getattr(request.state, "user_id", "-"),
        )
    return JSONResponse(
        status_code=error.http_status,
        content={"code": error.code, "message": error.message, "data": None},
    )


# 做什么：从校验错误中生成前端可读的提示
# 入参：请求和框架产生的参数校验异常
# 返回：422 与首个非法字段的信息
async def _handle_validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
    first_error = error.errors()[0]
    field_path = ".".join(str(part) for part in first_error["loc"] if part != "body")
    readable_message = f"参数不合法：{field_path} {first_error['msg']}"
    return JSONResponse(
        status_code=422,
        content={"code": errors.CODE_INVALID_PARAMS, "message": readable_message, "data": None},
    )


# 做什么：记录意外故障，并对客户端返回统一文案
# 入参：当前请求和意外异常
# 返回：500 与通用错误码
async def _handle_unexpected_error(request: Request, error: Exception) -> JSONResponse:
    # 完整堆栈只进日志，日志里带请求路径，方便定位。
    logger.exception("未处理异常 | %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"code": errors.CODE_INTERNAL_ERROR, "message": errors.INTERNAL_ERROR_MESSAGE, "data": None},
    )


# 做什么：装配统一的业务、校验和兜底异常处理器
# 入参：FastAPI 应用实例
# 返回：无；将处理器注册到应用
def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(errors.BusinessError, _handle_business_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(Exception, _handle_unexpected_error)
