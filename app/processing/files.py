"""文件文本提取：docx/pdf/pptx/xlsx/txt → 纯文本。

各解析库按需惰性导入，避免缺失依赖影响应用启动。
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

TEXT_EXT = {".txt", ".md", ".csv"}
DOCX_EXT = {".docx"}
PDF_EXT = {".pdf"}
PPTX_EXT = {".pptx"}
XLSX_EXT = {".xlsx", ".xlsm"}
XLS_EXT = {".xls"}
LEGACY_EXT = {".doc", ".ppt"}  # 旧版二进制，暂不支持自动解析
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}


@dataclass
class ExtractResult:
    text: str
    ok: bool          # 是否成功提取到文本
    note: str = ""    # 状态说明（如 "暂不支持旧版 .doc"）


def _read_txt(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _extract_docx(path: Path) -> str:
    import docx

    d = docx.Document(str(path))
    parts = [p.text for p in d.paragraphs if p.text.strip()]
    for table in d.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def _extract_pdf(path: Path) -> str:
    import pymupdf as fitz  # PyMuPDF

    doc = fitz.open(str(path))
    parts = []
    for page in doc:
        parts.append(page.get_text("text"))
    doc.close()
    return "\n".join(parts)


def _extract_pptx(path: Path) -> str:
    from pptx import Presentation

    prs = Presentation(str(path))
    parts = []
    for slide in prs.slides:
        for shape in slide.shapes:
            if shape.has_text_frame and shape.text_frame.text.strip():
                parts.append(shape.text_frame.text)
            if shape.has_table:
                for row in shape.table.rows:
                    cells = [c.text.strip() for c in row.cells]
                    if any(cells):
                        parts.append(" | ".join(cells))
    return "\n".join(parts)


def _extract_xlsx(path: Path) -> str:
    import openpyxl

    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    parts = []
    for ws in wb.worksheets:
        parts.append(f"[工作表 {ws.title}]")
        for row in ws.iter_rows(values_only=True):
            cells = [str(c) for c in row if c is not None and str(c).strip()]
            if cells:
                parts.append(" | ".join(cells))
    wb.close()
    return "\n".join(parts)


def _extract_xls(path: Path) -> str:
    import xlrd

    wb = xlrd.open_workbook(str(path))
    parts = []
    for ws in wb.sheets():
        parts.append(f"[工作表 {ws.name}]")
        for r in range(min(ws.nrows, 5000)):
            cells = [str(ws.cell_value(r, c)) for c in range(ws.ncols)]
            cells = [c for c in cells if c.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def extract_text(path: str | Path) -> ExtractResult:
    p = Path(path)
    ext = p.suffix.lower()
    if not p.exists():
        return ExtractResult("", False, "文件不存在")
    try:
        if ext in TEXT_EXT:
            return ExtractResult(_read_txt(p), True)
        if ext in DOCX_EXT:
            return ExtractResult(_extract_docx(p), True)
        if ext in PDF_EXT:
            text = _extract_pdf(p)
            return ExtractResult(text, bool(text.strip()))
        if ext in PPTX_EXT:
            return ExtractResult(_extract_pptx(p), True)
        if ext in XLSX_EXT:
            return ExtractResult(_extract_xlsx(p), True)
        if ext in XLS_EXT:
            return ExtractResult(_extract_xls(p), True)
        if ext in LEGACY_EXT:
            return ExtractResult("", False, f"暂不支持自动解析旧版 {ext}")
        return ExtractResult("", False, f"不支持的格式 {ext or '(无扩展名)'}")
    except Exception as e:  # noqa: BLE001
        return ExtractResult("", False, f"解析失败: {e}")


def is_image(path: str | Path) -> bool:
    return Path(path).suffix.lower() in IMAGE_EXT


def is_parseable(path: str | Path) -> bool:
    ext = Path(path).suffix.lower()
    return ext in (TEXT_EXT | DOCX_EXT | PDF_EXT | PPTX_EXT | XLSX_EXT | XLS_EXT)


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_file_name(name: str, fallback: str = "文件") -> str:
    """取纯文件名并替换 Windows 非法字符，防止文件名里带路径。"""
    n = Path(str(name or "")).name.strip()
    for ch in '<>:"/\\|?*':
        n = n.replace(ch, "_")
    n = n.rstrip(". ")
    return n or fallback


def save_attachment_to_root(data: bytes, name: str) -> tuple[Path, str]:
    """把附件保存到设置里的「文件保存路径」（默认桌面），返回 (路径, sha256)。

    同名文件（根目录或已归档的学科子目录）直接覆盖；路径不可写时回退到
    数据目录 attachments 下的哈希文件名，保证文件仍可用。
    """
    from ..config import ATTACHMENT_DIR, get_file_root

    file_hash = hashlib.sha256(data).hexdigest()
    safe = safe_file_name(name)
    root = Path(get_file_root())
    try:
        target = locate_attachment_file(root, safe) or (root / safe)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target, file_hash
    except OSError:
        ext = Path(safe).suffix.lower()
        fallback = ATTACHMENT_DIR / f"{file_hash[:16]}{ext}"
        fallback.parent.mkdir(parents=True, exist_ok=True)
        if not fallback.exists():
            fallback.write_bytes(data)
        return fallback, file_hash


def locate_attachment_file(
    root: str | Path,
    name: str,
    size: int | None = None,
    sha: str | None = None,
) -> Path | None:
    """文件被归档/移动到子目录后，按文件名在 root 下递归重定位。

    文件名可能含 `[ ] ( ) % ~` 等 glob 特殊字符，故用字符串相等而非 rglob 模式匹配。
    多个同名候选时按 file_size、再按 sha256 消歧；无法唯一确定返回 None。
    """
    root = Path(root)
    if not name or not root.is_dir():
        return None
    matches: list[Path] = []
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        if name in filenames:
            p = Path(dirpath) / name
            if p.is_file():
                matches.append(p)
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]
    if size is not None:
        sized = []
        for p in matches:
            try:
                if p.stat().st_size == size:
                    sized.append(p)
            except OSError:
                continue
        if len(sized) == 1:
            return sized[0]
        if sized:
            matches = sized
    if sha:
        for p in matches:
            try:
                if _file_sha256(p) == sha:
                    return p
            except OSError:
                continue
    return None
