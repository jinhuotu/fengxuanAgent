"""把视频音轨和画面文字合并为带时间轴的知识库切片。"""
from collections.abc import Generator, Iterable
from contextlib import closing
from dataclasses import dataclass, replace
from functools import lru_cache
import json
from math import isfinite
from os import getpid
from pathlib import Path
from subprocess import DEVNULL, CalledProcessError
from tempfile import NamedTemporaryFile
from time import perf_counter
from typing import TYPE_CHECKING
import wave

from anyio import CapacityLimiter, fail_after, run_process, to_process
import numpy
from numpy.typing import NDArray

from app.core.config import Settings, get_settings
from app.core.errors import (
    KnowledgeMediaUnavailableError, KnowledgeUploadContentError, KnowledgeUploadParseError,
    KnowledgeUploadTimeoutError, KnowledgeVideoQueueTimeoutError,
)
from app.core.knowledge import DOCUMENT_CONTENT_LENGTH
from app.core.logging import get_logger
from app.core.media_tools import (
    FFMPEG, FFPROBE, asr_model_ready, find_asr_model, log_missing_tool, project_path, resolve_media_tool,
)
from app.rag.chunking import ChunkDraft
from app.services.knowledge_channel_common import DRAFT_JOINER, make_draft
from app.services.knowledge_video_screen import VideoScreenText, read_video_screen_text
from app.services.knowledge_video_timeline import TimedText, merge_video_text

if TYPE_CHECKING:
    from faster_whisper import WhisperModel

__all__ = ["parse_video"]

VIDEO_DEMUXERS = {".mp4": "mov", ".webm": "matroska"}
AUDIO_TEMP_PREFIX = "fengxuan-video-audio-"
AUDIO_SUFFIX = ".wav"
AUDIO_SAMPLE_RATE = 16000
AUDIO_CHANNEL_COUNT = 1
AUDIO_SAMPLE_BYTES = 2
AUDIO_PCM_CODEC = "pcm_s16le"
AUDIO_PCM_TYPE = "<i2"
AUDIO_PCM_SCALE = 32768
AUDIO_WINDOW_SECONDS = 300
FIRST_AUDIO_STREAM = "0:a:0"
MEDIA_INPUT_OPTIONS = ("-v", "error", "-protocol_whitelist", "file")
MEDIA_METADATA_FIELDS = "format=duration,start_time:stream=codec_type,start_time"
VIDEO_HEADING = "第{}段（{}–{}）"
SECONDS_PER_MINUTE = 60
MILLISECONDS_PER_SECOND = 1000
ASR_DEVICE = "cpu"
ASR_COMPUTE_TYPE = "int8"
ASR_WORKERS = 1
VIDEO_PROBE_FAILED_MESSAGE = "视频无法读取，请检查文件格式和完整性"
VIDEO_NO_AUDIO_MESSAGE = "视频没有音轨，无法转写"
VIDEO_EXTRACT_FAILED_MESSAGE = "视频音轨提取失败，请检查文件是否损坏"
VIDEO_MODEL_UNAVAILABLE_MESSAGE = "服务器语音转写模型未就绪，请运行媒体准备脚本并查看探测日志"
VIDEO_TRANSCRIBE_FAILED_MESSAGE = "视频语音转写失败，请检查音轨是否完整"
VIDEO_PARSE_TIMEOUT_MESSAGE = "视频解析超时，请缩短或拆分视频后重试"
VIDEO_EMPTY_MESSAGE = "视频未转写到文字，请检查音轨中的语音"
VIDEO_CONTENT_LIMIT_MESSAGE = f"视频转写正文不能超过 {DOCUMENT_CONTENT_LENGTH} 字，请拆分后上传"
MEDIA_TOOL_MISSING_MESSAGE = "服务器的 {} 未就绪，请运行媒体准备脚本并查看探测日志"
logger = get_logger(__name__)

# 新手注意：限流器像单人工作台，每个服务进程共用一份模型，避免同时加载多份权重。
asr_limiter = CapacityLimiter(ASR_WORKERS)


@dataclass(frozen=True)
class VideoTranscription:
    """可从工作进程返回的字幕和分段计时。"""

    subtitles: list[TimedText]
    load_ms: float
    transcribe_ms: float
    worker_pid: int


