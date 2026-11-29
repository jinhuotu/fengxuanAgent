"""验证媒体路径与语言选择，测试不启动外部程序。"""
import os

from app.core import media_tools
from app.core.config import get_settings


# 做什么：验证工具解析的配置、缓存和 PATH 优先顺序
# 入参：临时项目目录、临时文件及替换 PATH 查询的 monkeypatch
# 返回：无；路径优先级变化或缺失时抛异常会导致用例失败
def test_media_tool_uses_config_then_cache_then_path(tmp_path, monkeypatch) -> None:
    cache = tmp_path / "cache"
    bundle_bin = cache / "bundle" / "bin"
    configured_bin = tmp_path / "configured"
    executable = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    bundle_bin.mkdir(parents=True)
    configured_bin.mkdir()
    for directory in (bundle_bin, configured_bin):
        tool = directory / executable
        tool.touch()
        tool.chmod(0o755)
    monkeypatch.setattr(media_tools, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(media_tools, "MEDIA_CACHE", cache)
    system_tool = tmp_path / "system" / executable
    monkeypatch.setattr(media_tools, "which", lambda _name: str(system_tool))
    settings = get_settings().model_copy(update={"knowledge_ffmpeg_dir": "configured"})
    assert media_tools.resolve_media_tool(media_tools.FFPROBE, settings) == configured_bin / executable
    settings = settings.model_copy(update={"knowledge_ffmpeg_dir": "missing"})
    assert media_tools.resolve_media_tool(media_tools.FFPROBE, settings) == bundle_bin / executable
    monkeypatch.setattr(media_tools, "MEDIA_CACHE", tmp_path / "empty")
    assert media_tools.resolve_media_tool(media_tools.FFPROBE, settings) == system_tool
    monkeypatch.setattr(media_tools, "which", lambda _name: None)
    assert media_tools.resolve_media_tool(media_tools.FFPROBE, settings) is None


# 做什么：确认缺中文语言包时只选择已安装的英文
# 入参：Tesseract 路径和模拟的可用语言列表
# 返回：无；继续强制使用中文版语言包时断言失败
def test_ocr_language_falls_back_to_english(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(media_tools, "list_ocr_languages", lambda _path, _tessdata: ("eng",))
    path = tmp_path / "tesseract.exe"
    result = media_tools.inspect_ocr_source(path, None, "chi_sim+eng")
    assert result.available_languages == ("eng",)
    assert result.language == "eng"
