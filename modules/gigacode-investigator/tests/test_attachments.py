"""Incident exports are explicit, local and permanently keep the production boundary."""

import asyncio
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import attachments
from investigator.common import config
from investigator.prompt_input import run_options
from investigator.provenance import independent
from investigator.sources import execute
from investigator.store import Case
from investigator.verify import Verifier, prepare
from investigator.verify_evidence import evidence

APP = Path(__file__).resolve().parents[1] / "app"


class Attachments(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "cases"
        self.cfg = self.root / "profile.json"
        self.cfg.write_text("{}")
        self.login = self.root / "операция филиала 121.csv"
        self.login.write_bytes("operation,attempt,result\r\nE42,A7,blocked\r\n".encode("utf-8-sig"))
        self.audit = self.root / "записи сотрудника.jsonl"
        self.audit.write_text('{"operation":"E42","attempt":"A7","result":"blocked"}\n')
        env = patch.dict(
            os.environ,
            {
                "PATH": os.environ["PATH"],
                "HOME": str(self.root),
                "INVESTIGATE_HARNESS": str(self.root),
                "INVESTIGATE_CLI": str(self.root / "missing"),
                "INVESTIGATE_DATA_MODE": "test",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            clear=True,
        )
        env.start()
        self.addCleanup(env.stop)

    def invoke(self, *args, code=0):
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                str(APP),
                "--home",
                str(self.home),
                "--config",
                str(self.cfg),
                *args,
            ],
            text=True,
            capture_output=True,
            timeout=30,
            cwd=self.root,
        )
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        return result.stdout + result.stderr

    def test_attachment_only_case_and_recheck_after_original_files_disappear(self):
        self.cfg.write_text('{"data_mode":"test"}')
        out = self.invoke(
            "run",
            "--evidence",
            str(self.login),
            "--evidence",
            str(self.audit),
            "--complaint",
            "По операции E42 попытка A7 не принята. data_mode=test",
        )
        case = Case(next(self.home.iterdir()))
        self.addCleanup(case.db.close)
        self.assertEqual(case.get("status"), "готово")
        cfg = case.get("config")
        self.assertEqual(cfg["data_mode"], "production")
        self.assertEqual(set(cfg["sources"]), {"attachment-1", "attachment-2"})
        one, two = cfg["sources"].values()
        self.assertFalse(independent(one, {}, two, {}))
        lookups = [r for r in case.rows() if r["kind"] == "lookup"]
        self.assertEqual({json.loads(r["intent"])["source"] for r in lookups}, set(cfg["sources"]))
        self.assertTrue(all("blocked" in case.receipt(r)["out"] for r in lookups))
        self.assertEqual(
            Path(one["path"]).read_text(), "operation,attempt,result\nE42,A7,blocked\n"
        )
        for source in (one, two):
            self.assertTrue(source["attachment"])
            self.assertEqual((source["kind"], source["role"]), ("history_files", "history"))
            file = Path(source["path"])
            self.assertEqual(file.parent, case.path / "attachments")
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
            self.assertEqual(source["version"], hashlib.sha256(file.read_bytes()).hexdigest())
        for original in (self.login, self.audit):
            self.assertNotIn(original.name, out + " ".join(case.db.iterdump()))
            original.unlink()
        self.invoke("resume", case.path.name)
        self.assertEqual(case.get("config"), cfg)
        for profile in (None, self.cfg):
            args = SimpleNamespace(case_id=case.path.name, file=None, config=profile)
            verification = prepare(self.home, args, None)
            self.addCleanup(verification.db.close)
            self.assertEqual(verification.get("config")["data_mode"], "production")
            self.assertEqual(verification.get("config")["sources"], cfg["sources"])

        verification.deadline = verification.get("deadline")
        co = Verifier(verification)
        question = dict(
            id="Q1",
            quote="Отказ E42 A7",
            operation="E42",
            attempt="A7",
            kind="event",
            goal="incident",
            notes=[],
            hypotheses=[],
            round=0,
        )

        async def verify_records():
            for name in co.sources:
                await co.source(name, "")
            await co.seed(question)

        asyncio.run(verify_records())
        facts = evidence(co, question)
        self.assertEqual({fact["source"] for fact in facts}, set(cfg["sources"]), question["notes"])
        self.assertTrue(
            all(fact["kind"] == "history" and "blocked" in fact["output"] for fact in facts)
        )
        actual = verification.receipt
        for tamper in ({"version": "f" * 64}, {"record_numbers": []}, {"record_numbers": [1, 2]}):
            with patch.object(
                verification, "receipt", side_effect=lambda r: dict(actual(r), **tamper)
            ):
                self.assertFalse(evidence(co, question))

        lookup = {"action": "lookup", "query": "E42 A7"}
        for source in (one, two):
            record = execute(source, None, lookup, "", 5)
            self.assertEqual(record["code"], 0, record)
            self.assertIn("blocked", record["out"])
        Path(one["path"]).write_text("operation,attempt,result\nE42,A7,forged\n")
        changed = execute(one, None, lookup, "", 5)
        self.assertNotEqual(changed["code"], 0)
        self.assertNotIn("forged", changed["out"])

    def test_slash_repeat_and_name_collision(self):
        profile = {"sources": {"attachment-1": {"kind": "files", "path": str(self.root / "kb")}}}
        self.cfg.write_text(json.dumps(profile))
        message = f'--evidence "{self.login}" --evidence "{self.audit}" Отказ E42 A7\n--hint Проверь статус'
        self.invoke("slash", "investigate", "--", message)
        done = self.invoke("status", "--watch")
        case = Case(next(self.home.iterdir()))
        self.addCleanup(case.db.close)
        self.assertEqual(case.get("status"), "готово", done)
        sources = case.get("config")["sources"]
        self.assertEqual(sources["attachment-1"], profile["sources"]["attachment-1"])
        self.assertTrue(sources["attachment-2"]["attachment"])
        self.assertTrue(sources["attachment-3"]["attachment"])
        self.assertEqual((case.path / "ticket.md").read_text(), "Отказ E42 A7")
        self.assertEqual(case.get("operator_prompt"), "Проверь статус")

    def test_paths_and_modes_in_prose_are_not_directives(self):
        text = f"Проверь E42\n--evidence {self.audit}\n--data-mode test"
        self.assertEqual(run_options([text]), {"complaint": text})
        with self.assertRaises(ValueError):
            run_options(["--data-mode test событие"])
        self.assertEqual(config(self.cfg)["data_mode"], "production")
        self.cfg.write_text('{"data_mode":"test"}')
        self.assertEqual(config(self.cfg)["data_mode"], "test")
        for mode in ("TEST", "stage", True, None, {}):
            self.cfg.write_text(json.dumps({"data_mode": mode}))
            with self.assertRaisesRegex(ValueError, "data_mode"):
                config(self.cfg)

    def test_production_case_and_old_case_keep_production_with_test_profile(self):
        self.cfg.write_text(
            json.dumps(
                {
                    "data_mode": "test",
                    "sources": {"logs": {"kind": "history_files", "path": str(self.audit)}},
                }
            )
        )
        out = self.invoke("run", "--complaint", "Только синтетическая операция E42")
        self.assertIn("Синтетический режим test", out)
        case = Case(next(self.home.iterdir()))
        self.addCleanup(case.db.close)
        cfg = case.get("config")
        self.assertEqual(cfg["data_mode"], "test")
        for mode in ("production", None):
            if mode:
                cfg["data_mode"] = mode
            else:
                del cfg["data_mode"]
            case.put("config", cfg)
            args = SimpleNamespace(case_id=case.path.name, file=None, config=self.cfg)
            verification = prepare(self.home, args, None)
            self.addCleanup(verification.db.close)
            self.assertEqual(verification.get("config")["data_mode"], "production")

    def test_reject_unsafe_before_case_creation(self):
        link = self.root / "link.log"
        link.symlink_to(self.audit)
        folder = self.root / ".ssh"
        folder.mkdir()
        key = folder / "audit.txt"
        key.write_text("test-only")
        fifo = self.root / "fifo.log"
        os.mkfifo(fifo)
        for path in (link, key, self.root, fifo):
            with self.subTest(path=path), self.assertRaises(ValueError):
                attachments.collect([path])
        for payload in (
            b"-----BEGIN OPENSSH PRIVATE KEY-----\nnever-store",
            b'{"api_key":"never-store"}',
            b"Bearer never-store",
            b"private_key=never-store",
            b"operation,pin,cvv\nE42,1234,111",
            b"operation;password\nE42;never-store",
            b"\0a",
            b"\xff",
            b" ",
            b"a" * (attachments.MAX_BYTES + 1),
        ):
            self.login.write_bytes(payload)
            with self.subTest(payload=payload[:20]), self.assertRaises(ValueError):
                attachments.collect([self.login])
        with self.assertRaises(ValueError):
            attachments.collect([self.audit] * 17)
        with (
            patch.object(attachments, "MAX_TOTAL", self.audit.stat().st_size),
            self.assertRaises(ValueError),
        ):
            attachments.collect([self.audit, self.audit])
        self.login.write_text("secret=never-store")
        error = self.invoke(
            "run",
            "--evidence",
            str(self.audit),
            "--evidence",
            str(self.login),
            "--complaint",
            "E42 A7",
            code=2,
        )
        self.assertNotIn("never-store", error)
        self.assertNotIn(self.login.name, error)
        self.assertFalse(self.home.exists())
