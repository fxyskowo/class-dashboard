"""每日定时通知清理。

每天在配置的时间（默认 22:00）清空看板上的通知（智慧校园等长期显示的通知除外）。
文件归档由外部归类工具负责，这里不移动任何文件。

用后台线程 + 时间比对实现，避免引入 APScheduler 依赖。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from ..config import BACKUP_DIR, get_archive_enabled, get_archive_time, get_file_root
from ..db.database import SessionLocal
from ..db.models import ArchiveRun, BoardItem, Notice
from ..processing import pipeline

log = logging.getLogger("archive")

# 长期显示、不被每日清空的通知来源（智慧校园接入后使用）
_LONG_TERM_SOURCES = {"zhxy"}

# 已清除通知保留天数：超过后归档到备份文件并从库中删除
CLEARED_RETENTION_DAYS = 7


def _is_long_term(n: Notice) -> bool:
    return (n.source or "") in _LONG_TERM_SOURCES


def run_archive_and_cleanup(dry_run: bool = False) -> dict:
    """执行一次通知清空。文件归档由外部工具负责，这里不移动文件。"""
    root = Path(get_file_root())
    cleared = 0

    with SessionLocal() as session:
        run = ArchiveRun(dry_run=dry_run, status="running")
        session.add(run)
        session.commit()
        session.refresh(run)

        # 清空通知（长期显示的通知除外）
        if not dry_run:
            cleared_ids: list[int] = []
            for n in session.scalars(
                select(Notice).where(Notice.read_state.in_(["unread", "confirmed"]))
            ).all():
                if _is_long_term(n):
                    continue
                n.read_state = "cleared"
                n.cleared_at = datetime.now(timezone.utc)
                # 不清除附件记录：已归档文件保留 file_path（已更新），仍可在「已清除」视图点开/下载，
                # 也供搜索；与此处 archive_cleared_notices「仍挂附件的通知不删除」一致。
                cleared_ids.append(n.id)
                cleared += 1
            # 同步移除全屏画布上对应的通知便签（长期通知未清空，便签保留）
            if cleared_ids:
                session.query(BoardItem).filter(
                    BoardItem.kind == "notice",
                    BoardItem.notice_id.in_(cleared_ids),
                ).delete(synchronize_session=False)

        run.status = "done"
        run.finished_at = datetime.now(timezone.utc)
        session.commit()

    log.info("通知清理完成：清空 %d 条", cleared)
    return {"moved": 0, "skipped": 0, "cleared": cleared, "errors": [], "root": str(root)}


def clear_expired_notices() -> int:
    """到期通知自动从看板清除（智慧校园等带 expire_at 的通知）。返回清除数。"""
    now = datetime.now(timezone.utc)
    with SessionLocal() as session:
        rows = session.scalars(
            select(Notice).where(
                Notice.expire_at.isnot(None),
                Notice.expire_at < now,
                Notice.read_state != "cleared",
            )
        ).all()
        for n in rows:
            n.read_state = "cleared"
            n.cleared_at = now
            pipeline.clear_notice_attachments(session, n)
        if rows:
            session.commit()
    return len(rows)


def _notice_backup_dict(n: Notice) -> dict:
    """归档用的最小序列化（不依赖 API 层，避免循环 import）。"""
    def iso(dt: datetime | None) -> str | None:
        return dt.isoformat() if dt else None

    return {
        "id": n.id,
        "source": n.source,
        "source_id": n.source_id,
        "sender_name": n.sender_name,
        "category": n.category,
        "title": n.title,
        "summary": n.summary,
        "original_text": n.original_text,
        "read_state": n.read_state,
        "pinned": n.pinned,
        "modified": n.modified,
        "priority": n.priority,
        "due_at": iso(n.due_at),
        "zhxy_dept": n.zhxy_dept,
        "zhxy_notifier": n.zhxy_notifier,
        "zhxy_time": iso(n.zhxy_time),
        "expire_at": iso(n.expire_at),
        "received_at": iso(n.received_at),
        "cleared_at": iso(n.cleared_at),
        "attachments": [a.file_name for a in n.attachments],
    }


def archive_cleared_notices(retention_days: int = CLEARED_RETENTION_DAYS) -> dict:
    """已清除通知定期归纳：超过保留期的写入备份文件后从库中删除，控制库体积与加载卡顿。

    保留期内的已清除通知仍可在「已清除」视图与搜索中查看。
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    with SessionLocal() as session:
        rows = session.scalars(
            select(Notice)
            .options(selectinload(Notice.attachments))
            .where(
                Notice.read_state == "cleared",
                Notice.cleared_at.isnot(None),
                Notice.cleared_at < cutoff,
            )
        ).all()
        if not rows:
            return {"archived": 0, "file": None}
        # 仍挂附件的通知不删除：删除会把 attachments.notice_id 置空，
        # 导致已接收文件在看板上变成「未关联文件」。留着（已清除、可搜索、可点开），
        # 待用户之后清掉附件，下轮归纳再删（自愈）。
        purge = [n for n in rows if not n.attachments]
        if not purge:
            return {"archived": 0, "file": None}
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        path = BACKUP_DIR / f"cleared_{datetime.now().strftime('%Y%m%d')}.json"
        data: list[dict] = []
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    data = loaded
            except (json.JSONDecodeError, OSError):
                data = []
        data.extend(_notice_backup_dict(n) for n in purge)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        for n in purge:
            session.delete(n)
        session.commit()
    log.info("已清除通知归纳：归档 %d 条 → %s", len(purge), path)
    return {"archived": len(purge), "file": str(path)}


def _scheduler_loop() -> None:
    last_date = None
    last_cleanup_date = None
    while True:
        try:
            clear_expired_notices()
            # 已清除通知归纳：启动时补跑一次，此后每日一次（不受「每日归档」开关影响）
            today = datetime.now().date()
            if last_cleanup_date != today:
                archive_cleared_notices()
                last_cleanup_date = today
            if get_archive_enabled():
                now = datetime.now()
                if now.strftime("%H:%M") == get_archive_time() and last_date != now.date():
                    run_archive_and_cleanup()
                    last_date = now.date()
        except Exception:  # noqa: BLE001
            log.exception("定时归档失败")
        time.sleep(20)


def start_scheduler() -> None:
    threading.Thread(target=_scheduler_loop, daemon=True, name="archive-scheduler").start()
