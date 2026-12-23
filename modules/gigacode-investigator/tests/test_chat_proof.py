"""One message to a confirmed incident, with a contradictory record on the stand."""

import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

from test_acceptance import ROOT, Harness, call

REQUEST = "Расследуй жалобу из ./BUG-123.md. Выгрузка из прода в ./snapshot.log"


def exercise():
    with tempfile.TemporaryDirectory() as work:
        root = Path(work).resolve()
        h = Harness(root)
        source = root / "history/trace.log"
        record = root / "snapshot.log"
        record.write_text(source.read_text())
        source.write_text("op=E42 attempt=A7 filter=blocked sha=" + "e" * 40)
        env = {
            "HOME": str(root / "user"),
            "PATH": os.environ["PATH"],
            "INVESTIGATE_CONFIG": str(h.cfg),
            "INVESTIGATE_HOME": str(h.home),
            "INVESTIGATE_PIXEL_AGENTS": "0",
        }
        install = call(
            [
                sys.executable,
                str(ROOT / "install.py"),
                "--bin-dir",
                str(root / ".gigacode/investigator-bin"),
                "--chat-project",
                str(root),
            ],
            env=env,
            cwd=root,
        )
        if install.returncode:
            raise AssertionError(install.stderr + install.stdout)
        settings = json.loads((root / ".gigacode/settings.json").read_text())
        cmd = settings["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]

        def message(text):
            event = {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "proof",
                "cwd": str(root),
                "prompt": text,
                "submitted_prompt": text,
            }
            result = call(cmd, shell=True, cwd=root, env=env, input=json.dumps(event))
            return json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]

        initial = message(REQUEST)
        name = re.search(r"Дело ([\w.-]+) · ", initial)
        if not name:
            raise AssertionError(initial)
        binary = root / ".gigacode/investigator-bin/investigate"
        end = time.monotonic() + 80
        while time.monotonic() < end:
            text = call([str(binary), "chat-read", name[1]], env=env, cwd=root)
            if " · готово" in text.stdout:
                break
        else:
            raise AssertionError(text.stderr + text.stdout)
        status = message("Что нашёл?")
        state = h.status()
        q = state["questions"][1]
        entries = [
            {
                "kind": row["kind"],
                "source": r["intent"]["source"],
                "id": r["id"],
                "out": r["out"],
                "code": r["code"],
                "version": r["version"],
                "args": r["intent"]["action"],
            }
            for row, r in h.journal()
            if row["q"] == "Q2" and row["kind"] in {"lookup", "read", "test"}
        ]
        return dict(
            prompt=REQUEST,
            case=state["case"],
            quote=q["quote"],
            mode=state["data_mode"],
            deployment=h.sha,
            ignored_record=source.read_text(),
            attached_record=record.read_text(),
            checks=entries,
            decision=q["decision"],
            chat=status.split("Дело " + name[1] + " · ", 1)[1].split("Отчёт · ", 1)[0].strip(),
        )


class ChatProof(unittest.TestCase):
    def test_from_message_to_confirmed_mechanism(self):
        proof = exercise()
        self.assertEqual(proof["mode"], "production")
        self.assertEqual(proof["decision"]["kind"], "incident")
        checks = proof["checks"]
        self.assertEqual({e["source"] for e in checks if e["kind"] == "lookup"}, {"attachment-1"})
        self.assertTrue(
            any(
                e["kind"] == "test"
                and e["version"] == proof["deployment"]
                and e["code"] == 0
                and "boundary=skipped" in e["out"]
                and "normal=applied" in e["out"]
                for e in checks
            )
        )
        self.assertIn(proof["deployment"], proof["decision"]["history"]["quote"])
        self.assertIn(proof["decision"]["summary"], proof["chat"])
        self.assertNotIn("filter=blocked", proof["chat"])
        self.assertIn(proof["decision"]["evidence"], proof["chat"])
