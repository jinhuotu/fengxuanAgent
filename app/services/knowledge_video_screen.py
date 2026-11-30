"""用场景边界选帧，并复用图片 OCR 处理视频画面。"""
from dataclasses import dataclass
from functools import partial
from math import ceil, isfinite
import re
from subprocess import DEVNULL, CalledProcessError, CompletedProcess
from time import perf_counter

from anyio import run_process, to_thread

from app.core.errors import KnowledgeMediaUnavailableError, KnowledgeUploadParseError
from app.core.knowledge import (
    DOCUMENT_VIDEO_FRAME_MAX_EDGE, DOCUMENT_VIDEO_FRAME_OCR_TIMEOUT_SECONDS, DOCUMENT_VIDEO_FRAMES_PER_SCENE,
    DOCUMENT_VIDEO_OCR_MAX_FRAMES, DOCUMENT_VIDEO_SCENE_THRESHOLD, DOCUMENT_VIDEO_SCREEN_TEXT_MAX_CHARS,
    DOCUMENT_VIDEO_STATIC_FRAME_INTERVAL_SECONDS,
)
from app.core.logging import get_logger
from app.services import knowledge_channel_image
from app.services.knowledge_video_timeline import FrameSample, ScreenFrame

SCENE_TIMESTAMP = re.compile(rb"\bpts_time:\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)")
PROGRESS_DURATION = re.compile(rb"^out_time_us=(\d+)\r?$", re.MULTILINE)
MICROSECONDS_PER_SECOND = 1_000_000
MILLISECONDS_PER_SECOND = 1000
FIRST_VIDEO_STREAM = "0:v:0"
MEDIA_INPUT_OPTIONS = ("-nostdin", "-protocol_whitelist", "file")
SCENE_FAILED_MESSAGE = "视频画面切分失败，请检查文件是否损坏"
FRAME_FAILED_MESSAGE = "视频画面抽帧失败，请检查文件是否损坏"
logger = get_logger(__name__)
Scene = tuple[float, float]


@dataclass(frozen=True)
class VideoScreenText:
    """视频画面 OCR 的非空结果、计数和耗时。"""

    frames: list[ScreenFrame]
    scene_count: int = 0
    frame_count: int = 0
    skipped_frames: int = 0
    screen_text_ms: float = 0


# 做什么：执行可取消的 FFmpeg 调用，区分场景探测与抽帧失败
# 入参：含绝对可执行路径的参数列表、本阶段的公开错误文案
# 返回：FFmpeg 输出；命令执行失败时抛解析错误
async def run_screen_command(command: list[str], failure_message: str) -> CompletedProcess[bytes]:
    try:
        return await run_process(command, stdin=DEVNULL)
    except (CalledProcessError, OSError) as error:
        logger.debug("视频画面处理失败 | error_type=%s", type(error).__name__)
        raise KnowledgeUploadParseError(failure_message) from error


# 做什么：把 showinfo 的转场时间还原成首尾相接的场景区间
# 入参：FFmpeg 标准错误字节、归零后的正视频时长
# 返回：去重并按时间排序的场景；没有转场时返回一个场景
def parse_scenes(output: bytes, duration: float) -> list[Scene]:
    times = (float(match.group(1)) for match in SCENE_TIMESTAMP.finditer(output))
    cuts = {timestamp for timestamp in times if 0 < timestamp < duration}
    boundaries = [0.0, *sorted(cuts), duration]
    return list(zip(boundaries, boundaries[1:]))


# 做什么：从解码进度得到真实视频时长，兼容未声明时长的 WebM
# 入参：FFmpeg 进度输出和 ffprobe 可选容器时长
# 返回：正的有限秒数；没有可用时长时抛画面切分错误
def decoded_duration(progress: bytes, container_duration: float | None) -> float:
    times = PROGRESS_DURATION.findall(progress)
    if times and int(times[-1]) > 0:
        return int(times[-1]) / MICROSECONDS_PER_SECOND
    if container_duration is not None and isfinite(container_duration) and container_duration > 0:
        return container_duration
    raise KnowledgeUploadParseError(SCENE_FAILED_MESSAGE)


# 做什么：扫描一次视频，用 showinfo 记录转场，同时记录完整视频进度
# 入参：FFmpeg 绝对路径、上传文件路径、容器类型和可用的容器时长
# 返回：场景列表和实际采样时长；失败时抛画面切分错误
async def detect_scenes(ffmpeg: str, path: str, demuxer: str, duration: float | None) -> tuple[list[Scene], float]:
    # 新手注意：画面像分到两台监视器，一台记转场，另一台走完整段来读时长。
    scene_filter = (
        "setpts=PTS-STARTPTS,split[video][detect];"
        f"[detect]select='gt(scene,{DOCUMENT_VIDEO_SCENE_THRESHOLD})',showinfo=checksum=0,nullsink;[video]null"
    )
    command = [
        ffmpeg, "-hide_banner", "-v", "info", "-nostats", "-progress", "pipe:1", *MEDIA_INPUT_OPTIONS,
        "-f", demuxer, "-i", path, "-map", FIRST_VIDEO_STREAM, "-an", "-sn", "-dn",
        "-vf", scene_filter, "-fps_mode", "passthrough", "-f", "null", "-",
    ]
    result = await run_screen_command(command, SCENE_FAILED_MESSAGE)
    video_duration = decoded_duration(result.stdout, duration)
    return parse_scenes(result.stderr, video_duration), video_duration