# 新手注意：容器的时间轴像总尺，晚几秒开始的轨道也要用同一把尺标时间。
@dataclass(frozen=True)
class VideoTiming:
    """容器时长及音轨、画面各自在容器时间轴的起点。"""

    duration: float | None
    audio_offset: float
    video_offset: float


# 做什么：取得视频处理必须使用的绝对工具路径
# 入参：工具名称
# 返回：绝对路径字符串；缺失时记录候选位置并抛 503
def require_video_tool(name: str) -> str:
    settings = get_settings()
    path = resolve_media_tool(name, settings)
    if path is None:
        log_missing_tool(name, settings)
        raise KnowledgeMediaUnavailableError(MEDIA_TOOL_MISSING_MESSAGE.format(name))
    return str(path)


# 做什么：执行媒体工具并等待子进程退出，取消时由 AnyIO 终止子进程
# 入参：固定参数列表和该工具失败时的公开文案
# 返回：工具输出；缺少可执行文件或处理失败时抛解析错误
async def run_media_command(command: list[str], failure_message: str) -> bytes:
    try:
        result = await run_process(command, stdin=DEVNULL, stderr=DEVNULL)
    except OSError as error:
        tool = Path(command[0])
        logger.warning("媒体工具启动失败 | tool=%s | path=%s | error_type=%s", tool.stem, tool, type(error).__name__)
        raise KnowledgeMediaUnavailableError(MEDIA_TOOL_MISSING_MESSAGE.format(tool.stem)) from error
    except CalledProcessError as error:
        raise KnowledgeUploadParseError(failure_message) from error
    return result.stdout


# 做什么：解析 ffprobe 的秒数，缺值或非有限值按未知处理
# 入参：探测到的可选秒数
# 返回：有效秒数或 None；格式不合法由探测入口报告
def parse_media_seconds(value: str | None) -> float | None:
    if value in (None, "N/A"):
        return None
    seconds = float(value)
    return seconds if isfinite(seconds) else None


# 做什么：把音轨和画面各自的局部时间换到同一容器时间轴
# 入参：容器元信息、音轨和画面的起始秒数
# 返回：容器时长与从容器开始计算的两条轨道偏移
def make_video_timing(metadata: dict, audio_start: float | None, video_start: float | None) -> VideoTiming:
    origin = parse_media_seconds(metadata.get("start_time"))
    if origin is None:
        starts = [start for start in (audio_start, video_start) if start is not None]
        origin = min(starts, default=0.0)
    duration = parse_media_seconds(metadata.get("duration"))
    audio_offset = 0.0 if audio_start is None else max(0.0, audio_start - origin)
    video_offset = 0.0 if video_start is None else max(0.0, video_start - origin)
    return VideoTiming(duration, audio_offset, video_offset)


# 做什么：记录各轨道类型的第一个起始时间，与后续 FFmpeg 选轨一致
# 入参：ffprobe 返回的轨道列表
# 返回：类型到起点的映射；字段错误交给探测入口报告
def first_track_starts(streams: list[dict]) -> dict[str, float | None]:
    starts = {}
    for stream in streams:
        stream_type = stream["codec_type"]
        if stream_type not in starts:
            starts[stream_type] = parse_media_seconds(stream.get("start_time"))
    return starts


# 做什么：用 ffprobe 读取视频的时长、轨道类型和轨道起点
# 入参：本地上传路径和按后缀选择的容器解析器
# 返回：可选时长和两条轨道的偏移；无音轨或容器损坏时抛业务错误
async def probe_video(path: str, demuxer: str) -> VideoTiming:
    command = [
        require_video_tool(FFPROBE), *MEDIA_INPUT_OPTIONS, "-f", demuxer,
        "-show_entries", MEDIA_METADATA_FIELDS, "-of", "json", path,
    ]
    output = await run_media_command(command, VIDEO_PROBE_FAILED_MESSAGE)
    try:
        metadata = json.loads(output)
        starts = first_track_starts(metadata["streams"])
        timing = make_video_timing(metadata.get("format", {}), starts.get("audio"), starts.get("video"))
    except (KeyError, ValueError, TypeError) as error:
        raise KnowledgeUploadParseError(VIDEO_PROBE_FAILED_MESSAGE) from error
    if "audio" not in starts:
        raise KnowledgeUploadContentError(VIDEO_NO_AUDIO_MESSAGE)
    if "video" not in starts:
        raise KnowledgeUploadParseError(VIDEO_PROBE_FAILED_MESSAGE)
    return timing


