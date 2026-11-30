"""验证队列与解析各自的截止时间。"""
from functools import partial

import pytest
from anyio import CapacityLimiter, run, sleep

from app.core.config import get_settings
from app.core.errors import BusinessError
from app.core.knowledge import DocumentTaskKind, FileKind
from app.services import document_task_runner, knowledge_channel_video, knowledge_upload
from app.services.document_task_store import DocumentClaim, task_time
from app.services.document_upload_files import remove_upload
from app.services.knowledge_channel_common import ParsedFile
from tests.test_knowledge_media_upload import CONTENT_TYPE, VIDEO_BYTES, VIDEO_END, VIDEO_START


# 做什么：延迟发送 multipart 结束标记
# 入参：发送第二块前的等待秒数
# 返回：有合法文件头和完整正文的分段请求流
async def video_upload_chunks(delay):
    yield VIDEO_START + VIDEO_BYTES
    await sleep(delay)
    yield VIDEO_END


# 做什么：模拟独立的转写耗时
# 入参：等待秒数、原件路径和后缀
# 返回：可辨识的解析完成结果
async def slow_video_parser(delay, path, suffix):
    await sleep(delay)
    return ParsedFile("parsed", [])


# 做什么：让视频接收和解析各自接近预算，合计超过任一单阶段预算
# 入参：短预算、隔离文件流和受控解析耗时
# 返回：无；从接收开始共享截止时间时上传失败
def test_video_receive_and_parse_have_independent_budgets(monkeypatch, tmp_path) -> None:
    single_phase_seconds = 0.35
    phase_work_seconds = 0.22
    settings = get_settings().model_copy(update={
        "document_video_receive_timeout_seconds": single_phase_seconds,
        "document_video_parse_timeout_seconds": single_phase_seconds,
    })
    monkeypatch.setattr(knowledge_upload, "get_settings", lambda: settings)
    monkeypatch.setattr(document_task_runner, "get_settings", lambda: settings)
    monkeypatch.setattr(get_settings(), "document_upload_dir", str(tmp_path))

    monkeypatch.setattr(document_task_runner.channels, "parse_video_file", partial(slow_video_parser, phase_work_seconds))
    chunks = video_upload_chunks(phase_work_seconds)
    uploaded = run(knowledge_upload.prepare_file_upload, CONTENT_TYPE, chunks, 1, 1)
    claim = DocumentClaim(1, 1, 1, DocumentTaskKind.PARSE_FILE, FileKind.VIDEO, "clip.mp4", 1, task_time(), 0)
    original = uploaded.path.with_suffix(uploaded.name.suffix)
    uploaded.path.replace(original)
    try:
        assert run(document_task_runner.parse_source, claim, original).text == "parsed"
    finally:
        remove_upload(original)


# 做什么：让另一请求持有名额，确认等待超时不会进入视频解析
# 入参：占用的容量限制器、短排队时间和不可执行的探测替身
# 返回：无；等待进入解析或返回错误的业务码时失败
def test_video_queue_timeout_does_not_start_processing(monkeypatch) -> None:
    settings = get_settings().model_copy(update={"document_video_queue_timeout_seconds": 0.05})
    monkeypatch.setattr(knowledge_channel_video, "get_settings", lambda: settings)

    # 做什么：在名额占用时禁止 ffprobe 被调用
    # 入参：视频路径和容器解析器
    # 返回：调用即失败
    async def unexpected_probe(_path, _demuxer):
        pytest.fail("名额尚未释放时不应开始视频解析")

    # 做什么：占住唯一名额并等待另一个上传超时
    # 入参：无，使用隔离的限制器
    # 返回：无；排队异常应为 503/4011
    async def verify():
        limiter = CapacityLimiter(1)
        limiter.acquire_on_behalf_of_nowait("other-request")
        monkeypatch.setattr(knowledge_channel_video, "asr_limiter", limiter)
        with pytest.raises(BusinessError) as failure:
            await knowledge_channel_video.parse_video("unopened.mp4", ".mp4")
        assert (failure.value.http_status, failure.value.code) == (503, 4011)

    monkeypatch.setattr(knowledge_channel_video, "probe_video", unexpected_probe)
    run(verify)
