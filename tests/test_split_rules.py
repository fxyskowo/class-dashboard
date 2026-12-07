"""拆分/归并规则的表驱动测试：python tests/test_split_rules.py"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.processing.ai import _validate_notice  # noqa: E402
from app.processing.pipeline import _group_results, _keep_first_segment  # noqa: E402


def r(event="", category="情况反馈", subject="其他", text="x", *,
      explicit=None, summon=False):
    """构造一条 AI 结果；explicit 默认按 subject 是否明确推断。"""
    if explicit is None:
        explicit = subject != "其他"
    return NS(
        event=event,
        section="",
        is_summon=summon,
        category=category,
        subject=subject,
        subject_explicit=explicit,
        text=text,
        summary=text,
        priority=None,
        due_at=None,
        confidence=0.5,
    )


class GroupResultTests(unittest.TestCase):
    def check(self, results, count, category=None, subject=None):
        out = _group_results(results)
        self.assertEqual(len(out), count, [x.text for x in out])
        if category is not None:
            self.assertEqual(out[0].category, category)
        if subject is not None:
            self.assertEqual(out[0].subject, subject)
        return out

    def test_same_event_category_mismatch_merges(self):
        self.check(
            [r("语文默写", "情况反馈", "语文", "优秀：A"),
             r("语文默写", "其他", "语文", "不合格：B")],
            1, "情况反馈", "语文",
        )

    def test_same_event_subject_mismatch_merges(self):
        self.check(
            [r("语文默写", "情况反馈", "其他", "优秀：A"),
             r("语文默写", "情况反馈", "语文", "不合格：B")],
            1, "情况反馈", "语文",
        )

    def test_same_event_multiple_sections_join_text(self):
        out = self.check(
            [r("语文默写", "情况反馈", "语文", "优秀：A"),
             r("语文默写", "情况反馈", "语文", "合格：B"),
             r("语文默写", "情况反馈", "语文", "不合格：C")],
            1, "情况反馈", "语文",
        )
        self.assertIn("；", out[0].text)
        self.assertEqual(out[0].text.count("；"), 2)

    def test_different_events_same_subject_split(self):
        self.check(
            [r("语文默写", "情况反馈", "语文", "默写优秀：A"),
             r("语文听写", "情况反馈", "语文", "听写不合格：B")],
            2,
        )

    def test_different_events_different_subjects_split(self):
        self.check(
            [r("语文默写", "情况反馈", "语文", "优秀：A"),
             r("英语默写", "情况反馈", "英语", "不合格：B")],
            2,
        )

    def test_event_with_section_suffix_merges(self):
        # 模型把分段词写进 event 时，归一化后仍应合并
        self.check(
            [r("语文默写优秀", "情况反馈", "语文", "优秀：A"),
             r("语文默写不合格名单", "情况反馈", "语文", "不合格：B")],
            1, "情况反馈", "语文",
        )

    def test_same_event_two_explicit_subjects_split(self):
        # AI 事件键过于笼统时，明确学科不同仍视为不同事件
        self.check(
            [r("作业", "作业", "语文", "语文作业P10"),
             r("作业", "作业", "英语", "英语作业P20")],
            2,
        )

    def test_legacy_one_explicit_subject_inherits(self):
        self.check(
            [r("", "情况反馈", "语文", "优秀：A"),
             r("", "情况反馈", "其他", "不合格：B")],
            1, "情况反馈", "语文",
        )

    def test_legacy_two_explicit_subjects_do_not_guess(self):
        out = _group_results(
            [r("", "情况反馈", "语文", "语文优秀：A"),
             r("", "情况反馈", "英语", "英语不合格：B"),
             r("", "情况反馈", "其他", "补默：C")]
        )
        self.assertEqual(len(out), 3)

    def test_summon_entries_collapse(self):
        out = _group_results(
            [r("召唤", "喊人通知", "其他", "张三来一下", summon=True),
             r("召唤", "喊人通知", "其他", "李四去拿试卷", summon=True)]
        )
        self.assertEqual(len(out), 1)
        self.assertIn("张三", out[0].text)
        self.assertIn("李四", out[0].text)

    def test_summon_and_homework_split(self):
        self.check(
            [r("召唤", "喊人通知", "其他", "课代表来拿", summon=True),
             r("数学作业", "作业", "数学", "数学作业P10")],
            2,
        )


class ValidateNoticeTests(unittest.TestCase):
    def test_null_subject_is_unknown(self):
        v = _validate_notice({"subject": None, "subject_explicit": False})
        self.assertEqual(v.subject, "其他")
        self.assertFalse(v.subject_explicit)

    def test_explicit_subject(self):
        v = _validate_notice({"subject": "语文", "subject_explicit": True})
        self.assertTrue(v.subject_explicit)

    def test_missing_subject_explicit_infers(self):
        self.assertTrue(_validate_notice({"subject": "语文"}).subject_explicit)
        self.assertFalse(_validate_notice({"subject": "其他"}).subject_explicit)

    def test_group_fields_parsed(self):
        v = _validate_notice({
            "event": "语文默写", "section": "优秀", "is_summon": False,
            "subject": "语文", "subject_explicit": True,
        })
        self.assertEqual(v.event, "语文默写")
        self.assertEqual(v.section, "优秀")
        self.assertFalse(v.is_summon)


class KeepFirstSegmentTests(unittest.TestCase):
    def test_valid_substring_replaces(self):
        n = NS(original_text="第一段\n第二段", content_hash="old")
        _keep_first_segment(n, "第一段", "第一段\n第二段")
        self.assertEqual(n.original_text, "第一段")

    def test_paraphrase_keeps_full_text(self):
        n = NS(original_text="原文", content_hash="old")
        _keep_first_segment(n, "改写后的句子", "原文")
        self.assertEqual(n.original_text, "原文")

    def test_truncated_input_keeps_full_text(self):
        source = "甲" * 4001
        n = NS(original_text=source, content_hash="old")
        _keep_first_segment(n, "甲" * 100, source)
        self.assertEqual(n.original_text, source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
