import os
import sys
import tempfile
import unittest
from pathlib import Path

from test_acceptance import ROOT

sys.path.insert(0, str(ROOT / "app"))
from investigator.verify_input import CHUNK_CHARS, MAX_BYTES, chunks, load_report


class VerifyInput(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def test_plain_text_preserves_numbers_and_masks_secrets(self):
        for suffix in ("md", "TXT"):
            with self.subTest(suffix=suffix):
                path = self.base / f"Отчёт 1.{suffix}"
                path.write_bytes(
                    "На 09:59 списали 1 209,31 ₽.\r\n\r\nоперация A-17\rtoken=private".encode(
                        "utf-8-sig"
                    )
                )
                self.assertEqual(
                    load_report(path),
                    "На 09:59 списали 1 209,31 ₽.\n\nоперация A-17\ntoken=[скрыто]",
                )
                self.assertIn(b"private", path.read_bytes())

    def test_html_reads_text_only(self):
        path = self.base / "report.html"
        path.write_text(
            "<head><title>ignore</title><style>ignore</style></head>"
            "<script>ignore</script><nav>ignore</nav><!-- ignore -->"
            "<div hidden><div>ignore</div>ignore</div>"
            "<p style='font-weight:bold;display: none'>ignore</p>"
            "<img hidden src='file:///ignore'><a href='https://ignore'>Источник</a>"
            "<p>Сумма &lt; 1<b>2</b>,30 ₽</p><p>Время 10:&#48;1<br>Дата 2026-12-21</p>"
            "<table><tr><td>A-17</td><td>450</td></tr></table>"
            "<div>token&#61;<b>private</b></div>",
            encoding="utf-8",
        )
        text = load_report(path)
        self.assertNotIn("ignore", text)
        self.assertNotIn("private", text)
        self.assertIn("Сумма < 12,30 ₽\n\nВремя 10:01\nДата 2026-12-21", text)
        self.assertIn("A-17 450", text)

    def test_example_brief(self):
        text = load_report(ROOT / "examples/brief.html")
        self.assertIn("09:59", text)
        self.assertIn("10:01", text)
        self.assertIn("Что предлагаем", text)
        self.assertNotIn("@media", text)

    def test_rejects_invalid_files_without_truncating(self):
        for name, body in (
            ("wrong.doc", b"text"),
            ("empty.md", b"\n  "),
            ("empty.html", b"<script>console.log(1)</script>"),
            ("truncated.html", b"<p>OK</p><script>hidden"),
            ("broken.txt", b"abc\xff"),
            ("binary.md", b"a\0b"),
            ("large.md", b"x" * (MAX_BYTES + 1)),
        ):
            with self.subTest(name=name):
                path = self.base / name
                path.write_bytes(body)
                with self.assertRaises(ValueError):
                    load_report(path)
        exact = self.base / "exact.txt"
        exact.write_bytes(b"x" * MAX_BYTES)
        self.assertEqual(len(load_report(exact)), MAX_BYTES)

    def test_rejects_non_regular_files(self):
        doc = self.base / "doc.txt"
        doc.write_text("line")
        paths = [self.base / n for n in ("dir.md", "link.md", "pipe.md")]
        paths[0].mkdir()
        paths[1].symlink_to(doc)
        os.mkfifo(paths[2])
        for path in paths:
            with self.subTest(path=path), self.assertRaises(ValueError):
                load_report(path)

    def test_chunks_keep_text_and_prefer_paragraphs(self):
        p = "начало " * 700 + "\n\n"
        text = p + "новый абзац " * 1000 + "\n" + "Я" * 16_000 + " конец"
        pieces = chunks(text)
        self.assertEqual(pieces[0], p)
        self.assertEqual("".join(pieces), text)
        self.assertTrue(all(0 < len(part) <= CHUNK_CHARS for part in pieces))
        short, long = "Введение\n\n", "первый абзац " * 500
        self.assertEqual(chunks(short + long), [short, long])
        self.assertEqual(chunks(""), [])
        self.assertEqual(chunks("a" * CHUNK_CHARS), ["a" * CHUNK_CHARS])