# 做什么：按均匀位置抽样，超限时保留首尾
# 入参：全部位置数和最多允许的位置数
# 返回：升序采样下标
def sample_indexes(count: int, limit: int) -> range | list[int]:
    if count <= limit:
        return range(count)
    if limit == 1:
        return [count // 2]
    return [index * (count - 1) // (limit - 1) for index in range(limit)]


# 做什么：场景不足时以固定间隔采样，短视频分成两个采样区间
# 入参：整条视频时长
# 返回：未超过帧数上限的采样区间
def static_scenes(duration: float) -> list[Scene]:
    interval = DOCUMENT_VIDEO_STATIC_FRAME_INTERVAL_SECONDS
    count = ceil(duration / interval)
    if count <= 1:
        midpoint = duration / 2
        return [(0.0, midpoint), (midpoint, duration)]
    indexes = sample_indexes(count, DOCUMENT_VIDEO_OCR_MAX_FRAMES)
    return [(index * interval, min((index + 1) * interval, duration)) for index in indexes]


# 做什么：选各场景中点并将总帧数限制在上限，静态视频走固定采样
# 入参：场景区间列表及整条视频时长
# 返回：按时间排列的采样点及各自覆盖区间
def select_frame_samples(scenes: list[Scene], duration: float) -> list[FrameSample]:
    windows = scenes if len(scenes) > 1 else static_scenes(duration)
    frames_per_scene = DOCUMENT_VIDEO_FRAMES_PER_SCENE
    indexes = sample_indexes(len(windows) * frames_per_scene, DOCUMENT_VIDEO_OCR_MAX_FRAMES)
    samples = []
    for index in indexes:
        scene_index, frame_index = divmod(index, frames_per_scene)
        start, end = windows[scene_index]
        step = (end - start) / (frames_per_scene + 1)
        samples.append(FrameSample(start, end, start + (frame_index + 1) * step))
    return samples


# 做什么：在场景中点取一张图并在 FFmpeg 中压缩长边
# 入参：FFmpeg 绝对路径、视频路径、容器类型和取帧秒数
# 返回：内存中的 PNG 字节；命令失败或没有输出时抛解析错误
async def extract_frame(ffmpeg: str, path: str, demuxer: str, timestamp: float) -> bytes:
    edge = DOCUMENT_VIDEO_FRAME_MAX_EDGE
    scale = f"scale=w='min(iw,{edge})':h='min(ih,{edge})':force_original_aspect_ratio=decrease"
    command = [
        ffmpeg, "-hide_banner", "-v", "error", *MEDIA_INPUT_OPTIONS, "-ss", str(timestamp), "-f", demuxer,
        "-i", path, "-map", FIRST_VIDEO_STREAM, "-an", "-sn", "-dn", "-frames:v", "1", "-vf", scale,
        "-c:v", "png", "-f", "image2pipe", "pipe:1",
    ]
    result = await run_screen_command(command, FRAME_FAILED_MESSAGE)
    if not result.stdout:
        # 低帧率视频的中点之后可能已无新帧，此时从中点之前的可用关键帧回取。
        seek_option = command.index("-ss")
        nearest_command = [*command[:seek_option], "-noaccurate_seek", *command[seek_option:]]
        result = await run_screen_command(nearest_command, FRAME_FAILED_MESSAGE)
    if not result.stdout:
        raise KnowledgeUploadParseError(FRAME_FAILED_MESSAGE)
    return result.stdout


# 做什么：在线程里识别单帧，子进程超时后先完成退出再返回
# 入参：内存中已缩放的图片字节
# 返回：注册进切片的文字；空串表示无文字，None 表示本帧失败，缺引擎抛 503
async def recognize_frame(image_bytes: bytes) -> str | None:
    recognize = partial(knowledge_channel_image.recognize_text,
                        timeout_seconds=DOCUMENT_VIDEO_FRAME_OCR_TIMEOUT_SECONDS, require_chinese=True)
    try:
        text = await to_thread.run_sync(recognize, image_bytes, abandon_on_cancel=True)
    except KnowledgeMediaUnavailableError:
        raise
    except Exception as error:
        logger.debug("单帧 OCR 失败 | error_type=%s", type(error).__name__)
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines)[:DOCUMENT_VIDEO_SCREEN_TEXT_MAX_CHARS]


# 做什么：检测场景、按预算抽帧与识别，只保留有文字的帧
# 入参：FFmpeg 绝对路径、视频路径、容器类型、画面时长及相对容器的起点
# 返回：非空画面文字和计时；缺引擎、缺语言包或视频处理失败时抛业务错误
async def read_video_screen_text(
    ffmpeg: str, path: str, demuxer: str, duration: float | None, video_offset: float = 0,
) -> VideoScreenText:
    started_at = perf_counter()
    check_ocr = partial(knowledge_channel_image.require_ocr_tool, require_chinese=True)
    await to_thread.run_sync(check_ocr, abandon_on_cancel=True)
    scenes, video_duration = await detect_scenes(ffmpeg, path, demuxer, duration)
    samples = select_frame_samples(scenes, video_duration)
    frames = []
    skipped_frames = 0
    for sample in samples:
        timestamp = sample.timestamp + video_offset
        image_bytes = await extract_frame(ffmpeg, path, demuxer, timestamp)
        text = await recognize_frame(image_bytes)
        if text is None:
            skipped_frames += 1
        elif text:
            aligned_sample = FrameSample(sample.start + video_offset, sample.end + video_offset, timestamp)
            frames.append(ScreenFrame(aligned_sample, text))
    elapsed_ms = (perf_counter() - started_at) * MILLISECONDS_PER_SECOND
    return VideoScreenText(frames, len(scenes), len(samples), skipped_frames, elapsed_ms)
