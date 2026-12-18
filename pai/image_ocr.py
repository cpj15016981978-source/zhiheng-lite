# -*- coding: utf-8 -*-
"""Local image OCR: Windows.Media.Ocr by default, optional Tesseract backend."""
from __future__ import annotations

import io
import os
import pathlib
import subprocess
import tempfile

MAX_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 40_000_000
MAX_SIDE = 10_000
MAX_TEXT = 16_000
TIMEOUT = 60
ALLOWED_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff"}

CAPABILITY = {
    "name": "离线图片 OCR",
    "switch_env": "PAI_OCR_BACKEND",
    "default_on": True,
    "stores_user_text": False,
    "network": False,
    "degrade": "默认 Windows.Media.Ocr；可选 Tesseract；无引擎/语言/超限/超时=OcrError",
    "approval": "ADR-046：仅本地 OCR；Tesseract 为独立可选扩展",
}

PS = r"""$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, $type) {
  $asTask = $asTaskGeneric.MakeGenericMethod($type)
  $t = $asTask.Invoke($null, @($op))
  $t.Wait(-1) | Out-Null
  $t.Result
}
[Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime] | Out-Null
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($env:IMG)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
if ($decoder.PixelWidth -gt [int]$env:MAX_SIDE -or $decoder.PixelHeight -gt [int]$env:MAX_SIDE -or
    ([long]$decoder.PixelWidth * [long]$decoder.PixelHeight) -gt [long]$env:MAX_PIXELS) {
  throw 'Image dimensions exceed OCR limits'
}
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) { throw 'No OCR language is available' }
$result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
[IO.File]::WriteAllText($env:OUT, $result.Text, [Text.Encoding]::UTF8)
"""


class OcrError(ValueError):
    pass


def _audit(decision, backend, suffix, size, detail=""):
    try:
        from pai import exec_guard as EG
        EG.audit("ocr_image", "low", decision, suffix,
                 "backend=%s bytes=%d %s" % (backend, size, detail[:300]))
    except Exception:
        pass


def _extract_tesseract(data, suffix, lang, timeout):
    try:
        from PIL import Image
        import pytesseract
    except ImportError:
        raise OcrError("Tesseract 后端需要安装 requirements-ocr.txt") from None
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
        width, height = image.size
        if width > MAX_SIDE or height > MAX_SIDE or width * height > MAX_PIXELS:
            raise OcrError("图片像素超过 OCR 上限")
        available = pytesseract.get_languages(config="")
        requested = [x for x in str(lang).split("+") if x]
        missing = [x for x in requested if x not in available]
        if missing:
            raise OcrError("Tesseract 缺少语言数据：" + ",".join(missing))
        text = pytesseract.image_to_string(image, lang=lang, timeout=timeout)
        return str(text or "").strip()[:MAX_TEXT]
    except OcrError:
        raise
    except Exception as exc:
        if type(exc).__name__ == "TesseractNotFoundError":
            raise OcrError("找不到 Tesseract 程序；请先安装系统 OCR 引擎") from None
        if type(exc).__name__ == "RuntimeError" and "timeout" in str(exc).lower():
            raise OcrError("Tesseract OCR 超时") from None
        raise OcrError("Tesseract OCR 失败：%s" % type(exc).__name__) from None


def extract(data, suffix=".png", backend=None, lang=None):
    if not data:
        raise OcrError("图片为空")
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise OcrError("图片数据格式错误")
    data = bytes(data)
    if len(data) > MAX_BYTES:
        raise OcrError("图片超过 10MB")
    suffix = str(suffix or ".png").lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise OcrError("不支持的图片格式")
    selected = str(backend or os.environ.get("PAI_OCR_BACKEND") or "windows").strip().lower()
    if selected not in ("windows", "tesseract"):
        raise OcrError("未知 OCR 后端：%s" % selected)
    language = str(lang or os.environ.get("PAI_TESSERACT_LANG") or "chi_sim+chi_tra+eng")
    if selected == "tesseract":
        try:
            text = _extract_tesseract(data, suffix, language, TIMEOUT)
            if not text:
                raise OcrError("没有识别到文字")
            _audit("allow", selected, suffix, len(data), "chars=%d" % len(text))
            return text
        except OcrError as exc:
            _audit("deny", selected, suffix, len(data), type(exc).__name__)
            raise

    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    out = None
    try:
        tmp.write(data)
        tmp.close()
        out = tempfile.NamedTemporaryFile(suffix=".txt", delete=False)
        out.close()
        env = dict(os.environ, IMG=tmp.name, OUT=out.name,
                   MAX_SIDE=str(MAX_SIDE), MAX_PIXELS=str(MAX_PIXELS))
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", PS],
            env=env, capture_output=True, timeout=TIMEOUT)
        if proc.returncode != 0:
            raise OcrError("OCR 引擎执行失败（请检查 Windows OCR 语言组件）")
        text = pathlib.Path(out.name).read_text(
            encoding="utf-8", errors="replace").lstrip("\ufeff").strip()
        if not text:
            raise OcrError("没有识别到文字")
        text = text[:MAX_TEXT]
        _audit("allow", selected, suffix, len(data), "chars=%d" % len(text))
        return text
    except subprocess.TimeoutExpired:
        _audit("deny", selected, suffix, len(data), "timeout")
        raise OcrError("OCR 超时") from None
    except OcrError as exc:
        _audit("deny", selected, suffix, len(data), type(exc).__name__)
        raise
    except OSError as exc:
        _audit("deny", selected, suffix, len(data), type(exc).__name__)
        raise OcrError("OCR 运行环境不可用：%s" % type(exc).__name__) from None
    finally:
        try:
            tmp.close()
        except OSError:
            pass
        if out is not None:
            try:
                out.close()
            except OSError:
                pass
        for name in (tmp.name, out.name if out is not None else None):
            if not name:
                continue
            try:
                os.unlink(name)
            except OSError:
                pass
