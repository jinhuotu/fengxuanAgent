"""采集媒体依赖就绪状态，交给启动日志和健康路由复用。"""
from dataclasses import dataclass
from pathlib import Path

from app.core import media_tools
from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)
MEDIA_VERSION_ARGUMENTS = {
    media_tools.FFMPEG: ["-version"],
    media_tools.FFPROBE: ["-version"],
    media_tools.TESSERACT: ["--version"],
}


@dataclass(frozen=True)
class MediaHealth:
    """同一次启动检查的公开字段和就绪结论。"""

    ready: bool
    report: dict


# 做什么：逐项记录二进制绝对路径、版本及不可用的候选位置
# 入参：媒体工具名、已解析的绝对路径和应用配置
# 返回：版本首行，缺失或执行失败时返回 None
def check_tool_version(name: str, path: Path | None, settings: Settings) -> str | None:
    lines = media_tools.probe_tool(path, MEDIA_VERSION_ARGUMENTS[name])
    if not lines:
        media_tools.log_missing_tool(name, settings)
        return None
    logger.info("媒体工具就绪 | tool=%s | path=%s | version=%s", name, path, lines[0])
    return lines[0]


# 做什么：记录模型目录、缓存绝对路径和 tokenizer 检查结果
# 入参：应用配置
# 返回：模型公开健康字段，不在响应中公开本机目录
def check_asr(settings: Settings) -> dict:
    cache_dir = media_tools.project_path(settings.knowledge_asr_cache_dir)
    model = media_tools.find_asr_model(settings.knowledge_asr_model, cache_dir, settings.knowledge_asr_model_dir)
    tokenizer = model is not None and (model / media_tools.ASR_TOKENIZER_FILENAME).is_file()
    ready = media_tools.asr_model_ready(model)
    log = logger.info if ready else logger.warning
    log("语音模型自检 | cache=%s | directory=%s | tokenizer=%s | ready=%s", cache_dir, model, tokenizer, ready)
    return {"ready": ready, "tokenizer_present": tokenizer}


# 做什么：在应用启动时按当前配置检查媒体工具与语音模型
# 入参：应用配置
# 返回：可用于健康路由的公开报告，依赖缺失时状态为 degraded
def inspect_media_health(settings: Settings) -> MediaHealth:
    tools = {}
    for name in MEDIA_VERSION_ARGUMENTS:
        path = media_tools.resolve_media_tool(name, settings)
        version = check_tool_version(name, path, settings)
        tools[name] = {"ready": version is not None, "version": version}
    ocr_path = media_tools.resolve_media_tool(media_tools.TESSERACT, settings)
    ocr = media_tools.inspect_ocr(ocr_path, settings.knowledge_ocr_languages)
    ocr_check = tools[media_tools.TESSERACT]
    ocr_check.update(available_languages=list(ocr.available_languages), active_languages=ocr.language)
    ocr_check["ready"] = ocr_check["ready"] and ocr.language is not None
    log_ocr = logger.info if ocr.language == settings.knowledge_ocr_languages else logger.warning
    log_ocr("OCR 语言自检 | path=%s | tessdata=%s | available=%s | requested=%s | active=%s",
            ocr.path, ocr.tessdata, ocr.available_languages, settings.knowledge_ocr_languages, ocr.language)
    asr = check_asr(settings)
    ready = all(tool["ready"] for tool in tools.values()) and asr["ready"]
    return MediaHealth(ready, {"status": "ok" if ready else "degraded", "tools": tools, "asr": asr})
