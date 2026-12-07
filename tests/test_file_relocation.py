"""文件重定位：归档/移动到子目录后按文件名找回。python tests/test_file_relocation.py"""
from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.models import Attachment  # noqa: E402
from app.processing.files import locate_attachment_file  # noqa: E402


class LocateAttachmentFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, rel: str, data: bytes) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def test_single_match_in_subfolder(self):
        target = self._write("英语/作业.docx", b"hello")
        found = locate_attachment_file(self.root, "作业.docx")
        self.assertEqual(found, target)

    def test_glob_special_chars_filename(self):
        # 文件名含 glob 特殊字符，必须按字符串相等命中，不能被 rglob 模式误判
        name = "T)OP{S9GX802P~N_`D}TIM5 [x](1)%4.jpg"
        target = self._write(f"英语/{name}", b"img")
        self.assertEqual(locate_attachment_file(self.root, name), target)

    def test_disambiguate_by_size(self):
        self._write("语文/题目.docx", b"short")
        target = self._write("英语/题目.docx", b"much longer content")
        found = locate_attachment_file(self.root, "题目.docx", size=len(b"much longer content"))
        self.assertEqual(found, target)

    def test_disambiguate_by_hash(self):
        a = self._write("语文/答案.pdf", b"aaa")
        b = self._write("英语/答案.pdf", b"bbbb")
        sha_b = hashlib.sha256(b"bbbb").hexdigest()
        found = locate_attachment_file(self.root, "答案.pdf", sha=sha_b)
        self.assertEqual(found, b)
        self.assertNotEqual(found, a)

    def test_ambiguous_without_size_or_hash_returns_none(self):
        self._write("语文/同名.txt", b"1")
        self._write("英语/同名.txt", b"1")
        self.assertIsNone(locate_attachment_file(self.root, "同名.txt"))

    def test_not_found_returns_none(self):
        self._write("英语/别的.docx", b"x")
        self.assertIsNone(locate_attachment_file(self.root, "缺失.docx"))

    def test_root_not_dir_returns_none(self):
        self.assertIsNone(locate_attachment_file(self.root / "nope", "a.txt"))


class RedownloadFallbackTests(unittest.TestCase):
    """文件确实丢失时：QQ 附件保留的 source_path 可重新落盘；无元数据返回 None。"""

    def setUp(self):
        import app.sources.qq as qqmod

        self.qqmod = qqmod
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._orig_root = qqmod.get_file_root
        qqmod.get_file_root = lambda: str(self.root)
        self.src = qqmod.QqSource.__new__(qqmod.QqSource)
        self.src.access_token = ""
        self.src.http_url = "http://127.0.0.1:0"

    def tearDown(self):
        self.qqmod.get_file_root = self._orig_root
        self.tmp.cleanup()

    def test_missing_file_recovers_from_source_path(self):
        src = self.root / "Orig" / "作业.docx"
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_bytes(b"payload")

        a = Attachment(
            source="qq",
            file_path=str(self.root / "丢失的.docx"),
            file_name="作业.docx",
            pending=False,
            source_path=str(src),
        )
        resolved = self.src.resolve_pending_file(None, a)
        self.assertIsNotNone(resolved)
        self.assertTrue(resolved.is_file())
        self.assertEqual(resolved.read_bytes(), b"payload")
        self.assertFalse(a.pending)
        self.assertEqual(a.file_path, str(resolved))

    def test_missing_file_without_metadata_returns_none(self):
        a = Attachment(
            source="qq",
            file_path=str(self.root / "nope.docx"),
            file_name="nope.docx",
            pending=False,
        )
        self.assertIsNone(self.src.resolve_pending_file(None, a))


if __name__ == "__main__":
    unittest.main(verbosity=2)
