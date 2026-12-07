"""文件-通知自动关联：只允许时间窗内、文件名有足够区分度的挂载。python tests/test_association.py"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.db.models import Attachment, Base, Notice  # noqa: E402
from app.processing.associate import auto_link  # noqa: E402


class AutoLinkTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, future=True
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine, autoflush=False, expire_on_commit=False
        )
        self.now = datetime(2026, 11, 26, 10, 0, tzinfo=timezone.utc)

    def tearDown(self):
        self.engine.dispose()

    def _notice(self, session, text: str, minutes_ago: int = 5) -> Notice:
        n = Notice(
            source="qq",
            sender_id="10001",
            original_text=text,
            category="其他",
            read_state="unread",
            received_at=self.now - timedelta(minutes=minutes_ago),
        )
        session.add(n)
        session.flush()
        return n

    def _attachment(self, name: str, minutes_ago: int = 5) -> Attachment:
        return Attachment(
            source="manual",
            file_path="",
            file_name=name,
            created_at=self.now - timedelta(minutes=minutes_ago),
        )

    def test_single_generic_token_does_not_link(self):
        with self.Session() as session:
            self._notice(session, "这周数学作业是章末复习")
            a = self._attachment("作业答案.pdf")
            session.add(a)
            session.flush()
            self.assertIsNone(auto_link(session, a))

    def test_specific_filename_links_within_window(self):
        with self.Session() as session:
            n = self._notice(session, "这周数学作业是章末复习")
            a = self._attachment("数学作业答案.pdf")
            session.add(a)
            session.flush()
            self.assertEqual(auto_link(session, a), n.id)

    def test_no_link_outside_time_window(self):
        with self.Session() as session:
            self._notice(session, "这周数学作业是章末复习", minutes_ago=180)
            a = self._attachment("数学作业答案.pdf", minutes_ago=0)
            session.add(a)
            session.flush()
            self.assertIsNone(auto_link(session, a))


if __name__ == "__main__":
    unittest.main(verbosity=2)
