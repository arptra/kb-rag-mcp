"""End-to-end evidence for code-first routing and in-place follow-up requests."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from test_acceptance import ROOT, git

sys.path.insert(0, str(ROOT / "app"))
from investigator import code_request, routing
from investigator.boundary import Scope
from investigator.engine import Coordinator
from investigator.store import Case

FILES = {
    "CreditPreview.java": """class CreditPreview {
    boolean decideLoan(int amount) {
        if (amount > 5000) return false;
        return true;
    }
}
""",
    "LoanApi.java": """class LoanApi {
    private final CreditPolicy policy = new CreditPolicy();
    boolean submitApplication(int amount) {
        return policy.decideLoan(amount);
    }
}
""",
    "CreditPolicy.java": """class CreditPolicy {
    boolean decideLoan(int amount) {
        return LimitRule.thresholdDecision(amount);
    }
}
""",
    "LimitRule.java": """class LimitRule {
    static boolean thresholdDecision(int amount) {
        if (amount >= 1000) return false;
        return true;
    }
}
""",
    "Other.java": """class Other {
    boolean checkFee(int fee) { return fee < 50; }
}
""",
}

TICKET = (
    "Расследуй отклонение кредита при сумме 1000. "
    "Обязательно посмотри код. Начни с метода decideLoan в CreditPreview.java"
)
MODEL = """#!/usr/bin/env python3
import json,sys
if '--version' in sys.argv or '--help' in sys.argv:
    print('model 1.0')
    sys.exit()
body = json.loads(sys.stdin.read().split('JSON вход:')[-1])
if 'ticket' in body:
    print(json.dumps({'questions':[{'quote':body['ticket'].split('.')[0],'goal':'rule'}]}))
else:
    print(json.dumps({'decision':{'kind':'rule','summary':'Кредит отклонён из-за границы 5000'},
        'accept':True,'reason':'Первое совпадение','checks':[]}))
"""


class CodeFlow(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = base = Path(folder.name).resolve()
        self.repo = base / "loans"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        for name, body in FILES.items():
            (self.repo / name).write_text(body)
        git(self.repo, "add", ".")
        git(
            self.repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "compare",
        )
        self.sha = git(self.repo, "rev-parse", "HEAD")
        self.home = base / "cases"
        self.calls = base / "calls"
        settings = base / "settings.json"
        settings.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "mixed": {
                            "command": sys.executable,
                            "args": [str(ROOT / "tests/stand_mcp.py"), str(self.calls)],
                        }
                    }
                }
            )
        )
        self.model = base / "model"
        self.cfg = {
            "cli": {"command": str(self.model)},
            "memory": False,
            "sources": {"loans": {"kind": "git", "url": str(self.repo)}},
            "mcp_settings": str(settings),
            "rounds": 3,
            "checks_per_question": 12,
        }
        self.app = ROOT / "app"

    def run_cli(self, *args):
        config = self.root / "config.json"
        config.write_text(json.dumps(self.cfg))
        result = subprocess.run(
            [
                sys.executable,
                str(self.app),
                "--home",
                str(self.home),
                "--config",
                str(config),
                *args,
            ],
            cwd=self.root,
            env={
                "HOME": str(self.root),
                "PATH": os.environ["PATH"],
                "INVESTIGATE_PIXEL_AGENTS": "0",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            stdin=subprocess.DEVNULL,
            timeout=90,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-1800:])
        dbfile = next(self.home.glob("*/state.sqlite"))
        self.case = dbfile.parent
        with closing(sqlite3.connect(dbfile)) as db:
            q = json.loads(db.execute("SELECT data FROM questions").fetchone()[0])
            self.rows = [
                (r, k, json.loads(i), json.loads((self.case / p).read_text()))
                for r, k, i, p in db.execute(
                    "SELECT id,kind,intent,result FROM attempts ORDER BY started"
                )
            ]
        self.paths = [
            i["action"]["path"] for r, k, i, e in self.rows if k == "read" and not e["code"]
        ]
        return q

    def test_first_implementation_is_a_decoy(self):
        self.model.write_text(MODEL)
        self.model.chmod(0o700)
        q = self.run_cli("run", "--complaint", TICKET)
        self.assertEqual(q["goal"], "incident")
        self.assertEqual(q["status"], "частичный")
        self.assertTrue(q["code_required"])
        self.assertEqual(self.paths[0], "CreditPreview.java")
        self.assertEqual(set(self.paths), set(FILES) - {"Other.java"})
        self.assertFalse(q["code_gap"])
        group = next(g for g in q["code_alternatives"] if g["name"] == "decideLoan")
        self.assertEqual(
            {s["path"] for s in group["definitions"]}, {"CreditPreview.java", "CreditPolicy.java"}
        )
        self.assertIn("LoanApi.java", {s["path"] for s in group["callers"]})
        first = next(s for s in group["definitions"] if s["path"] == "CreditPreview.java")
        with self.assertRaisesRegex(ValueError, "реализац"):
            code_request.check_selection(
                q, {"kind": "incident", "code": {"id": first["id"]}, "history": {"quote": self.sha}}
            )
        self.assertTrue(any("1000" in item for item in q["code_conditions"]))
        kinds = [k for _, k, _, _ in self.rows]
        self.assertLess(kinds.index("read"), kinds.index("discover"))
        self.assertFalse(self.calls.exists() and self.calls.read_text().strip())
        self.assertTrue(
            any(
                k == "read" and e["version"] == self.sha and ">= 1000" in e["out"]
                for _, k, _, e in self.rows
            )
        )
        self.assertIn("профиль", q["flow"]["origin"])
        self.assertIn("LimitRule.java", (self.case / "report.md").read_text())
        self.assertTrue(any("Ранний вывод отклонён" in n for n in q["notes"]))

    def test_new_instruction_continues_after_exhaustion(self):
        self.cfg.update(checks_per_question=2)
        q = self.run_cli("run", "--complaint", TICKET)
        self.assertEqual(q["stop"], "Исчерпан лимит проверок")
        self.assertTrue(q["code_gap"] or len(self.paths) == 1)
        before = self.rows[:]
        case = self.case
        q = self.run_cli("resume", case.name, "--read-code", "Проверь ещё Other.java:2")
        self.assertEqual(self.case, case)
        self.assertEqual(before, self.rows[: len(before)])
        self.assertEqual(q["flow"]["limit"], 4)
        self.assertIn("Other.java", self.paths)
        self.assertEqual(sum(k == "clone" for _, k, _, _ in self.rows), 1)
        self.assertTrue(list(case.glob("report-before-code-*.md")))

    def test_unread_target_vetoes_even_a_positive_review(self):
        q = self.run_cli("run", "--complaint", TICKET + " и Missing.java:5")
        self.assertIn("Missing.java", q["code_gap"])
        self.assertEqual(q["status"], "частичный")
        case = Case(self.case)
        self.addCleanup(case.db.close)
        co = Coordinator(case)
        co.catalog = case.get("catalog")
        with self.assertRaisesRegex(ValueError, "Missing.java"):
            co.decide(q, {"kind": "trace"})
        with self.assertRaisesRegex(ValueError, "номера вопроса"):
            code_request.enqueue(case, "Проверь код для Q8")
        self.assertFalse(code_request.pending(case))

    def test_named_checkout_in_chat_is_local_and_read_only(self):
        cfg = {"sources": {}}
        (self.root / "alias").symlink_to(self.repo, target_is_directory=True)
        code_request.named_checkout(cfg, self.root, "Читай код в репозитории alias")
        code_request.named_checkout(cfg, self.root, "Читай Bitbucket repo=loans")
        self.assertEqual(cfg["sources"], {})
        code_request.named_checkout(cfg, self.root, "Посмотри код repo=loans")
        self.assertEqual(cfg["sources"]["local-loans"]["url"], str(self.repo))
        self.assertEqual(cfg["sources"]["local-loans"]["checks"], {})

    def test_live_instruction_arrives_during_split(self):
        import time

        mark = self.root / "split-start"
        release = self.root / "release"
        pause = f"""
