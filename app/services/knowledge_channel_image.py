"""用本地 OCR 读取图片文字，并以原有段落组织切片。"""
from io import BytesIO
import re
from subprocess import CalledProcessError, TimeoutExpired, run

from PIL import Image

from app.core.config import get_settings
from app.core.errors import (
    KnowledgeMediaUnavailableError, KnowledgeUploadContentError, KnowledgeUploadParseError, KnowledgeUploadTimeoutError,
)
from app.core.media_tools import (
    SIMPLIFIED_CHINESE, TESSDATA_OPTION, TESSERACT, OcrTool, inspect_ocr, log_missing_tool, resolve_media_tool,
)
from app.rag.chunking import ChunkDraft
from app.services.knowledge_channel_common import make_draft

__all__ = ["parse_image", "recognize_text"]

IMAGE_HEADING = "第{}段"
BLANK_LINE = re.compile(r"\n[^\S\n]*\n")
IMAGE_INVALID_MESSAGE = "图片无法解码，请检查文件是否损坏"
OCR_ENGINE_MISSING_MESSAGE = "服务器 OCR 引擎或语言包未就绪，请运行媒体准备脚本并查看探测日志"
OCR_FAILED_MESSAGE = "图片 OCR 失败，请检查图片是否清晰、完整"
OCR_TIMEOUT_MESSAGE = "图片文字识别超时，请裁剪或缩小图片后重试"
OCR_EMPTY_MESSAGE = "图片未识别到文字，请换更清晰的图片"
OCR_INPUT = "stdin"
OCR_OUTPUT = "stdout"
OCR_LANGUAGE_OPTION = "-l"


# 做什么：通过 Pillow 完整解码图片，确认正文像素可读
# 入参：上传图片的原始字节
# 返回：无；无效图片或解码体积过大时抛错误
def validate_image(image_bytes: bytes) -> None:
    with Image.open(BytesIO(image_bytes)) as image:
        if Image.MAX_IMAGE_PIXELS is not None and image.width * image.height > Image.MAX_IMAGE_PIXELS:
            raise KnowledgeUploadParseError(IMAGE_INVALID_MESSAGE)
        image.load()


# 做什么：核对 OCR 可执行文件和调用者要求的语言包
# 入参：是否强制要求简体中文语言包
# 返回：可用引擎；程序或所需语言包缺失时抛 503
def require_ocr_tool(require_chinese: bool = False) -> OcrTool:
    settings = get_settings()
    path = resolve_media_tool(TESSERACT, settings)
    ocr = inspect_ocr(path, settings.knowledge_ocr_languages)
    missing_chinese = require_chinese and SIMPLIFIED_CHINESE not in ocr.available_languages
    if ocr.path is None or ocr.language is None or missing_chinese:
        log_missing_tool(TESSERACT, settings)
        raise KnowledgeMediaUnavailableError(OCR_ENGINE_MISSING_MESSAGE)
    return ocr


# 做什么：用 Tesseract 识别图片并在超时后终止、回收子进程
# 入参：图片字节、可选子进程时限、是否要求简体中文包
# 返回：OCR 文字；程序缺失、超时或识别失败时抛对应错误
def recognize_text(image_bytes: bytes, timeout_seconds: float | None = None, *, require_chinese: bool = False) -> str:
    settings = get_settings()
    ocr = require_ocr_tool(require_chinese)
    if timeout_seconds is None:
        timeout_seconds = settings.document_image_ocr_timeout_seconds
    # 新手注意：OCR 像把照片上的字抄进笔记本，原有行与空行用于保留段落。
    command = [str(ocr.path), OCR_INPUT, OCR_OUTPUT, OCR_LANGUAGE_OPTION, ocr.language]
    if ocr.tessdata:
        command.extend([TESSDATA_OPTION, str(ocr.tessdata)])
    try:
        # subprocess.run 在报告 TimeoutExpired 前终止并等待子进程退出。
        result = run(command, input=image_bytes, capture_output=True, check=True, timeout=timeout_seconds)
    except OSError as error:
        log_missing_tool(TESSERACT, settings)
        raise KnowledgeMediaUnavailableError(OCR_ENGINE_MISSING_MESSAGE) from error
    except TimeoutExpired as error:
        raise KnowledgeUploadTimeoutError(OCR_TIMEOUT_MESSAGE) from error
    except CalledProcessError as error:
        raise KnowledgeUploadParseError(OCR_FAILED_MESSAGE) from error
    return result.stdout.decode("utf-8")


# 做什么：把 OCR 文字按空行划分段落，再沿用通用切块规则
# 入参：图片字节和由文件探测确认的后缀
# 返回：切片列表；识别不到文字时抛正文错误
def parse_image(file_bytes: bytes, suffix: str) -> list[ChunkDraft]:
    try:
        validate_image(file_bytes)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as error:
        raise KnowledgeUploadParseError(IMAGE_INVALID_MESSAGE) from error
    recognized_text = recognize_text(file_bytes)
    normalized_text = "\n".join(recognized_text.splitlines())
    paragraphs = [paragraph.strip() for paragraph in BLANK_LINE.split(normalized_text) if paragraph.strip()]
    if not paragraphs:
        raise KnowledgeUploadContentError(OCR_EMPTY_MESSAGE)
    drafts = []
    for index, paragraph in enumerate(paragraphs, start=1):
        drafts.extend(make_draft(IMAGE_HEADING.format(index), paragraph))
    return drafts
