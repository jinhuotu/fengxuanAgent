"""把时间轴上的语音和画面文字组成切片前的正文。"""
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from operator import itemgetter

from app.core.knowledge import DOCUMENT_VIDEO_SCREEN_BLOCK_GAP_SECONDS, DOCUMENT_VIDEO_SCREEN_SIMILARITY_THRESHOLD
from app.services.knowledge_channel_common import DRAFT_JOINER

SCREEN_TEXT_PREFIX = "画面文字："
SCREEN_TEXT_SEPARATOR = "\n"
DOCUMENT_VIDEO_SCREEN_BLOCK_MAX_SECONDS = 300
TimedText = tuple[float, float, str]


@dataclass(frozen=True)
class FrameSample:
    """代表一个场景或采样区间的单帧与时间位置。"""

    start: float
    end: float
    timestamp: float


@dataclass(frozen=True)
class ScreenFrame:
    """一张视频帧与识别到的非空文字。"""

    sample: FrameSample
    text: str


# 做什么：用字符序列比对相邻帧，支持中英文且无需额外分词
# 入参：两个按取帧时间排列的原始画面
# 返回：取帧间隔不超过门槛且相似度超过门槛时为 True
def can_merge_frames(previous: ScreenFrame, current: ScreenFrame) -> bool:
    # 允许等于间隔门槛，让每分钟取一次的静态画面也能去重。
    if current.sample.timestamp - previous.sample.timestamp > DOCUMENT_VIDEO_SCREEN_BLOCK_GAP_SECONDS:
        return False
    # 新手注意：字符匹配像拿两张幻灯片逐字对照，少量 OCR 误差也能认成同一页。
    similarity = SequenceMatcher(None, previous.text, current.text, autojunk=False).ratio()
    return similarity > DOCUMENT_VIDEO_SCREEN_SIMILARITY_THRESHOLD


# 做什么：根据取帧点定位对应字幕，优先使用时间靠前的重叠字幕
# 入参：取帧秒数和按时间排列的字幕
# 返回：字幕序号；没有覆盖该点的字幕时返回 None
def find_subtitle_index(timestamp: float, subtitles: list[TimedText]) -> int | None:
    for index, (start, end, _text) in enumerate(subtitles):
        if start <= timestamp < end:
            return index
    return None


# 做什么：把静默画面时间限制在包含取帧点的字幕空隙内
# 入参：已经确认不属于字幕的画面，以及按时间排序的字幕
# 返回：不跨越相邻字幕的画面块
def fit_silent_frame(frame: ScreenFrame, subtitles: list[TimedText]) -> ScreenFrame:
    sample = frame.sample
    start, end = sample.start, sample.end
    for subtitle_start, subtitle_end, _text in subtitles:
        if subtitle_end <= sample.timestamp:
            start = max(start, subtitle_end)
        if subtitle_start > sample.timestamp:
            end = min(end, subtitle_start)
            break
    return replace(frame, sample=FrameSample(start, end, sample.timestamp))


# 做什么：在匹配字幕前合并相邻的相似画面，超过合并跨度则另起一块
# 入参：按取帧时间排序的画面文字
# 返回：保留最早取帧时间、合并持续区间和较完整文字的画面块
def merge_adjacent_frames(frames: list[ScreenFrame]) -> list[ScreenFrame]:
    if not frames:
        return []
    merged = [frames[0]]
    for previous_frame, frame in zip(frames, frames[1:]):
        block = merged[-1]
        end = max(block.sample.end, frame.sample.end)
        # 新手注意：像给同一页幻灯片每五分钟打一个书签，便于从搜索结果跳回查看。
        within_span = end <= block.sample.start + DOCUMENT_VIDEO_SCREEN_BLOCK_MAX_SECONDS
        if within_span and can_merge_frames(previous_frame, frame):
            text = max(block.text, frame.text, key=len)
            sample = replace(block.sample, end=end)
            merged[-1] = ScreenFrame(sample, text)
        else:
            merged.append(frame)
    return merged


# 做什么：将字幕内的画面排列在语音后，静默画面按自身时间单独输出
# 入参：按时间排序的字幕和按取帧时间排序的非空画面
# 返回：按时间排序的合流正文，供通用分块和偏移重算
def merge_video_text(subtitles: list[TimedText], frames: list[ScreenFrame]) -> list[TimedText]:
    text_by_subtitle: dict[int, list[str]] = {}
    merged: list[TimedText] = []
    for frame in merge_adjacent_frames(frames):
        index = find_subtitle_index(frame.sample.timestamp, subtitles)
        if index is None:
            silent = fit_silent_frame(frame, subtitles)
            merged.append((silent.sample.start, silent.sample.end, SCREEN_TEXT_PREFIX + silent.text))
        else:
            text_by_subtitle.setdefault(index, []).append(frame.text)
    for index, (start, end, text) in enumerate(subtitles):
        screen_lines = text_by_subtitle.get(index)
        if screen_lines:
            text += DRAFT_JOINER + SCREEN_TEXT_PREFIX + SCREEN_TEXT_SEPARATOR.join(screen_lines)
        merged.append((start, end, text))
    return sorted(merged, key=itemgetter(0))
