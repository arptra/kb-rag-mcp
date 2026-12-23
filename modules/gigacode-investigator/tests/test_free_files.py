"""Only labelled local workspace files may enter a case from prose."""

import contextlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator.prompt_input import run_options


class FreeFiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "workspace"
        self.root.mkdir()
        self.enterContext(contextlib.chdir(self.root))
        (self.root / "lending" / ".git").mkdir(parents=True)
        for name in ("BUG.md", "events.jsonl", "payments.csv", "ticket 1.md", "log 2.log"):
            (self.root / name).write_text("operation=E42 attempt=A7")
        (self.root.parent / "outside.csv").write_text("outside")

    def test_explicit_natural_mentions(self):
        result = run_options(
            [
                "Разберись, почему списали дважды. Выгрузка ./payments.csv, логи ./events.jsonl. Проверь код в ./lending"
            ]
        )
        self.assertEqual(
            result,
            {
                "complaint": "Разберись, почему списали дважды.",
                "evidence": [self.root / "payments.csv", self.root / "events.jsonl"],
                "repo": self.root / "lending",
            },
        )
        result = run_options(["Расследуй жалобу из ./BUG.md, выгрузка из прода в ./payments.csv"])
        self.assertEqual(result["ticket"], self.root / "BUG.md")
        self.assertEqual(result["evidence"], [self.root / "payments.csv"])
        self.assertNotIn("warnings", result)

    def test_local_references_and_whitespace(self):
        text = (
            'Тикет: @"ticket 1.md"\nЛоги «./log 2.log»\n'
            "Выгрузка @payments.csv. Выгрузка payments.csv.\n"
            "Проверь код в lending.\nПроверь E42 и попытку A7."
        )
        opts = run_options([text])
        self.assertEqual(
            opts,
            {
                "ticket": self.root / "ticket 1.md",
                "hint": "Проверь E42 и попытку A7.",
                "evidence": [self.root / "log 2.log", self.root / "payments.csv"],
                "repo": self.root / "lending",
            },
        )
        self.assertEqual(
            run_options(["Логи events.jsonl"])["complaint"], "Проверь приложенные записи."
        )

    def test_filenames_with_spaces_keep_unrelated_context(self):
        opts = run_options(
            ["Событие E42 не пришло. Логи ./log 2.log. Проверь код в папке ./lending"]
        )
        self.assertEqual(
            opts,
            {
                "complaint": "Событие E42 не пришло.",
                "evidence": [self.root / "log 2.log"],
                "repo": self.root / "lending",
            },
        )
        plain = "Логи ./log 2.log не открылись. Код 42."
        self.assertEqual(run_options([plain]), {"complaint": plain})

    def test_invalid_or_hidden_paths_keep_the_complaint(self):
        hidden = self.root / ".private"
        hidden.mkdir()
        (hidden / "export.csv").write_text("secret")
        (self.root / "symlink.csv").symlink_to(self.root / "payments.csv")
        (self.root / "link").symlink_to(self.root)
        (self.root / "fork").mkdir()
        (self.root / "fork/.git").symlink_to(self.root / "lending/.git")
        (self.root / "bad.csv").write_text("password=never-show")
        os.link(self.root.parent / "outside.csv", self.root / "hardlink.csv")
        for phrase in (
            "Выгрузка ./missing.csv",
            "Тикет @lost.md",
            "Логи ../outside.csv",
            "Выгрузка @.private/export.csv",
            "Логи ./symlink.csv",
            "Выгрузка ./hardlink.csv",
            "Логи ./link/payments.csv",
            "Проверь код в ./fork",
            "Логи ./bad.csv",
            "Тикет ~/.ssh/id_rsa",
            f"Логи {self.root.parent}/outside.csv",
        ):
            with self.subTest(phrase=phrase):
                result = run_options(["Платёж E42 списан дважды. " + phrase])
                self.assertEqual(set(result), {"complaint", "warnings"})
                self.assertTrue(result["warnings"])
                self.assertEqual(result["complaint"], "Платёж E42 списан дважды.")
                self.assertNotIn("never-show", str(result))
                self.assertNotIn("outside.csv", str(result))
        result = run_options(["Выгрузка ./missing.csv, логи ./payments.csv. Платёж E42 не принят."])
        self.assertEqual(result["evidence"], [self.root / "payments.csv"])
        self.assertEqual(result["complaint"], "Платёж E42 не принят.")
        self.assertTrue(result["warnings"])

    def test_quotes_code_sql_and_commands_do_not_open_files(self):
        for text in (
            "Просто упоминание ./events.jsonl, ./payments.csv",
            "Приложение не открывает файл ./BUG.md",
            "Не читай логи ./events.jsonl.",
            "В журнале было «Списано. Логи ./events.jsonl. Тикет ./BUG.md»",
            '"Тикет ./BUG.md"',
            "SELECT 'условие. Выгрузка ./payments.csv.' FROM audit",
            "SELECT 1, логи ./events.jsonl",
            "```text\nЛоги ./events.jsonl\n```",
            "> Выгрузка ./payments.csv",
            "/*\nЛоги ./events.jsonl\n*/",
            "    Логи ./events.jsonl",
            "Ошибка. `Выгрузка ./payments.csv`.",
            "echo 'текст. Выгрузка ./payments.csv.'",
            "Логи ./events.jsonl; touch marker",
            "Выгрузка $(touch marker).csv",
            "См. https://host/tickets/BUG.md",
        ):
            with self.subTest(text=text), patch("investigator.attachments.collect") as read:
                self.assertEqual(run_options([text]), {"complaint": text})
                read.assert_not_called()
        self.assertFalse(Path("marker").exists())

    def test_explicit_controls_remain_literal(self):
        text = "Отказ E42. Логи ./events.jsonl"
        self.assertEqual(run_options(["--complaint " + text]), {"complaint": text})
        self.assertEqual(
            run_options(["--ticket ./BUG.md --hint " + text]),
            {"ticket": Path("BUG.md"), "hint": text},
        )
        with self.assertRaises(ValueError):
            run_options(["Проблема. Логи ./events.jsonl\n--ssh-key ./checkout"])
