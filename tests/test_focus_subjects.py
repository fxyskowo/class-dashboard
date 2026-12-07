"""专注科目识别：拼班课程名读取其中出现的所有已配置学科。python tests/test_focus_subjects.py"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.sources.classisland import classisland_source  # noqa: E402

ACADEMIC = {"语文", "数学", "英语", "物理", "化学", "生物", "政治", "历史", "地理"}


class FocusSubjectTests(unittest.TestCase):
    def setUp(self):
        self._orig = classisland_source._academic_subjects
        classisland_source._academic_subjects = lambda: set(ACADEMIC)

    def tearDown(self):
        classisland_source._academic_subjects = self._orig

    def test_combined_with_unrelated_id(self):
        self.assertEqual(
            classisland_source._focus_subjects("物理/历史（合班）3班"), ["物理", "历史"]
        )

    def test_two_subjects_no_separator(self):
        self.assertEqual(classisland_source._focus_subjects("语文数学A1"), ["语文", "数学"])

    def test_single(self):
        self.assertEqual(classisland_source._focus_subjects("物理"), ["物理"])

    def test_non_focus_marker(self):
        self.assertEqual(classisland_source._focus_subjects("周测物理"), [])

    def test_empty(self):
        self.assertEqual(classisland_source._focus_subjects(None), [])


if __name__ == "__main__":
    unittest.main()
