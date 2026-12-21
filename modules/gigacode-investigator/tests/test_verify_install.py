"""Exercise the installed command, actual read-only file searches and their receipts."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from test_acceptance import ROOT, Harness, call
from verify_cli import CAUSE, EXCEPTION, FALSE, MISSING, TRUE


class VerifyInstall(unittest.TestCase):
    def check_report(self, report, *, reject=False, skip_counter=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        h = Harness(root)
        kb = root / "kb"
        (kb / "rule.md").write_text("Платежи вносят ежемесячно.\n" + TRUE)
        (kb / "calendar.md").write_text(EXCEPTION)
        # Intentionally inside a searched source to guard against circular citations.
        target = kb / "отчёт клиента.md"
        target.write_text(report)
        marker = root / "test-was-run"
        cfg = json.loads(h.cfg.read_text())
        cfg["sources"] = {k: cfg["sources"][k] for k in ("service", "specs")}
        cfg["sources"]["service"]["checks"]["fixture"] = [
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(marker)!r}).touch()",
        ]
        cfg["cli"] = {"command": sys.executable, "args": [str(ROOT / "tests/verify_cli.py")]}
        (root / "mcp.json").write_text('{"mcpServers": {}}')
        cfg["mcp_settings"] = str(root / "mcp.json")
        h.cfg.write_text(json.dumps(cfg))
        log = root / "roles.jsonl"
        env = dict(
            os.environ,
            VERIFY_LOG=str(log),
            VERIFY_REJECT="yes" if reject else "no",
            SKIP_COUNTER="yes" if skip_counter else "no",
            INVESTIGATE_PIXEL_AGENTS="0",
        )
        result = call([*h.base_cmd, "verify", "--file", str(target)], env=env, cwd=root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((root / "commands/investigate-verify.md").is_file())
        self.assertFalse(marker.exists())
        self.assertEqual(target.read_text(), report)
        [folder] = (h.home / ".verifications").glob("verify-*")
        self.assertFalse((folder / "experience.json").exists())
        phases = [json.loads(line) for line in log.read_text().splitlines()]
        data = json.loads((folder / "verify.json").read_text())
        return folder, {c["quote"]: c for c in data["claims"]}, phases

    def test_external_report_requires_fresh_sources_and_countersearch(self):
        folder, claims, phases = self.check_report("\n\n".join((FALSE, MISSING, TRUE)))
        self.assertEqual(claims[FALSE]["status"], "contradicted")
        self.assertEqual(claims[TRUE]["status"], "supported")
        self.assertEqual(claims[MISSING]["status"], "unknown")
        self.assertEqual(claims[MISSING]["evidence"], [])
        self.assertIn(["support", FALSE], phases)
        self.assertIn(["challenge", FALSE], phases)
        self.assertIn(["critic", FALSE], phases)
        actions = [
            json.loads(path.read_text())["intent"].get("action", {})
            for path in (folder / "evidence").glob("*.json")
        ]
        self.assertFalse(any(action.get("action") == "test" for action in actions))
        self.assertIn("ежемесячно", [action.get("query") for action in actions])
        [item] = claims[FALSE]["evidence"]
        self.assertEqual(item["side"], "against")
        self.assertEqual(item["quote"], EXCEPTION)
        link = f"evidence/{item['id']}.json"
        receipt = json.loads((folder / link).read_text())
        self.assertEqual(receipt["intent"]["action"]["query"], "выходной")
        self.assertIn(EXCEPTION, receipt["out"])
        for name in ("verify.html", "verify.md"):
            text = (folder / name).read_text()
            self.assertIn("Опровергнуто", text)
            self.assertIn(EXCEPTION, text)
            self.assertIn(link, text)

    def test_read_mcp_and_clone_code_matching_the_operation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            h = Harness(root)
            cfg = json.loads(h.cfg.read_text())
            cfg["sources"] = {k: cfg["sources"][k] for k in ("service", "audit")}
            cfg["cli"] = {"command": sys.executable, "args": [str(ROOT / "tests/verify_cli.py")]}
            cfg["mcp_settings"] = str(root / "mcp.json")
            (root / "stand.json").write_text("{}")
            (root / "mcp.json").write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "corp-kb": {
                                "command": sys.executable,
                                "args": [
                                    str(ROOT / "tests/discovery_mcp.py"),
                                    "corp-kb",
                                    str(root),
                                ],
                            }
                        }
                    }
                )
            )
            h.cfg.write_text(json.dumps(cfg))
            path = root / "conclusion.html"
            path.write_text(f"<h1>{CAUSE}</h1>")
            result = call([*h.base_cmd, "verify", str(path)])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            [folder] = (h.home / ".verifications").glob("verify-*")
            [claim] = json.loads((folder / "verify.json").read_text())["claims"]
            self.assertEqual(claim["status"], "supported", claim)
            self.assertIn("corp-kb", [e["source"] for e in claim["evidence"]])
            self.assertEqual(
                next(e["version"] for e in claim["evidence"] if e["kind"] == "code"), h.sha
            )
            self.assertTrue((folder / "repos/1/service/subscription.py").is_file())
            self.assertFalse((folder / "repos/1/service/isolated-diagnostic.txt").exists())

    def test_empty_countersearch_cannot_confirm(self):
        _, claims, _ = self.check_report(TRUE, skip_counter=True)
        self.assertEqual(claims[TRUE]["status"], "unknown")
        self.assertIn("альтернативы", claims[TRUE]["reason"])

    def test_critic_can_withhold_confirmation(self):
        _, claims, phases = self.check_report(TRUE, reject=True)
        self.assertIn(["critic", TRUE], phases)
        self.assertIn(["follow_up", TRUE], phases)
        self.assertEqual(claims[TRUE]["status"], "unknown")
