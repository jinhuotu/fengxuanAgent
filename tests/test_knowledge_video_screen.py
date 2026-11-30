"""视频画面 OCR、切片合流与进程退出回归。"""
from functools import partial
import logging
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess, Popen, run as subprocess_run
import sys
from unittest.mock import AsyncMock, Mock, patch

from anyio import run
import pytest

from app.core.errors import KnowledgeMediaUnavailableError, KnowledgeUploadParseError, KnowledgeUploadTimeoutError
from app.core.knowledge import DOCUMENT_VIDEO_OCR_MAX_FRAMES
from app.core.media_tools import OcrTool
from app.services import knowledge_channel_image, knowledge_channel_video, knowledge_video_screen
from app.services.knowledge_channel_common import finalize_drafts
from app.services.knowledge_video_screen import VideoScreenText
from app.services.knowledge_video_timeline import FrameSample, ScreenFrame, can_merge_frames, merge_video_text

FAKE_FFMPEG = str(Path(sys.executable).with_name("ffmpeg"))
VIDEO_PATH = "录屏.mp4"
VIDEO_DEMUXER = "mov"
REPEATED_TEXT = "知识库画面识别验证静默时间窗"


# 做什么：使用真实的阻塞子进程测试 OCR 超时路径
# 入参：不依赖已安装 OCR 工具的探测替身
# 返回：无；超时未向上层报告或子进程仍存活时失败
def test_ocr_timeout_reaps_child_process(monkeypatch) -> None:
    executable = Path(sys.executable)
    ocr = OcrTool(executable, None, ("chi_sim",), "chi_sim")
    monkeypatch.setattr(knowledge_channel_image, "resolve_media_tool", lambda _name, _settings: executable)
    monkeypatch.setattr(knowledge_channel_image, "inspect_ocr", lambda _path, _languages: ocr)
    child_command = [sys.executable, "-c", "import time; time.sleep(30)"]
    monkeypatch.setattr(knowledge_channel_image, "run", partial(run_blocking_ocr, child_command))
    children = []
    with patch("subprocess.Popen", side_effect=partial(record_child, children)):
        with pytest.raises(KnowledgeUploadTimeoutError):
            knowledge_channel_image.recognize_text(b"frame", timeout_seconds=0.3)
    assert len(children) == 1 and children[0].poll() is not None


# 做什么：通过 OCR 实际使用的 subprocess.run 启动一个不会及时返回的进程
# 入参：阻塞命令、OCR 原命令及标准运行参数
# 返回：真实子进程结果；到达时限时由 subprocess.run 终止并抛超时
def run_blocking_ocr(child_command, _command, *, input, capture_output, check, timeout):
    return subprocess_run(child_command, input=input, capture_output=capture_output, check=check, timeout=timeout)


# 做什么：保留真实子进程对象以确认已退出
# 入参：记录列表及 subprocess.Popen 的原生调用参数
# 返回：真实进程句柄
def record_child(children, *arguments, **options):
    process = Popen(*arguments, **options)
    children.append(process)
    return process


# 做什么：覆盖典型 showinfo 日志、无输出和只记录首帧三种情况
# 入参：日志字节与期望区间
# 返回：无；区间边界丢失、重复或越界时失败
@pytest.mark.parametrize(("output", "expected"), [
    (b"[Parsed_showinfo_3] n:0 pts_time:5.5\n[Parsed_showinfo_3] n:1 pts_time:12\npts_time:5.5",
     [(0, 5.5), (5.5, 12), (12, 20)]),
    (b"", [(0, 20)]),
    (b"[Parsed_showinfo_3] n:0 pts_time:0", [(0, 20)]),
])
def test_parse_scenes(output, expected) -> None:
    assert knowledge_video_screen.parse_scenes(output, 20) == expected


# 做什么：用模拟的 FFmpeg 进度和日志检验未声明时长的视频
# 入参：独立的进程替身
# 返回：无；时长解析、工具路径或边界不符时失败
def test_detect_scenes_uses_decoded_duration(monkeypatch) -> None:
    runner = AsyncMock(return_value=CompletedProcess([], 0, b"out_time_us=20000000\r\n", b"pts_time:10"))
    monkeypatch.setattr(knowledge_video_screen, "run_screen_command", runner)
    scenes, duration = run(knowledge_video_screen.detect_scenes, FAKE_FFMPEG, VIDEO_PATH, VIDEO_DEMUXER, None)
    assert (scenes, duration) == ([(0, 10), (10, 20)], 20)
    command = runner.await_args.args[0]
    assert command[0] == FAKE_FFMPEG
    assert "gt(scene,0.4)" in command[command.index("-vf") + 1]