# 做什么：用 ffmpeg 抽取第一条音轨并转换为单声道 WAV
# 入参：视频路径、容器解析器名称和 WAV 输出路径
# 返回：无；工具不可用或音轨损坏时抛解析错误
async def extract_video_audio(path: str, demuxer: str, audio_path: str) -> None:
    command = [
        require_video_tool(FFMPEG), *MEDIA_INPUT_OPTIONS, "-nostdin", "-y", "-f", demuxer, "-i", path,
        "-map", FIRST_AUDIO_STREAM, "-vn", "-c:a", AUDIO_PCM_CODEC,
        "-ac", str(AUDIO_CHANNEL_COUNT), "-ar", str(AUDIO_SAMPLE_RATE), audio_path,
    ]
    await run_media_command(command, VIDEO_EXTRACT_FAILED_MESSAGE)


# 做什么：从本机缓存加载并复用已准备的语音模型
# 入参：模型名称或本机路径及模型缓存目录
# 返回：可执行转写的模型；依赖缺失或权重未准备好时抛解析错误
@lru_cache(maxsize=ASR_WORKERS)
def load_video_model(model_name: str, cache_dir: str) -> "WhisperModel":
    try:
        from faster_whisper import WhisperModel

        model_path = find_asr_model(model_name, Path(cache_dir))
        # 缺少 tokenizer 时模型库会退回联网加载，上传路径只使用准备齐全的本机权重。
        if not asr_model_ready(model_path):
            raise KnowledgeMediaUnavailableError(VIDEO_MODEL_UNAVAILABLE_MESSAGE)
        return WhisperModel(
            str(model_path), device=ASR_DEVICE, compute_type=ASR_COMPUTE_TYPE, local_files_only=True,
        )
    except (ImportError, OSError, RuntimeError, TypeError, ValueError) as error:
        raise KnowledgeMediaUnavailableError(VIDEO_MODEL_UNAVAILABLE_MESSAGE) from error


# 做什么：把字幕的秒数显示成可定位的时间点
# 入参：非负的时间戳，单位为秒
# 返回：分钟和秒钟，超出一小时仍保留总分钟数
def format_video_time(seconds: float) -> str:
    minutes, remaining_seconds = divmod(int(max(0, seconds)), SECONDS_PER_MINUTE)
    return f"{minutes:02d}:{remaining_seconds:02d}"


# 做什么：为一段字幕制作带时间范围的切片
# 入参：非空字幕的序号、开始及结束秒数和字幕文字
# 返回：可入库切片，长字幕切出的每一块沿用时间范围
def make_video_drafts(number: int, start: float, end: float, text: str) -> list[ChunkDraft]:
    heading = VIDEO_HEADING.format(number, format_video_time(start), format_video_time(end))
    drafts = make_draft(heading, text)
    return [replace(draft, heading_path=heading) for draft in drafts]


# 做什么：逐段读取已经规范化的 PCM 音轨，将整数样本缩放到模型所需范围
# 入参：FFmpeg 生成的单声道 WAV 路径
# 返回：每段音频的全局起点和浮点样本；文件或格式不符时抛异常
def iter_pcm_windows(audio_path: str) -> Generator[tuple[float, NDArray[numpy.float32]], None, None]:
    # 新手注意：PCM 像按固定频率记下声音高度，逐窗读取时内存只装得下一段音频。
    frames_per_window = AUDIO_WINDOW_SECONDS * AUDIO_SAMPLE_RATE
    with wave.open(audio_path, "rb") as audio:
        audio_format = (audio.getframerate(), audio.getnchannels(), audio.getsampwidth())
        if audio_format != (AUDIO_SAMPLE_RATE, AUDIO_CHANNEL_COUNT, AUDIO_SAMPLE_BYTES):
            raise KnowledgeUploadParseError(VIDEO_TRANSCRIBE_FAILED_MESSAGE)
        while frame_bytes := audio.readframes(frames_per_window):
            frames = numpy.frombuffer(frame_bytes, dtype=AUDIO_PCM_TYPE)
            start_frame = audio.tell() - len(frames)
            waveform = frames.astype(numpy.float32)
            waveform /= AUDIO_PCM_SCALE
            yield start_frame / AUDIO_SAMPLE_RATE, waveform


