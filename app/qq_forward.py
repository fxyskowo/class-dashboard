"""收到文档自动转发到 QQ 群（替换 WebDAV 转存）。

设置项（config["qq_forward"]）：
  enabled            总开关
  source_sender_ids  只转发这些 QQ 号发来的文件；留空=全部来源
  target_group_id    转发目标群（一般用单独的中转群）

只转发文档，不转发图片。懒下载（pending）文档在转发时按文件元数据取字节到暂存
目录，上传完成后立即删除暂存文件；附件记录仍保持 pending，用户之后点开时照常走
原有懒下载流程落桌面。上传成功后回写 cloud_path = "qq_group:<群号>" 防重复转发。
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from pathlib import Path

from sqlalchemy import select

from .config import DATA_DIR, get_qq_forward
from .db.database import SessionLocal
from .db.models import Attachment, Notice, QqMessage

log = logging.getLogger("qq_forward")

# 懒下载文档的临时落盘目录（上传成功或失败后都删除，不留档）
STAGING_DIR = DATA_DIR / "qq_forward_staging"

# 图片扩展名：图片不转发（与 qq._IMAGE_SUFFIXES 一致）
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}

# 失败重试等待秒数（共 3 次重试，合计 4 次尝试）
_RETRY_DELAYS = (5, 15, 60)

_q: "queue.Queue[int]" = queue.Queue()


def enqueue_forward(attachment_id: int) -> None:
    """登记一条待转发的附件（由 QQ 消息源在文档落定后调用）。"""
    _q.put(attachment_id)


def start_forwarder() -> None:
    """启动后台转发线程（幂等：只在入口调用一次）。"""
    threading.Thread(target=_forward_worker, daemon=True, name="qq-forwarder").start()
    log.info("QQ 文件转发线程已启动")


def _forward_worker() -> None:
    while True:
        try:
            aid = _q.get(timeout=1)
        except queue.Empty:
            continue
        try:
            forward_attachment(aid)
        except Exception:  # noqa: BLE001
            log.exception("转发附件 #%s 失败", aid)


def _is_image(a: Attachment) -> bool:
    """按 mime / file_type / 文件名后缀判断是否图片（图片不转发）。"""
    if a.mime and a.mime.lower().startswith("image/"):
        return True
    ext = (a.file_type or "").strip().lower()
    ext = ("." + ext.lstrip(".")) if ext else (Path(a.file_name or "").suffix or "").lower()
    return ext in _IMAGE_SUFFIXES


def _origin_sender(session, a: Attachment) -> str | None:
    """附件的来源 QQ 号：私聊取通知发送者；群聊取该通知最近一条消息的真实发送者。"""
    if not a.notice_id:
        return None
    n = session.get(Notice, a.notice_id)
    if n is None:
        return None
    if n.sender_id:
        return str(n.sender_id)
    if n.group_id is not None:
        row = session.scalars(
            select(QqMessage)
            .where(QqMessage.notice_id == n.id, QqMessage.sender_id.is_not(None))
            .order_by(QqMessage.id.desc()).limit(1)
        ).first()
        return row.sender_id if row else None
    return None


def forward_attachment(attachment_id: int) -> None:
    """把单个文档附件转发到目标群；成功回写 cloud_path。"""
    cfg = get_qq_forward()
    if not cfg.get("enabled"):
        return
    target_group = cfg.get("target_group_id")
    if not target_group:
        log.warning("QQ 文件转发已启用但未配置目标群，跳过")
        return
    allowed = {str(s) for s in (cfg.get("source_sender_ids") or [])}

    staging: Path | None = None
    with SessionLocal() as session:
        a = session.get(Attachment, attachment_id)
        if a is None or a.cloud_path or _is_image(a):
            return
        if allowed:
            origin = _origin_sender(session, a)
            if not origin or origin not in allowed:
                log.info("附件 #%s 来源 %s 不在转发名单，跳过", attachment_id, origin)
                return
        file_name = a.file_name or "文件"
        path = Path(a.file_path) if a.file_path else None
        if not a.pending and path is not None and path.is_file():
            upload_path = path
        else:
            # 懒下载文档：按元数据取字节，写暂存目录，不落桌面
            from .sources.qq import qq_source

            data = qq_source._fetch_attachment_bytes(a)
            if not data:
                log.warning("转发取文件失败，无可用来源: %s", file_name)
                return
            STAGING_DIR.mkdir(parents=True, exist_ok=True)
            ext = (Path(file_name).suffix or "").lower()
            staging = STAGING_DIR / f"{attachment_id}{ext}"
            try:
                staging.write_bytes(data)
            except OSError:
                log.exception("写暂存文件失败: %s", staging)
                return
            upload_path = staging

    ok = False
    try:
        ok = _upload_with_retry(int(target_group), upload_path, file_name)
    finally:
        if staging is not None:
            try:
                staging.unlink(missing_ok=True)
            except OSError:
                log.exception("删除暂存文件失败: %s", staging)

    if not ok:
        log.error("转发失败: %s → 群 %s", file_name, target_group)
        return
    with SessionLocal() as session:
        a = session.get(Attachment, attachment_id)
        if a is not None:
            a.cloud_path = f"qq_group:{target_group}"
            session.commit()
    log.info("已转发到 QQ 群 %s: %s", target_group, file_name)


def _upload_with_retry(group_id: int, path: Path, file_name: str) -> bool:
    """调用 OneBot upload_group_file 上传；失败重试。"""
    from .sources.qq import qq_source

    for i in range(len(_RETRY_DELAYS) + 1):
        if qq_source.upload_group_file(group_id, path, file_name):
            return True
        log.warning("upload_group_file 失败（第 %d 次）: %s", i + 1, file_name)
        if i < len(_RETRY_DELAYS):
            time.sleep(_RETRY_DELAYS[i])
    return False