# 做什么：确认静态视频走间隔抽帧，短视频至少取两帧
# 入参：静态视频长度和期望的取帧时间
# 返回：无；退化为单帧或时间不符时失败
@pytest.mark.parametrize(("duration", "timestamps"), [(150, [30, 90, 135]), (60, [15, 45])])
def test_static_video_uses_interval_sampling(duration, timestamps) -> None:
    samples = knowledge_video_screen.select_frame_samples([(0, duration)], duration)
    assert [sample.timestamp for sample in samples] == timestamps


# 做什么：验证场景过多时均匀保留首尾并遵守帧数上限
# 入参：无，生成超过默认上限的正长度场景
# 返回：无；抽样变成只取开头或超过上限时失败
def test_excessive_scene_count_is_sampled_evenly() -> None:
    duration = DOCUMENT_VIDEO_OCR_MAX_FRAMES * 2 + 1
    scenes = [(start, start + 1) for start in range(duration)]
    samples = knowledge_video_screen.select_frame_samples(scenes, duration)
    assert len(samples) == DOCUMENT_VIDEO_OCR_MAX_FRAMES
    assert (samples[0].timestamp, samples[-1].timestamp) == (0.5, duration - 0.5)
    gaps = [right.timestamp - left.timestamp for left, right in zip(samples, samples[1:])]
    assert max(gaps) - min(gaps) <= 1


# 做什么：验证帧内的文字可合入字幕，静默段可以按相似和间隔合并
# 入参：一条字幕和含重复画面的混合时间轴
# 返回：无；合并丢失、出现重复或偏移错位时失败
def test_merge_video_text_keeps_audio_silence_and_offsets() -> None:
    subtitles = [(0, 8, "今天讲知识库。")]
    frames = [
        ScreenFrame(FrameSample(0, 4, 2), "创建知识库"),
        ScreenFrame(FrameSample(4, 8, 6), "上传资料"),
        ScreenFrame(FrameSample(9, 20, 15), REPEATED_TEXT),
        ScreenFrame(FrameSample(30, 40, 35), REPEATED_TEXT[:-1] + "口"),
        ScreenFrame(FrameSample(100, 104, 102), REPEATED_TEXT),
    ]
    merged = merge_video_text(subtitles, frames)
    parsed = finalize_drafts(knowledge_channel_video.collect_video_drafts(merged))
    assert merged == [
        (0, 8, "今天讲知识库。\n\n画面文字：创建知识库\n上传资料"),
        (9, 40, "画面文字：" + REPEATED_TEXT),
        (100, 104, "画面文字：" + REPEATED_TEXT),
    ]
    assert "00:09–00:40" in parsed.drafts[1].heading_path
    for draft in parsed.drafts:
        assert parsed.text[draft.char_start:draft.char_end] == draft.content
    assert parsed.text == "\n\n".join(text for _start, _end, text in merged)


# 做什么：确认文本相似度恰好等于门槛时不合并
# 入参：两段只差一个字符的十字文本
# 返回：无；相似度等于 0.9 被合并时失败
def test_screen_similarity_threshold_is_strict() -> None:
    previous = ScreenFrame(FrameSample(0, 4, 2), "一二三四五六七八九十")
    current = ScreenFrame(FrameSample(4, 8, 6), "一二三四五六七八九百")
    assert not can_merge_frames(previous, current)


# 做什么：同一页画面在几个字幕窗内重复取样时只入库一次
# 入参：两个相邻字幕窗和相同的画面内容
# 返回：无；同一页画面被重复插入时失败
def test_same_slide_across_subtitle_windows_is_written_once() -> None:
    subtitles = [(0, 4, "第一段"), (4, 8, "第二段")]
    frames = [ScreenFrame(FrameSample(0, 4, 2), REPEATED_TEXT), ScreenFrame(FrameSample(4, 8, 6), REPEATED_TEXT)]
    assert merge_video_text(subtitles, frames) == [
        (0, 4, "第一段\n\n画面文字：" + REPEATED_TEXT), (4, 8, "第二段"),
    ]


