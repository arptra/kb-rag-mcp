import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def exercise(
    planner,
    app=ROOT / "app",
    complaint="По договору D-109 списали дважды",
    mode="base",
    **overrides,
):
    with tempfile.TemporaryDirectory() as work:
        root = Path(work).resolve()
        calls = root / "calls.jsonl"
        settings = root / "settings.json"
        config = root / "config.json"
        model = root / "silent-model"
        model.write_text(
            "#!/usr/bin/env python3\nimport sys\nif '--version' in sys.argv or '--help' in sys.argv:\n    print('model 1.0')\nelse:\n    sys.stdin.read()\n    print('{}')\n"
        )
        model.chmod(0o755)
        settings.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "audit": {
                            "command": sys.executable,
                            "args": [str(ROOT / "tests/chain_mcp.py"), str(calls), mode],
                        }
                    }
                }
            )
        )
        config.write_text(
            json.dumps(
                {
                    "cli": {"command": str(model)},
                    "mcp_settings": str(settings),
                    "memory": False,
                    "speculation": False,
                    "rounds": 2,
                    "planner": planner,
                    "data_mode": "test",
                    **overrides,
                }
            )
        )
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("INVESTIGATE_", "GIGACODE_", "QWEN_"))
        }
        env.update(HOME=str(root), INVESTIGATE_PIXEL_AGENTS="0")
        p = subprocess.run(
            [
                sys.executable,
                str(app),
                "--home",
                str(root / "cases"),
                "--config",
                str(config),
                "run",
                "--complaint",
                complaint,
            ],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=70,
            stdin=subprocess.DEVNULL,
        )
        if p.returncode:
            raise AssertionError((p.stdout + p.stderr)[-1500:])
        case = next((root / "cases").glob("*/state.sqlite"))
        with sqlite3.connect(case) as db:
            q = json.loads(db.execute("select data from questions").fetchone()[0])
            q["report"] = (case.parent / "report.md").read_text()
            q["invocations"] = dict(db.execute("select kind,count(*) from attempts group by kind"))
        return q, [json.loads(s) for s in calls.read_text().splitlines()] if calls.exists() else []


class Chain(unittest.TestCase):
    def test_silent_model(self):
        for planner in ("cost", "mcts"):
            with self.subTest(planner=planner):
                q, calls = exercise(planner)
                self.assertEqual(
                    calls,
                    [
                        ["find_contract", {"contractNumber": "D-109"}],
                        ["list_payments", {"contractId": "C-411"}],
                        ["get_attempts", {"paymentId": "P-123"}],
                    ],
                )
                self.assertEqual(q["operation"], "O-221")
                self.assertFalse(q.get("attempt"))
                self.assertEqual(q["status"], "частичный")
                self.assertEqual(len(q["data_path"]["binding"]["ids"]), 3)
                self.assertIn("reversalOf", q["missing"])
                self.assertIn("reversalOf", q["report"])
                self.assertEqual(
                    {c["id"] for c in q["diagnosis"]["candidates"][:2]}, {"dedup_key", "redelivery"}
                )
                self.assertIn("redelivery", q["diagnosis"]["signals"])
                self.assertIn("keys", q["diagnosis"]["signals"])
                self.assertIn("dedup_key", {c["id"] for c in q["diagnosis"]["candidates"]})

    def test_disabled_planner(self):
        q, calls = exercise("off")
        self.assertFalse(calls)
        self.assertFalse(q.get("operation"))
        self.assertEqual(q["status"], "частичный")

    def test_read_budget_is_enforced(self):
        q, calls = exercise("cost", join_budget=2)
        self.assertEqual(len(calls), 2)
        self.assertFalse(q.get("operation"))
        self.assertEqual(q["status"], "частичный")

    def test_sibling_payment_prevents_confirmation(self):
        q, calls = exercise("cost", mode="ambiguous")
        self.assertTrue(q["data_path"]["binding"]["ambiguous"])
        self.assertEqual([x[0] for x in calls], ["find_contract", "list_payments"])
        self.assertFalse(q["operation"])
        self.assertIn("однозначно", q["missing"])
        self.assertEqual(q["status"], "частичный")

    def test_new_posting_evidence_changes_next_question(self):
        outcomes = {}
        for mode in ("reversal", "posted"):
            q, calls = exercise("cost", mode=mode)
            self.assertEqual(len(calls), 5)
            self.assertEqual(
                {args["postingId"] for tool, args in calls if tool == "get_posting"},
                {"POST-91", "POST-92"},
            )
            self.assertEqual(q["status"], "частичный")
            self.assertTrue(q["data_path"]["posting_status_complete"])
            outcomes[mode] = q
        self.assertIn("сторно", outcomes["reversal"]["missing"])
        self.assertIn("idempotencyKey", outcomes["posted"]["missing"])
        self.assertIn("reversed", outcomes["reversal"]["diagnosis"]["signals"])
        self.assertNotIn("reversed", outcomes["posted"]["diagnosis"]["signals"])
