"""The chat command must pass literal text to the case, even with no working model."""

import asyncio
import contextlib
import io
import os
import re
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import cli
from investigator.prompt_input import run_options

ROOT = Path(__file__).resolve().parents[1]


class PromptInput(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.ticket = self.root / "Ошибка 2.md"
        self.ticket.write_text("Не зачислен платёж.\nВторая строка.")

    def invoke(self, text):
        template = (ROOT / "investigate.md").read_text()
        self.assertEqual(template.count("{{args}}"), 1)
        (line,) = re.findall(r"^!\{(.*)\}$", template, re.M)
        argv = shlex.split(line.replace("{{args}}", shlex.quote(text)))
        argv[1:1] = ["--home", str(self.root / "cases")]
        cfg = {"sources": {"workspace": {"kind": "git"}}, "workers": 1, "case_seconds": 30}
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        with (
            patch.object(sys, "argv", argv),
            patch.dict(os.environ, INVESTIGATE_SSH_KEY=""),
            patch.object(cli, "config", return_value=cfg) as config,
            patch.object(cli, "launch_background") as launch,
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(cli.main(), 0)
        launch.assert_called_once()
        case = launch.call_args.args[0]
        self.addCleanup(case.db.close)
        self.assertIn(case.path.name, out.getvalue())
        return case, config.call_args.args[1]

    def test_literal_complaint_with_links_and_shell_syntax(self):
        marker = self.root / "marker"
        complaint = (
            "https://jira.example/browse/A-3\n"
            f"Проверь 'a b' $(touch {marker}) | cat; $HOME\n"
            "  src/App.java:12 --config ./other.json"
        )
        case, repo = self.invoke(complaint + "\n--hint Проверь audit\nи граф")
        self.assertEqual((case.path / "ticket.md").read_text(), complaint)
        self.assertEqual(case.get("operator_prompt"), "Проверь audit\nи граф")
        self.assertIsNone(repo)
        self.assertFalse(marker.exists())

    def test_file_repo_key_and_multiline_prompt(self):
        key = self.root / "test key"
        key.write_text("SAMPLE")
        repo = self.root / "workspace 2"
        (repo / ".git").mkdir(parents=True)
        text = (
            f'--ssh-key "{key}" --repo "{repo}" --ticket "{self.ticket}" '
            "--hint Проверь PaymentHandler\nMCP audit token=PRIVATE"
        )
        case, repo_arg = self.invoke(text)
        self.assertEqual(repo_arg, repo)
        self.assertEqual(case.get("config")["sources"]["workspace"]["checks"], {})
        self.assertEqual(case.ssh_key, str(key))
        self.assertEqual((case.path / "ticket.md").read_text(), self.ticket.read_text())
        self.assertIn("PaymentHandler\nMCP audit", case.get("operator_prompt"))
        self.assertNotIn("PRIVATE", case.get("operator_prompt"))
        self.assertNotIn(str(key), " ".join(case.db.iterdump()))

    def test_bare_file_and_ordinary_links(self):
        for prefix in ("", "@"):
            opts = run_options([f"{prefix}{self.ticket}\nПроверь src/Service.java"])
            self.assertEqual(opts, {"ticket": self.ticket, "hint": "Проверь src/Service.java"})
        inline = run_options([f'"{self.ticket}" --hint Проверь PaymentHandler'])
        self.assertEqual(inline, {"ticket": self.ticket, "hint": "Проверь PaymentHandler"})
        for text in (
            "https://jira.example/ticket.md",
            f"Проверь {self.ticket}",
            "src/A.java",
            "---\nBUG-1",
        ):
            self.assertEqual(run_options([text]), {"complaint": text})

    def test_reject_unsafe_input_before_start(self):
        link = self.root / "linked.md"
        link.symlink_to(self.ticket)
        for text in (
            "",
            "--config /tmp/conf.json",
            "--repo https://host/repo.git текст",
            "--ticket /dev/null",
            f"--ticket {link}",
            "Жалоба\n--ssh-key /tmp/key",
            "-----BEGIN OPENSSH PRIVATE KEY-----\nSAMPLE",
            f'--ticket "{self.ticket}" --hint Прочитай ~/.ssh/id_rsa',
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                run_options([text])

    def test_missing_model_still_enters_coordinator(self):
        state = {"config": {"cli": {"command": str(self.root / "missing")}, "sources": {"db": {}}}}
        case = Mock()
        case.get.side_effect = state.get
        case.put.side_effect = state.__setitem__
        with (
            patch.object(cli, "Coordinator") as coordinator,
            patch.object(cli, "heartbeat", AsyncMock()),
        ):
            coordinator.return_value.run = AsyncMock()
            asyncio.run(cli.work(case))
            coordinator.return_value.run.assert_awaited_once()
        self.assertIn("не найден", state["cli_unavailable"])
        self.assertNotIn("cli_version", state)