# 做什么：验证连续静止十分钟的同一页画面按五分钟切块
# 入参：静态视频的实际采样区间，每帧识别出相同文字
# 返回：无；块数、时间标题或画面正文不符时失败
def test_static_slide_is_split_into_five_minute_blocks() -> None:
    duration = 600
    samples = knowledge_video_screen.select_frame_samples([(0, duration)], duration)
    frames = [ScreenFrame(sample, REPEATED_TEXT) for sample in samples]
    timeline = merge_video_text([], frames)
    drafts = knowledge_channel_video.collect_video_drafts(timeline)
    assert [draft.heading_path for draft in drafts] == ["第1段（00:00–05:00）", "第2段（05:00–10:00）"]
    assert [draft.content for draft in drafts] == ["画面文字：" + REPEATED_TEXT] * 2


# 做什么：验证首尾相接的两个场景仍按真实取帧时间判断间隔
# 入参：文本相同但取帧点相差五分钟的两个画面
# 返回：无；实际取帧间隔被忽略时失败
def test_same_text_sampled_five_minutes_apart_does_not_merge() -> None:
    earlier = ScreenFrame(FrameSample(0, 300, 150), REPEATED_TEXT)
    later = ScreenFrame(FrameSample(300, 600, 450), REPEATED_TEXT)
    assert not can_merge_frames(earlier, later)


# 做什么：确认单帧无字和超时可区分，后续画面仍识别并限长
# 入参：FFmpeg 与 OCR 替身
# 返回：无；空帧误计为失败、单帧超时中断或截断规则失效时失败
def test_screen_ocr_skips_timeout_and_keeps_blank_count(monkeypatch) -> None:
    monkeypatch.setattr(knowledge_channel_image, "require_ocr_tool", Mock())
    monkeypatch.setattr(knowledge_video_screen, "detect_scenes", AsyncMock(return_value=([(0, 2), (2, 4), (4, 6)], 6)))
    extractor = AsyncMock(side_effect=[b"blank", b"timeout", b"text"])
    monkeypatch.setattr(knowledge_video_screen, "extract_frame", extractor)
    ocr = Mock(side_effect=[" \n\x0c", KnowledgeUploadTimeoutError(), "字" * 230])
    monkeypatch.setattr(knowledge_channel_image, "recognize_text", ocr)
    screen = run(knowledge_video_screen.read_video_screen_text, FAKE_FFMPEG, VIDEO_PATH, VIDEO_DEMUXER, 6, 3)
    assert (screen.scene_count, screen.frame_count, screen.skipped_frames, len(screen.frames)) == (3, 3, 1, 1)
    assert screen.frames[0] == ScreenFrame(FrameSample(7, 9, 8), "字" * 200)
    assert [call.args[-1] for call in extractor.await_args_list] == [4, 6, 8]
    assert all(call.kwargs == {"timeout_seconds": 15, "require_chinese": True} for call in ocr.call_args_list)


# 做什么：英文回退可用时，视频仍要求简体中文语言包
# 入参：仅有英文的 OCR 探测替身
# 返回：无；提前开始处理画面或未抛 503/4010 时失败
def test_video_requires_chinese_language_pack(monkeypatch) -> None:
    path = Path(sys.executable)
    ocr = OcrTool(path, None, ("eng",), "eng")
    monkeypatch.setattr(knowledge_channel_image, "resolve_media_tool", Mock(return_value=path))
    monkeypatch.setattr(knowledge_channel_image, "inspect_ocr", Mock(return_value=ocr))
    detector = AsyncMock()
    monkeypatch.setattr(knowledge_video_screen, "detect_scenes", detector)
    with pytest.raises(KnowledgeMediaUnavailableError) as failure:
        run(knowledge_video_screen.read_video_screen_text, FAKE_FFMPEG, VIDEO_PATH, VIDEO_DEMUXER, 6)
    assert (failure.value.http_status, failure.value.code) == (503, 4010)
    detector.assert_not_awaited()
    assert knowledge_channel_image.require_ocr_tool().language == "eng"


# 做什么：确保执行阶段的引擎缺失也会向上层报告
# 入参：调用后发现引擎不可用的 OCR 替身
# 返回：无；将缺引擎错误当作单帧失败跳过时失败
def test_ocr_engine_failure_is_not_skipped(monkeypatch) -> None:
    monkeypatch.setattr(knowledge_channel_image, "recognize_text", Mock(side_effect=KnowledgeMediaUnavailableError()))
    with pytest.raises(KnowledgeMediaUnavailableError):
        run(knowledge_video_screen.recognize_frame, b"frame")