# 做什么：用模型读取每个音频窗口，并把窗口内时间换算到视频时间轴
# 入参：本机语音模型与 WAV 路径
# 返回：从片头计时的字幕片段；错误交由转写入口统一处理
def iter_subtitles(model: "WhisperModel", audio_path: str) -> Generator[tuple[float, float, str], None, None]:
    with closing(iter_pcm_windows(audio_path)) as windows:
        for offset, waveform in windows:
            segments, _information = model.transcribe(waveform)
            yield from ((offset + segment.start, offset + segment.end, segment.text) for segment in segments)


# 做什么：按合流时间窗分块并限制最终拼接的正文长度
# 入参：已经按时间排序的语音及画面正文
# 返回：带时间轴的切片；无正文或正文超限时抛业务错误
def collect_video_drafts(timeline: list[TimedText]) -> list[ChunkDraft]:
    drafts: list[ChunkDraft] = []
    joined_length = -len(DRAFT_JOINER)
    for number, (start, end, text) in enumerate(timeline, start=1):
        pieces = make_video_drafts(number, start, end, text)
        joined_length += sum(len(piece.content) + len(DRAFT_JOINER) for piece in pieces)
        if joined_length > DOCUMENT_CONTENT_LENGTH:
            raise KnowledgeUploadContentError(VIDEO_CONTENT_LIMIT_MESSAGE)
        drafts.extend(pieces)
    if not drafts:
        raise KnowledgeUploadContentError(VIDEO_EMPTY_MESSAGE)
    return drafts


# 做什么：保留字幕的起止时间，先限制传回进程外的原始文本长度
# 入参：逐条原始字幕和容器时长
# 返回：去掉空字幕的列表，过长时提前中止模型
def collect_subtitles(subtitles: Iterable[TimedText], duration: float | None) -> list[TimedText]:
    timeline: list[TimedText] = []
    text_length = 0
    for start, end, text in subtitles:
        text = text.strip()
        if not text:
            continue
        text_length += len(text)
        if text_length > DOCUMENT_CONTENT_LENGTH:
            raise KnowledgeUploadContentError(VIDEO_CONTENT_LIMIT_MESSAGE)
        end = end if duration is None else min(end, max(start, duration))
        timeline.append((start, end, text))
    return timeline


# 做什么：加载本地模型，运行逐窗转写并处理音轨异常
# 入参：WAV 路径、可选视频时长以及模型位置
# 返回：字幕时间轴及工作进程耗时；模型与转写错误各带明确文案
def transcribe_audio(audio_path: str, duration: float | None, model_name: str, cache_dir: str) -> VideoTranscription:
    started_at = perf_counter()
    model = load_video_model(model_name, cache_dir)
    loaded_at = perf_counter()
    try:
        with closing(iter_subtitles(model, audio_path)) as subtitles:
            timeline = collect_subtitles(subtitles, duration)
    except (EOFError, OSError, RuntimeError, TypeError, ValueError, wave.Error) as error:
        raise KnowledgeUploadParseError(VIDEO_TRANSCRIBE_FAILED_MESSAGE) from error
    return VideoTranscription(timeline, (loaded_at - started_at) * MILLISECONDS_PER_SECOND,
                              (perf_counter() - loaded_at) * MILLISECONDS_PER_SECOND, getpid())


