"""附件生命周期：合并归附件、清除删记录留文件。python tests/test_attachment_lifecycle.py"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.db.models import (  # noqa: E402
    ArchiveItem,
    ArchiveRun,
    Attachment,
    Base,
    BoardItem,
    Notice,
)
from app.processing.pipeline import (  # noqa: E402
    clear_notice_attachments,
    merge_notice_into,
)


class AttachmentLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, future=True
        )

        @event.listens_for(self.engine, "connect")
        def _fk(dbapi_conn, _record):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine, autoflush=False, expire_on_commit=False
        )
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()
        self.engine.dispose()

    def _file(self, name: str) -> Path:
        p = Path(self.tmp.name) / name
        p.write_bytes(b"file-" + name.encode())
        return p

    def _notice(self, session, text: str) -> Notice:
        n = Notice(source="manual", original_text=text, category="作业")
        session.add(n)
        session.flush()
        return n

    def _attach(self, session, notice: Notice, name: str) -> Attachment:
        a = Attachment(
            notice_id=notice.id,
            source="manual",
            file_path=str(self._file(name)),
            file_name=name,
        )
        session.add(a)
        session.flush()
        return a

    def test_merge_moves_source_attachments(self):
        with self.Session() as session:
            target = self._notice(session, "A")
            source = self._notice(session, "B")
            self._attach(session, target, "a.bin")
            self._attach(session, source, "b.bin")
            session.commit()
            target_id, source_id = target.id, source.id

            merge_notice_into(session, source, target, modified=False)
            session.commit()

            self.assertIsNone(session.get(Notice, source_id))
            session.expire_all()
            fresh = session.get(Notice, target_id)
            names = sorted(a.file_name for a in fresh.attachments)
            self.assertEqual(names, ["a.bin", "b.bin"])
            orphans = (
                session.query(Attachment).filter(Attachment.notice_id.is_(None)).count()
            )
            self.assertEqual(orphans, 0, "合并后不应出现未关联附件")

    def test_manual_merge_undo_restores_attachments(self):
        with self.Session() as session:
            target = self._notice(session, "A")
            source = self._notice(session, "B")
            self._attach(session, target, "a.bin")
            self._attach(session, source, "b.bin")
            session.commit()
            target_id = target.id

            merge_notice_into(session, source, target, modified=False, record_undo=True)
            session.commit()
            session.expire_all()
            merged = session.get(Notice, target_id)
            self.assertEqual(
                sorted(a.file_name for a in merged.attachments), ["a.bin", "b.bin"]
            )

            from app.processing.pipeline import unmerge_notice

            restored = unmerge_notice(session, merged)
            session.commit()
            session.expire_all()
            restored2 = session.get(Notice, restored.id)
            self.assertEqual([a.file_name for a in restored2.attachments], ["b.bin"])
            target2 = session.get(Notice, target_id)
            self.assertEqual([a.file_name for a in target2.attachments], ["a.bin"])

    def test_unmerge_does_not_steal_reassigned_attachment(self):
        """撤销合并只收回仍在合并通知上的附件，不能抢回已挂到别处的附件。"""
        with self.Session() as session:
            target = self._notice(session, "A")
            source = self._notice(session, "B")
            other = self._notice(session, "C")
            a = self._attach(session, source, "b.bin")
            session.commit()
            target_id, other_id, aid = target.id, other.id, a.id

            merge_notice_into(session, source, target, modified=False, record_undo=True)
            session.commit()

            from app.processing.pipeline import unmerge_notice

            # 合并后人工把附件挂到另一条通知
            moved = session.get(Attachment, aid)
            moved.notice_id = other_id
            session.commit()

            merged = session.get(Notice, target_id)
            restored = unmerge_notice(session, merged)
            session.commit()
            session.expire_all()

            self.assertIsNotNone(restored)
            self.assertEqual(session.get(Attachment, aid).notice_id, other_id)

    def test_clear_deletes_rows_keeps_files(self):
        with self.Session() as session:
            n = self._notice(session, "带附件的通知")
            a = self._attach(session, n, "keep.bin")
            run = ArchiveRun(dry_run=False, status="running")
            session.add(run)
            session.flush()
            item = ArchiveItem(run_id=run.id, attachment_id=a.id, action="move")
            card = BoardItem(kind="image", attachment_id=a.id, x=10, y=10)
            session.add_all([item, card])
            session.commit()
            notice_id, aid, path = n.id, a.id, Path(a.file_path)
            item_id, card_id = item.id, card.id
            self.assertTrue(path.is_file())

            clear_notice_attachments(session, n)
            session.commit()

            self.assertIsNone(session.get(Attachment, aid))
            self.assertTrue(path.is_file(), "磁盘文件应保留")
            session.expire_all()
            self.assertIsNone(session.get(ArchiveItem, item_id).attachment_id)
            self.assertIsNone(session.get(BoardItem, card_id))
            # 通知本身仍在（已清除态由调用方设置）
            self.assertIsNotNone(session.get(Notice, notice_id))

    def test_clear_handles_pending_archive_item(self):
        """每日归档先 add 归档清单再清空：未提交的 ArchiveItem 不能在删附件时撞外键。"""
        with self.Session() as session:
            n = self._notice(session, "归档后清空")
            a = self._attach(session, n, "moved.bin")
            session.commit()
            run = ArchiveRun(dry_run=False, status="running")
            session.add(run)
            session.flush()
            pending = ArchiveItem(run_id=run.id, attachment_id=a.id, action="move")
            session.add(pending)
            # 不提交，模拟 run_archive_and_cleanup 的「先添加清单、后清空」

            clear_notice_attachments(session, n)
            session.commit()

            self.assertIsNone(session.get(Attachment, a.id))
            session.expire_all()
            self.assertIsNone(session.get(ArchiveItem, pending.id).attachment_id)

    def test_clear_without_attachments_is_noop(self):
        with self.Session() as session:
            n = self._notice(session, "无附件")
            session.commit()
            clear_notice_attachments(session, n)
            session.commit()
            self.assertIsNotNone(session.get(Notice, n.id))


if __name__ == "__main__":
    unittest.main(verbosity=2)