# 做什么：验证没有画面文字时保留语音，并交代失败或空白情况
# 入参：失败的画面帧数和测试日志捕获
# 返回：无；缺少日志、失败没有告警或语音被丢弃时失败
@pytest.mark.parametrize("skipped_frames", [0, 2])
def test_video_without_screen_text_keeps_audio_and_logs(skipped_frames, caplog) -> None:
    speech = knowledge_channel_video.VideoTranscription([(0, 3, "语音正文")], 0, 0, 0)
    screen = VideoScreenText([], 1, 2, skipped_frames, 0)
    with caplog.at_level(logging.INFO, logger=knowledge_channel_video.__name__):
        knowledge_channel_video.log_video_completion(0, speech, screen)
    wave_drafts = knowledge_channel_video.collect_video_drafts(merge_video_text(speech.subtitles, screen.frames))
    assert [draft.content for draft in wave_drafts] == ["语音正文"]
    assert "未识别到画面文字" in caplog.text and "ocr_text_frames=0" in caplog.text
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert bool(warnings) == bool(skipped_frames)


# 做什么：验证抽帧缩放在 FFmpeg 子进程内，且失败不降级为无字
# 入参：捕获命令或模拟失败的进程替身
# 返回：无；缺少长边限制、非中点取帧或异常映射改变时失败
def test_extract_frame_resizes_in_ffmpeg_and_reports_failure(monkeypatch) -> None:
    runner = AsyncMock(side_effect=[CompletedProcess([], 0, b"png", b""), CalledProcessError(1, FAKE_FFMPEG)])
    monkeypatch.setattr(knowledge_video_screen, "run_process", runner)
    assert run(knowledge_video_screen.extract_frame, FAKE_FFMPEG, VIDEO_PATH, VIDEO_DEMUXER, 15) == b"png"
    command = runner.await_args.args[0]
    assert command[0] == FAKE_FFMPEG and command[command.index("-ss") + 1] == "15"
    assert "min(iw,1280)" in command[command.index("-vf") + 1]
    assert "min(ih,1280)" in command[command.index("-vf") + 1]
    with pytest.raises(KnowledgeUploadParseError, match="视频画面抽帧失败"):
        run(knowledge_video_screen.extract_frame, FAKE_FFMPEG, VIDEO_PATH, VIDEO_DEMUXER, 15)


# 做什么：低帧率视频的取帧点没有后续帧时，保留时间点之前的可用画面
# 入参：首次精确定位无输出、第二次返回可用帧的进程替身
# 返回：无；不能回取前帧或重试位置变化时失败
def test_extract_frame_retries_when_no_frame_follows_midpoint(monkeypatch) -> None:
    runner = AsyncMock(side_effect=[CompletedProcess([], 0, b"", b""), CompletedProcess([], 0, b"png", b"")])
    monkeypatch.setattr(knowledge_video_screen, "run_process", runner)
    assert run(knowledge_video_screen.extract_frame, FAKE_FFMPEG, VIDEO_PATH, VIDEO_DEMUXER, 0.75) == b"png"
    first, second = (request.args[0] for request in runner.await_args_list)
    assert "-noaccurate_seek" not in first and "-noaccurate_seek" in second
    assert second[second.index("-ss") + 1] == "0.75"


# 做什么：让起点不同的音轨和画面用同一容器时钟合流
# 入参：带非零起点的探测结果和音轨局部字幕
# 返回：无；字幕时间没有加上轨道偏移时失败
def test_delayed_audio_is_aligned_to_screen_time(monkeypatch) -> None:
    probe_output = (b'{"format":{"duration":"10","start_time":"2"},"streams":['
                    b'{"codec_type":"video","start_time":"3"},{"codec_type":"audio","start_time":"5"}]}')
    monkeypatch.setattr(knowledge_channel_video, "require_video_tool", Mock(return_value=FAKE_FFMPEG))
    monkeypatch.setattr(knowledge_channel_video, "run_media_command", AsyncMock(return_value=probe_output))
    timing = run(knowledge_channel_video.probe_video, VIDEO_PATH, VIDEO_DEMUXER)
    assert (timing.duration, timing.audio_offset, timing.video_offset) == (10, 3, 1)
    speech = knowledge_channel_video.VideoTranscription([(0, 2, "语音正文")], 0, 0, 0)
    aligned = knowledge_channel_video.align_transcription(speech, timing)
    frames = [ScreenFrame(FrameSample(3, 5, 4), "测试画面")]
    assert merge_video_text(aligned.subtitles, frames) == [(3, 5, "语音正文\n\n画面文字：测试画面")]
