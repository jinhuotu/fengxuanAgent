# Prepare project-local media tools and verify them without changing PATH.
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$ToolsDirectory = Join-Path $ProjectRoot '.cache/media-smoke-tools'
$FfmpegUrl = 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip'
$TesseractUrl = 'https://github.com/tesseract-ocr/tesseract/releases/download/5.5.3/tesseract-ocr-w64-setup-5.5.3.20260724.exe'
$TessdataUrl = 'https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/4.1.0'

# Inspect settings and installed media tools without loading application secrets.
# Input: a Python source string and optional CLI arguments.
# Output: program output, or a terminating error when the command fails.
function Invoke-MediaPython([string] $Source, [string[]] $PythonArguments = @()) {
    $Source | & uv run --no-sync --no-env-file python - @PythonArguments
    if ($LASTEXITCODE -ne 0) { throw "Media preparation Python command failed ($LASTEXITCODE)." }
}

# Download into a partial file so an interrupted download can be retried.
# Input: a verified upstream URL and destination path.
# Output: the completed file at Destination, or a terminating download error.
function Save-MediaDownload([string] $Url, [string] $Destination) {
    if (Test-Path -LiteralPath $Destination -PathType Leaf) { return }
    $Partial = "$Destination.partial"
    Write-Host "Downloading $Url"
    Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $Partial
    Move-Item -LiteralPath $Partial -Destination $Destination
}

# Extract the Windows essentials bundle when the existing FFmpeg pair is incomplete.
# Input: tool paths from the application resolver.
# Output: both binaries under the media cache, or a terminating error.
function Install-Ffmpeg([object] $Check) {
    if ($Check.ffmpeg -and $Check.ffprobe) { return }
    $Archive = Join-Path $ToolsDirectory 'ffmpeg-release-essentials.zip'
    Save-MediaDownload $FfmpegUrl $Archive
    $ChecksumFile = "$Archive.sha256"
    Save-MediaDownload "$FfmpegUrl.sha256" $ChecksumFile
    $Expected = ((Get-Content -Raw -LiteralPath $ChecksumFile).Trim() -split '\s+')[0]
    if ((Get-FileHash -LiteralPath $Archive -Algorithm SHA256).Hash -ne $Expected) {
        throw "FFmpeg archive checksum mismatch. Refresh $Archive and its checksum before retrying."
    }
    Expand-Archive -LiteralPath $Archive -DestinationPath $ToolsDirectory -Force
}

# Use a project-local Tesseract installation when the resolver cannot find one.
# Input: the existing Tesseract executable path, if any.
# Output: an available Tesseract in the media cache, or a terminating error.
function Install-Tesseract([string] $ExistingPath) {
    if ($ExistingPath) { return }
    $Installer = Join-Path $ToolsDirectory 'tesseract-setup-5.5.3.exe'
    $InstallDirectory = Join-Path $ToolsDirectory 'tesseract-5.5.3/bin'
    Save-MediaDownload $TesseractUrl $Installer
    if ((Get-AuthenticodeSignature -LiteralPath $Installer).Status -ne 'Valid') {
        throw "Tesseract installer signature could not be verified: $Installer"
    }
    # NSIS requires /D to be last. The remainder of the line is the install path.
    $Process = Start-Process -FilePath $Installer -ArgumentList "/S /D=$InstallDirectory" -WindowStyle Hidden -Wait -PassThru
    if ($Process.ExitCode -ne 0 -or -not (Test-Path -LiteralPath (Join-Path $InstallDirectory 'tesseract.exe'))) {
        throw "Tesseract setup did not finish in $InstallDirectory (exit $($Process.ExitCode))."
    }
}

# Prepare Chinese and English together in a directory owned by the project.
# Input: the Tesseract languages observed by the same resolver as the server.
# Output: existing languages are reused, or both packs are placed together in the cache.
function Install-OcrLanguages([string[]] $Languages) {
    if ($Languages -contains 'chi_sim' -and $Languages -contains 'eng') { return }
    $LanguageDirectory = Join-Path $ToolsDirectory 'tessdata'
    New-Item -ItemType Directory -Path $LanguageDirectory -Force | Out-Null
    foreach ($Language in @('chi_sim', 'eng')) {
        $LanguageFile = "$Language.traineddata"
        Save-MediaDownload "$TessdataUrl/$LanguageFile" (Join-Path $LanguageDirectory $LanguageFile)
    }
}

$ReadinessSource = @'
import json
import sys

from app.core.config import Settings
from app.core.media_tools import FFMPEG, FFPROBE, TESSERACT, inspect_ocr, resolve_media_tool

settings = Settings(_env_file=None, db_password="media-preparation", jwt_secret="media-preparation")
tesseract = resolve_media_tool(TESSERACT, settings)
ocr = inspect_ocr(tesseract, settings.knowledge_ocr_languages)
json.dump({"ffmpeg": bool(resolve_media_tool(FFMPEG, settings)), "ffprobe": bool(resolve_media_tool(FFPROBE, settings)),
           "tesseract": str(tesseract) if tesseract else None, "languages": ocr.available_languages}, sys.stdout)
'@

$ModelSource = @'
import logging
from pathlib import Path

from faster_whisper.utils import download_model

from app.core.config import Settings
from app.core.media_tools import asr_model_ready, find_asr_model, project_path

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("prepare_media_tools")
settings = Settings(_env_file=None, db_password="media-preparation", jwt_secret="media-preparation")
cache = project_path(settings.knowledge_asr_cache_dir)
model = find_asr_model(settings.knowledge_asr_model, cache, settings.knowledge_asr_model_dir)
if asr_model_ready(model):
    logger.info("ASR model already ready at %s", model)
elif settings.knowledge_asr_model_dir or Path(settings.knowledge_asr_model).is_absolute() or project_path(settings.knowledge_asr_model).is_dir():
    raise SystemExit(f"Configured local ASR model is incomplete: {model}")
else:
    model = project_path(download_model(settings.knowledge_asr_model, cache_dir=str(cache)))
    if not asr_model_ready(model):
        raise SystemExit(f"Downloaded ASR model is incomplete: {model}")
    logger.info("ASR model prepared at %s", model)
'@

Push-Location -LiteralPath $ProjectRoot
try {
    New-Item -ItemType Directory -Path $ToolsDirectory -Force | Out-Null
    $Check = Invoke-MediaPython $ReadinessSource | ConvertFrom-Json
    Install-Ffmpeg $Check
    Install-Tesseract $Check.tesseract
    Install-OcrLanguages $Check.languages
    Invoke-MediaPython $ModelSource
    & uv run --no-sync --no-env-file python -m pytest -m smoke tests/test_smoke_knowledge_media.py -q
    if ($LASTEXITCODE -ne 0) { throw "Media smoke tests failed ($LASTEXITCODE)." }
} finally {
    Pop-Location
}
