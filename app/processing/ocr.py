"""OCR：RapidOCR（PaddleOCR 模型的 ONNX 运行时，轻量、中文好）。

按需惰性初始化，引擎较大，全局单例复用。
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from pathlib import Path

_engine = None
_lock = threading.Lock()


def _get_engine():
    global _engine
    if _engine is None:
        with _lock:
            if _engine is None:
                from rapidocr_onnxruntime import RapidOCR

                _engine = RapidOCR()
    return _engine


@dataclass
class OcrResult:
    text: str
    confidence: float | None
    ok: bool
    note: str = ""


def _preprocess(path: Path) -> Path:
    """EXIF 方向校正，返回可直接 OCR 的图片路径（无处理则原路径）。"""
    try:
        from PIL import Image, ImageOps

        img = Image.open(path)
        if not hasattr(img, "getexif"):
            return path
        exif = img.getexif()
        if exif and exif.get(0x0112):  # Orientation
            fixed = ImageOps.exif_transpose(img)
            if fixed is not img:
                tmp = path.with_suffix(".fixed.png")
                fixed.save(tmp)
                return tmp
    except Exception:
        return path
    return path


def ocr_image(path: str | Path) -> OcrResult:
    p = Path(path)
    if not p.exists():
        return OcrResult("", None, False, "文件不存在")
    try:
        engine = _get_engine()
        target = _preprocess(p)
        result, _elapse = engine(str(target))
        if not result:
            return OcrResult("", None, True, "未识别到文字")
        lines = [item[1] for item in result if item and item[1]]
        scores = [float(item[2]) for item in result if item and len(item) > 2 and item[2] is not None]
        text = "\n".join(lines)
        avg = sum(scores) / len(scores) if scores else None
        return OcrResult(text, avg, True)
    except Exception as e:  # noqa: BLE001
        return OcrResult("", None, False, f"OCR 失败: {e}")


_SENT_END = "。！？；：…!?;:."


def clean_ocr_text(text: str) -> str:
    """本地整理 OCR 文本：去空行、压缩空白、把未以句末标点结尾的断行接回上一行。"""
    if not text:
        return ""
    merged: list[str] = []
    for raw in text.splitlines():
        ln = raw.strip()
        # 去掉 CJK 字符之间的空格（OCR 常见），其余空白压成单个空格
        ln = re.sub(r"(?<=[一-鿿])\s+(?=[一-鿿])", "", ln)
        ln = re.sub(r"\s+", " ", ln).strip()
        if not ln:
            continue
        if merged and merged[-1] and merged[-1][-1] not in _SENT_END:
            merged[-1] += ln
        else:
            merged.append(ln)
    return "\n".join(merged)
