# -*- coding: utf-8 -*-
"""离线图片 OCR：Windows.Media.Ocr，只在本机跑，不出网。

不是视觉理解；离线时把图片里的文字读出来。输入大小、像素和输出均有上限。
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import tempfile

MAX_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 40_000_000
MAX_SIDE = 10_000
MAX_TEXT = 16_000
ALLOWED_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff"}

CAPABILITY = {
    "name": "离线图片 OCR",
    "switch_env": "NONE",
    "default_on": True,
    "stores_user_text": False,
    "network": False,
    "degrade": "非 Windows/没中文 OCR/识别为空/图片超限=OcrError；只处理本地临时图片，不出网",
    "approval": "ADR-046：没有开关的既成常开登记，不发明新开关",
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


def extract(data, suffix=".png"):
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
            env=env, capture_output=True, timeout=60)
        if proc.returncode != 0:
            raise OcrError("OCR 引擎执行失败（请检查 Windows OCR 语言组件）")
        text = pathlib.Path(out.name).read_text(
            encoding="utf-8", errors="replace").lstrip("\ufeff").strip()
        if not text:
            raise OcrError("没有识别到文字")
        return text[:MAX_TEXT]
    except subprocess.TimeoutExpired:
        raise OcrError("OCR 超时") from None
    except OcrError:
        raise
    except OSError as exc:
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