# 做什么：探测视频并识别画面，再抽音轨交给可终止的转写进程
# 入参：视频原件临时路径、后缀和转写配置
# 返回：字幕、画面及各阶段计时；退出时清理音轨，帧字节只留在内存
async def parse_video_in_worker(path: str, suffix: str, settings: Settings) -> tuple[VideoTranscription, VideoScreenText]:
    demuxer = VIDEO_DEMUXERS[suffix]
    timing = await probe_video(path, demuxer)
    screen_duration = None if timing.duration is None else timing.duration - timing.video_offset
    screen = await read_video_screen_text(require_video_tool(FFMPEG), path, demuxer, screen_duration, timing.video_offset)
    model_name = settings.knowledge_asr_model
    if settings.knowledge_asr_model_dir:
        model_name = str(project_path(settings.knowledge_asr_model_dir))
    cache_dir = str(project_path(settings.knowledge_asr_cache_dir))
    # 新手注意：把解码交给子进程，超时像关掉播放器，等它退出再删除打开过的文件。
    with NamedTemporaryFile(prefix=AUDIO_TEMP_PREFIX, suffix=AUDIO_SUFFIX, delete=False) as audio_file:
        audio_path = audio_file.name
    try:
        await extract_video_audio(path, demuxer, audio_path)
        transcription = await to_process.run_sync(
            transcribe_audio, audio_path, timing.duration, model_name, cache_dir,
            cancellable=True, limiter=None,
        )
    finally:
        Path(audio_path).unlink()
    return align_transcription(transcription, timing), screen


# 做什么：把 WAV 内的局部字幕时间移到容器时间轴，供画面合流
# 入参：工作进程字幕及已探测到的音轨偏移
# 返回：使用容器时钟的转写结果
def align_transcription(transcription: VideoTranscription, timing: VideoTiming) -> VideoTranscription:
    subtitles = []
    for start, end, text in transcription.subtitles:
        start += timing.audio_offset
        end += timing.audio_offset
        if timing.duration is not None:
            end = min(end, max(start, timing.duration))
        subtitles.append((start, end, text))
    return replace(transcription, subtitles=subtitles)


# 做什么：汇总音频和画面阶段耗时，交代失败或无文字的帧
# 入参：排队时间、语音结果和画面结果
# 返回：无；只记录计数，不记录识别出的文字
def log_video_completion(queued_ms: float, transcription: VideoTranscription, screen: VideoScreenText) -> None:
    if screen.skipped_frames:
        logger.warning("视频画面 OCR 跳过失败帧 | skipped_frames=%s | frame_count=%s",
                       screen.skipped_frames, screen.frame_count)
    if not screen.frames:
        logger.info("未识别到画面文字 | frame_count=%s | skipped_frames=%s", screen.frame_count, screen.skipped_frames)
    logger.info("视频转写完成 | queued_ms=%.1f | load_ms=%.3f | transcribe_ms=%.1f | screen_text_ms=%.1f | "
                "scene_count=%s | frame_count=%s | ocr_text_frames=%s | skipped_frames=%s | app_pid=%s | worker_pid=%s",
                queued_ms, transcription.load_ms, transcription.transcribe_ms, screen.screen_text_ms,
                screen.scene_count, screen.frame_count, len(screen.frames), screen.skipped_frames,
                getpid(), transcription.worker_pid)


# 做什么：在独立时间内排队，获得名额后再开始执行时钟
# 入参：已接收并探测格式的视频原件与后缀
# 返回：字幕切片；排队超时和执行超时分别报告
async def parse_video(path: str, suffix: str) -> list[ChunkDraft]:
    settings = get_settings()
    queued_at = perf_counter()
    # 新手注意：就像先在窗口取号，轮到自己后才开始算办理时间。
    try:
        with fail_after(settings.document_video_queue_timeout_seconds):
            await asr_limiter.acquire()
    except TimeoutError as error:
        wait_ms = (perf_counter() - queued_at) * MILLISECONDS_PER_SECOND
        logger.warning("视频转写排队超时 | queued_ms=%.1f", wait_ms)
        raise KnowledgeVideoQueueTimeoutError() from error

    queued_ms = (perf_counter() - queued_at) * MILLISECONDS_PER_SECOND
    try:
        with fail_after(settings.document_video_parse_timeout_seconds):
            transcription, screen = await parse_video_in_worker(path, suffix, settings)
            log_video_completion(queued_ms, transcription, screen)
            timeline = merge_video_text(transcription.subtitles, screen.frames)
            return collect_video_drafts(timeline)
    except TimeoutError as error:
        logger.warning("视频解析超时 | queued_ms=%.1f", queued_ms)
        raise KnowledgeUploadTimeoutError(VIDEO_PARSE_TIMEOUT_MESSAGE) from error
    finally:
        asr_limiter.release()
