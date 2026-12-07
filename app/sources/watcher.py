"""目录监控：轮询「文件保存路径」顶层文件，把手动拷贝进来的文件登记并经模型分类。

只扫描顶层（不递归），避免把归档进学科子文件夹的文件再次当作新文件。
只处理文档/图片等已知类型，忽略桌面上的快捷方式等杂项。
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from pathlib import Path

from ..config import get_file_root, get_watch_enabled
from ..db.database import SessionLocal
from ..db.models import Attachment
from ..processing import pipeline
from ..processing.files import (
    DOCX_EXT,
    IMAGE_EXT,
    LEGACY_EXT,
    PDF_EXT,
    PPTX_EXT,
    TEXT_EXT,
    XLS_EXT,
    XLSX_EXT,
)

log = logging.getLogger("watcher")

_WATCHABLE = TEXT_EXT | DOCX_EXT | PDF_EXT | PPTX_EXT | XLSX_EXT | XLS_EXT | LEGACY_EXT | IMAGE_EXT


class FolderWatcher:
    def __init__(self) -> None:
        self._running = False
        self._thread: threading.Thread | None = None
        # path → (size, mtime_ns)，用于跳过未变化的文件、识别新增/替换
        self._seen: dict[str, tuple[int, int]] = {}

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="folder-watcher")
        self._thread.start()

    def _loop(self) -> None:
        while self._running:
            try:
                if get_watch_enabled():
                    self._scan()
            except Exception:  # noqa: BLE001
                log.exception("扫描文件目录失败")
            time.sleep(5)

    def _scan(self) -> None:
        root = Path(get_file_root())
        if not root.is_dir():
            return
        for p in root.iterdir():
            # 跳过隐藏文件、Office 临时锁文件（~$ 开头）
            if not p.is_file() or p.name.startswith(".") or p.name.startswith("~$"):
                continue
            if p.suffix.lower() not in _WATCHABLE:
                continue
            try:
                st = p.stat()
                sig = (st.st_size, st.st_mtime_ns)
            except OSError:
                continue
            key = str(p.resolve())
            if self._seen.get(key) == sig:
                continue
            self._seen[key] = sig
            self._register(p)

    def _register(self, p: Path) -> None:
        try:
            file_hash = hashlib.sha256(p.read_bytes()).hexdigest()
        except OSError:
            return
        with SessionLocal() as session:
            # 内容去重：相同文件（QQ 已收 / 手动已传）不重复登记
            if session.query(Attachment).filter_by(file_hash=file_hash).first():
                return
            a = Attachment(
                source="folder",
                file_path=str(p),
                file_name=p.name,
                file_hash=file_hash,
                file_type=p.suffix.lstrip(".").lower() or None,
            )
            session.add(a)
            session.commit()
            session.refresh(a)
            pipeline.enqueue_attachment(a.id)
            log.info("登记手动拷贝文件: %s", p.name)


folder_watcher = FolderWatcher()
