"""解析本机媒体工具的绝对路径，并做有时限的离线探测。"""
from dataclasses import dataclass
from functools import lru_cache
import os
from pathlib import Path
from shutil import which
from subprocess import DEVNULL, SubprocessError, run

from app.core.config import Settings
from app.core.logging import get_logger

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MEDIA_CACHE = PROJECT_ROOT / ".cache" / "media-smoke-tools"
MANAGED_TESSDATA = MEDIA_CACHE / "tessdata"
PORTABLE_TESSERACT = MEDIA_CACHE / "tesseract-portable"
FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"
TESSERACT = "tesseract"
TESSDATA_OPTION = "--tessdata-dir"
ENGLISH = "eng"
SIMPLIFIED_CHINESE = "chi_sim"
MEDIA_PROBE_TIMEOUT_SECONDS = 3
ASR_TOKENIZER_FILENAME = "tokenizer.json"
ASR_WEIGHTS_FILENAME = "model.bin"
logger = get_logger(__name__)


@dataclass(frozen=True)
class OcrTool:
    """OCR 进程入口、训练数据位置和实际可用语言。"""

    path: Path | None
    tessdata: Path | None
    available_languages: tuple[str, ...]
    language: str | None


# 做什么：统一展开路径，所有相对路径都相对于项目根
# 入参：配置或缓存中的路径
# 返回：绝对路径；无效路径由调用方给出缺失状态
def project_path(path: str | Path) -> Path:
    return (PROJECT_ROOT / Path(path).expanduser()).resolve()


# 做什么：按优先级列出配置和项目缓存中的候选位置
# 入参：工具名和应用配置
# 返回：候选路径，PATH 在这些候选之后检查
def media_candidates(name: str, settings: Settings) -> list[Path]:
    filename = f"{name}.exe" if os.name == "nt" else name
    candidates: list[Path] = []
    if name in (FFMPEG, FFPROBE) and settings.knowledge_ffmpeg_dir:
        candidates.append(project_path(settings.knowledge_ffmpeg_dir) / filename)
    if name == TESSERACT and settings.knowledge_tesseract_path:
        candidates.append(project_path(settings.knowledge_tesseract_path))
    for directory in sorted(MEDIA_CACHE.glob("*/bin")):
        candidates.append(directory / filename)
    if name == TESSERACT:
        candidates.append(PORTABLE_TESSERACT / "Library" / "bin" / filename)
    return candidates


# 做什么：按配置、项目缓存、PATH 的顺序选可执行文件
# 入参：工具名与应用配置
# 返回：现有工具的绝对路径；没有匹配项时返回 None
def resolve_media_tool(name: str, settings: Settings) -> Path | None:
    for candidate in media_candidates(name, settings):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.resolve()
    path_from_system = which(name)
    return Path(path_from_system).resolve() if path_from_system else None


# 做什么：记录引擎的候选位置，供运维定位缺失工具
# 入参：工具名与应用配置
# 返回：无；只记本模块使用的候选目录和 PATH 来源
def log_missing_tool(name: str, settings: Settings) -> None:
    logger.warning("媒体工具不可用 | tool=%s | candidates=%s | fallback=PATH", name, media_candidates(name, settings))


# 做什么：执行短时版本或语言查询，输出不完整也仅报告该项未就绪
# 入参：可执行文件的绝对路径和固定探测参数
# 返回：输出行；执行失败、超时或缺失时返回空列表并记录异常类型
def probe_tool(path: Path | None, arguments: list[str]) -> list[str]:
    if path is None:
        return []
    try:
        result = run([str(path), *arguments], stdin=DEVNULL, capture_output=True, check=True,
                     timeout=MEDIA_PROBE_TIMEOUT_SECONDS, encoding="utf-8", errors="replace")
    except (OSError, SubprocessError) as error:
        logger.warning("媒体工具探测失败 | path=%s | error_type=%s", path, type(error).__name__)
        return []
    return result.stdout.splitlines()


# 做什么：读取指定 Tesseract 与训练数据位置下实际可用的语言
# 入参：Tesseract 可执行文件及可选的训练数据目录
# 返回：语言代号元组；工具未就绪时返回空元组
def list_ocr_languages(path: Path, tessdata: Path | None) -> tuple[str, ...]:
    arguments = ["--list-langs"]
    if tessdata is not None:
        arguments = [TESSDATA_OPTION, str(tessdata), *arguments]
    return tuple(probe_tool(path, arguments)[1:])


# 做什么：从实际语言包选择配置的语言组合或英文降级
# 入参：Tesseract 路径、可选训练数据目录、配置的语言组合
# 返回：探测结果；配置语言不可用且无法降级时 language 为 None
def inspect_ocr_source(path: Path, tessdata: Path | None, requested: str) -> OcrTool:
    available = list_ocr_languages(path, tessdata)
    requested_languages = requested.split("+")
    if set(requested_languages).issubset(available):
        return OcrTool(path, tessdata, available, requested)
    if SIMPLIFIED_CHINESE in requested_languages and SIMPLIFIED_CHINESE not in available and ENGLISH in available:
        return OcrTool(path, tessdata, available, ENGLISH)
    return OcrTool(path, tessdata, available, None)


# 做什么：按应用启动时的引擎和训练数据探测 OCR，复用语言结果
# 入参：已解析的绝对路径和配置的语言组合
# 返回：首选完整匹配，其次可用英文，均不可用时标记缺失
@lru_cache(maxsize=4)
def inspect_ocr(path: Path | None, requested: str) -> OcrTool:
    if path is None:
        return OcrTool(None, None, (), None)
    native_tessdata = None
    if path.is_relative_to(PORTABLE_TESSERACT):
        native_tessdata = PORTABLE_TESSERACT / "share" / "tessdata"
    native = inspect_ocr_source(path, native_tessdata, requested)
    if native.language == requested or not MANAGED_TESSDATA.is_dir():
        return native
    managed = inspect_ocr_source(path, MANAGED_TESSDATA, requested)
    if managed.language == requested or native.language is None:
        return managed
    return native


# 做什么：为 faster-whisper 离线定位本机模型快照
# 入参：本机目录或模型名、已经解析的缓存绝对路径和可选显式目录
# 返回：候选模型目录；缓存、依赖或快照缺失时返回 None
def find_asr_model(model_name: str, cache_dir: Path, model_dir: str | None = None) -> Path | None:
    if model_dir:
        return project_path(model_dir)
    local_directory = project_path(model_name)
    if local_directory.is_dir() or Path(model_name).is_absolute():
        return local_directory
    if not cache_dir.is_dir():
        return None
    try:
        from faster_whisper.utils import download_model

        return Path(download_model(model_name, cache_dir=str(cache_dir), local_files_only=True)).resolve()
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        logger.debug("本地转写模型不可用 | cache=%s | error_type=%s", cache_dir, type(error).__name__)
        return None


# 做什么：核对模型的本地 tokenizer 和核心权重，防止上传时触发下载
# 入参：候选快照目录，或未找到时的 None
# 返回：两个文件均存在时为 True，否则为 False
def asr_model_ready(path: Path | None) -> bool:
    return path is not None and (path / ASR_TOKENIZER_FILENAME).is_file() and (path / ASR_WEIGHTS_FILENAME).is_file()
