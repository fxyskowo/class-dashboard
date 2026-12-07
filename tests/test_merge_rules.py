"""连续消息按事件归并：python tests/test_merge_rules.py"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.db.models import Base, Notice, SelfMessage  # noqa: E402
from app.processing import pipeline  # noqa: E402
from app.processing.pipeline import (  # noqa: E402
    _combine_notice,
    _events_similar,
    _find_merge_target,
    _recent_context,
    split_and_resummarize,
    summon_spans,
)


class MergeRuleTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, future=True
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine, autoflush=False, expire_on_commit=False
        )
        self.session = self.Session()
        self.base = datetime(2026, 11, 22, 10, 0, tzinfo=timezone.utc)

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def _notice(self, text, event, category="班级公告", minutes=0, sender="123"):
        n = Notice(
            source="qq",
            sender_id=sender,
            original_text=text,
            event_key=event,
            category=category,
            read_state="unread",
            received_at=self.base + timedelta(minutes=minutes),
        )
        self.session.add(n)
        self.session.flush()
        return n

    def test_same_category_different_event_not_merged(self):
        self._notice("延迟晚自习座位表", "延迟晚自习座位表", "班级公告", 0)
        dorm = self._notice("宿舍调整", "宿舍调整", "班级公告", 1)
        self.assertIsNone(_find_merge_target(self.session, dorm))

    def test_same_event_merges_across_category(self):
        summon = self._notice(
            "来两个同学到一楼电梯口抱一下生物学案", "生物学案领取分发", "喊人通知", 0
        )
        follow = self._notice(
            "班务室堆着的学案都发掉，课代表在干嘛？", "生物学案领取分发", "班级公告", 1
        )
        self.assertEqual(_find_merge_target(self.session, follow).id, summon.id)

    def test_summon_can_join_previous_event(self):
        main = self._notice("生物学案有多的给金老师", "生物学案领取分发", "班级公告", 0)
        summon = self._notice("课代表来办公室拿学案", "生物学案领取分发", "喊人通知", 1)
        self.assertEqual(_find_merge_target(self.session, summon).id, main.id)

    def test_continues_merges_fragment(self):
        prev = self._notice("生物学案有多的给金老师", "生物学案领取分发", "班级公告", 0)
        frag = self._notice("接济一下", None, "其他", 1)
        self.assertEqual(
            _find_merge_target(self.session, frag, continues=True).id, prev.id
        )

    def test_category_and_subject_alone_not_merged(self):
        self._notice("延迟晚自习座位表", None, "班级公告", 0)
        dorm = self._notice("宿舍调整", None, "班级公告", 1)
        self.assertIsNone(_find_merge_target(self.session, dorm))

    def test_event_variants_are_similar(self):
        self.assertTrue(_events_similar("生物学案", "生物学案领取分发"))
        self.assertTrue(_events_similar("延迟晚自习座位表", "延迟晚自习座位表安排"))
        self.assertFalse(_events_similar("语文默写", "语文作业"))
        self.assertFalse(_events_similar("延迟晚自习座位表", "宿舍调整"))

    def test_confirmed_target_not_merged_by_similar_event(self):
        done = self._notice("数学练习册第1-5页", "数学练习册", "作业", 0)
        done.read_state = "confirmed"
        self.session.flush()
        next_hw = self._notice("数学试卷改错", "数学练习册", "作业", 1)
        self.assertIsNone(_find_merge_target(self.session, next_hw))

    def test_confirmed_target_merged_when_continues_same_event(self):
        done = self._notice("数学练习册第1-5页", "数学练习册", "作业", 0)
        done.read_state = "confirmed"
        self.session.flush()
        frag = self._notice("写到第8页", "数学练习册", "作业", 1)
        self.assertEqual(
            _find_merge_target(self.session, frag, continues=True).id, done.id
        )

    def test_confirmed_target_not_merged_when_continues_but_new_event(self):
        done = self._notice("数学练习册第1-5页", "数学练习册", "作业", 0)
        done.read_state = "confirmed"
        self.session.flush()
        other = self._notice("数学试卷改错", "数学试卷改错", "作业", 1)
        self.assertIsNone(
            _find_merge_target(self.session, other, continues=True)
        )

    def test_recent_context_marks_confirmed(self):
        done = self._notice("数学练习册第1-5页", "数学练习册", "作业", 0)
        done.read_state = "confirmed"
        self.session.flush()
        current = self._notice("数学试卷改错", "数学试卷改错", "作业", 1)
        self.assertIn("已确认", _recent_context(self.session, current))

    def test_split_after_silent_merge_keeps_unread(self):
        combined = self._notice(
            "数学练习册第1-5页\n数学试卷改错", "数学练习册", "作业", 0
        )
        combined.read_state = "confirmed"
        combined.summary = "数学练习册第1-5页；数学试卷改错"
        self.session.flush()

        class R:
            def __init__(self, text, event):
                self.text = text
                self.summary = text
                self.event = event
                self.section = "作业"
                self.is_summon = False
                self.continues = False
                self.category = "作业"
                self.subject = None
                self.subject_explicit = False
                self.priority = None
                self.due_at = None
                self.confidence = 0.9

        orig = pipeline.ai.analyze_notices
        pipeline.ai.analyze_notices = lambda *a, **k: [
            R("数学练习册第1-5页", "数学练习册"),
            R("数学试卷改错", "数学试卷改错"),
        ]
        try:
            ids = split_and_resummarize(self.session, combined, inherit_state=False)
            self.assertEqual(len(ids), 1)
            self.assertEqual(self.session.get(Notice, ids[0]).read_state, "unread")
        finally:
            pipeline.ai.analyze_notices = orig

    def test_recent_context_reads_self_question(self):
        self._notice("来两个同学到一楼电梯口抱一下生物学案", "生物学案领取分发", "喊人通知", 0)
        self.session.add(
            SelfMessage(
                target_id="123",
                group_id=None,
                text="家长会我们去哪？",
                created_at=self.base + timedelta(minutes=1),
            )
        )
        current = self._notice("爱去哪去哪", "家长会地点", "班级公告", 2)
        ctx = _recent_context(self.session, current)
        self.assertIn("（我方）家长会我们去哪？", ctx)
        self.assertIn("事件：生物学案领取分发", ctx)

    def test_combined_summary_drops_duplicate_continuation(self):
        target = self._notice(
            "生物学案有多的给金老师", "生物学案领取分发", "班级公告", 0
        )
        target.summary = "多余的生物学案分一些给金老师"
        frag = self._notice("接济一下", "生物学案领取分发", "班级公告", 1)
        frag.summary = "多余的生物学案分一些给金老师"
        _combine_notice(self.session, frag, target, modified=False)
        self.assertEqual(target.summary, "多余的生物学案分一些给金老师")

    def test_combined_summary_drops_duplicate_summon_prefix(self):
        target = self._notice(
            "来两个同学到一楼电梯口抱一下生物学案", "生物学案领取分发", "喊人通知", 0
        )
        target.summary = "生物·班主任：来两个同学到一楼电梯口抱生物学案"
        follow = self._notice(
            "班务室堆着的学案都发掉，课代表在干嘛？", "生物学案领取分发", "喊人通知", 1
        )
        follow.summary = "生物·班主任：把班务室堆着的学案全部发掉，课代表负责"
        _combine_notice(self.session, follow, target, modified=False)
        self.assertEqual(
            target.summary,
            "生物·班主任：来两个同学到一楼电梯口抱生物学案；"
            "把班务室堆着的学案全部发掉，课代表负责",
        )

    def test_combined_summary_drops_subsumed_split_clause(self):
        target = self._notice("生物：小D，物理：小F", "作业布置", "作业", 0)
        target.summary = "班主任：生物作业由小D负责、物理作业由小F负责（具体内容未说明）"
        sub = self._notice("物理：小F", "作业布置", "作业", 1)
        sub.summary = "物理作业由小F负责（具体内容未说明）"
        _combine_notice(self.session, sub, target, modified=False)
        self.assertEqual(
            target.summary,
            "班主任：生物作业由小D负责、物理作业由小F负责（具体内容未说明）",
        )

    def test_combined_summary_replaces_corrected_answer(self):
        target = self._notice("周五晚七点家长会，地点待定", "家长会", "班级公告", 0)
        target.summary = (
            "周五晚七点召开家长会，地点待定；家长会地点：老师未回答，反问『爱去哪去哪』"
        )
        fix = self._notice("开个玩笑，在报告厅", "家长会地点", "班级公告", 1)
        fix.summary = "家长会地点：在报告厅（此前为玩笑）"
        _combine_notice(self.session, fix, target, modified=False)
        self.assertEqual(
            target.summary,
            "周五晚七点召开家长会，地点待定；家长会地点：在报告厅（此前为玩笑）",
        )

    def test_summon_spans_cover_chain_examples(self):
        text = (
            "来两个同学到一楼电梯口抱一下生物学案\n"
            "班务室堆着的学案都发掉，课代表在干嘛？"
        )
        spans = summon_spans(text)
        self.assertGreaterEqual(len(spans), 2)
        self.assertTrue(any("来两个同学" in text[s:e] for s, e in spans))
        self.assertTrue(any("发掉" in text[s:e] for s, e in spans))


if __name__ == "__main__":
    unittest.main(verbosity=2)