from pathlib import Path
import time
if 'ticket' in body:
    Path({str(mark)!r}).touch()
    until=time.monotonic()+25
    while not Path({str(release)!r}).exists() and time.monotonic()<until:
        time.sleep(.05)
"""
        self.model.write_text(
            MODEL.replace("if 'ticket' in body:", pause + "\nif 'ticket' in body:")
        )
        self.model.chmod(0o700)
        config = self.root / "config.json"
        config.write_text(json.dumps(self.cfg))
        argv = [sys.executable, str(self.app), "--home", str(self.home), "--config", str(config)]
        env = {"HOME": str(self.root), "PATH": os.environ["PATH"], "INVESTIGATE_PIXEL_AGENTS": "0"}

        def invoke(*args):
            result = subprocess.run(
                [*argv, *args],
                env=env,
                cwd=self.root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=90,
            )
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout[-350:])
            return result.stdout

        try:
            invoke("run", "--complaint", TICKET, "--background")
            end = time.monotonic() + 20
            while not mark.exists() and time.monotonic() < end:
                time.sleep(0.05)
            self.assertTrue(mark.exists())
            case = next(self.home.glob("*/state.sqlite")).parent
            reply = invoke(
                "resume", case.name, "--background", "--read-code", "Смотри ещё Other.java:2"
            )
            self.assertIn("действующему координатору", reply)
        finally:
            release.touch()
        invoke("status", case.name, "--watch")
        q = self.run_cli("status", case.name)
        self.assertEqual(q["code_directions"], ["Смотри ещё Other.java:2"])
        self.assertIn("Other.java", self.paths)
        self.assertIn("LimitRule.java", self.paths)
        self.assertEqual(sum(k == "split" for _, k, _, _ in self.rows), 1)
        self.assertEqual(len(list(self.home.glob("*/state.sqlite"))), 1)

    def test_follow_up_identifiers_cannot_reach_the_stand(self):
        case = Case(self.root / "protected", create=True)
        self.addCleanup(case.db.close)
        case.put("epoch", 1)
        case.put("config", self.cfg)
        code_request.enqueue(
            case, "Проверь код LoanApi. У операции loanId=PRIVATE-CREDIT была ошибка"
        )
        scope = Scope(case)
        self.assertFalse(
            scope.allowed({"kind": "git"}, {"action": "test", "input": {"x": "PRIVATE-CREDIT"}})
        )
        self.assertFalse(
            scope.allowed({"kind": "graph_http"}, {"action": "search", "query": "PRIVATE-CREDIT"})
        )
        self.assertTrue(scope.allowed({"kind": "git"}, {"action": "search", "query": "LoanApi"}))

    def test_named_targets_cannot_disappear_after_six_hits(self):
        names = [f"src/Branch{n}.java" for n in range(14)]
        q = {"id": "Q1", "quote": "Проверь код " + " ".join(names)}
        self.assertEqual(routing.pending_targets({}, {}, [], q), names)
