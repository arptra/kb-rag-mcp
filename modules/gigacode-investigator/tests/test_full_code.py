"""A real Git checkout and CLI with deterministic, intentionally unreliable model workers."""

import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing

import test_code_flow as fixture
import test_initiative
from investigator import chat, graph_agent, repo_sweep

MODEL = """#!/usr/bin/env python3
import json,sys
from pathlib import Path
if '--version' in sys.argv or '--help' in sys.argv:
    print('model 1.0')
    sys.exit()
body=json.loads(sys.stdin.read().split('JSON вход:')[-1])
if 'ticket' in body:
    print(json.dumps({'questions':[{'quote':body['ticket'].split('.')[0],'goal':'rule'}]}))
elif 'scan_packet' in body:
    reviews=[]
    for row in body['scan_packet']:
        target = row['path'].endswith("LimitRule.java")
        i = next((i for i,line in enumerate(row['lines']) if ">= 1000" in line),0)
        quote = row['lines'][i]
        if target and Path(__file__).with_suffix('.reject').exists():
            quote='THIS LINE WAS INVENTED'
        reviews.append(dict(key=row['key'],line=row['start']+i,quote=quote,why='threshold' if target else 'delegation',
                       check='compare 999, 1000 and 1001',verdict='candidate' if target else 'exclude'))
    print(json.dumps(dict(reviews=reviews)))
elif 'code_graph' in body and 'specialist' not in body and 'active_phase' not in body:
    print(json.dumps(dict(graph_queries=[dict(tool='callers',term='thresholdDecision',source='loans')],decision={'kind':'rule'})))
else:
    print('{}')
"""
TICKET = "Расследуй отказ по кредиту при сумме 1000. Проверь весь репозиторий. Начни с метода decideLoan."


class FullCode(unittest.TestCase):
    def setUp(self):
        self.h = h = fixture.CodeFlow()
        h.setUp()
        self.addCleanup(h.doCleanups)
        h.cfg.update(rounds=2, speculation=False)
        h.cfg.pop("mcp_settings")
        h.model.write_text(MODEL)
        h.model.chmod(0o700)

    def tool(self, *args, stdin=""):
        h = self.h
        return subprocess.run(
            [sys.executable, str(h.app), "--home", str(h.home), *args],
            cwd=h.root,
            input=stdin,
            text=True,
            capture_output=True,
            timeout=20,
            check=True,
            env=dict(os.environ, HOME=str(h.root)),
        ).stdout

    def test_many_namesakes_and_last_guard(self):
        h = self.h
        for i in range(351):
            folder = h.repo / f"api{i // 50}" / "src" / "main" / "java"
            folder.mkdir(exist_ok=True, parents=True)
            op = ">=" if i == 350 else ">"
            (folder / f"Loan{i:03}.java").write_text(
                f"class Loan{i:03} implements LoanRule {{\n boolean decideLoan(int amount) {{\n"
                f"  if (amount {op} 2000) return false;\n  return true;\n }}\n}}\n"
            )
        (h.repo / "README.md").write_text("Example")
        fixture.git(h.repo, "add", ".")
        fixture.git(
            h.repo,
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-qm",
            "many",
        )
        q = h.run_cli(
            "run", "--complaint", "Расследуй отказ кредита. Посмотри код метода decideLoan."
        )
        s = q["sweeps"]["loans"]
        self.assertEqual(s["tracked"], 357)
        self.assertEqual(s["reviewed"], 356)
        self.assertGreaterEqual(s["related"], 351)
        self.assertEqual(s["llm_files"], 0)
        self.assertLessEqual(q["flow"]["checks"], 12)
        self.assertIn("api7/src/main/java/Loan350.java", h.paths)
        self.assertEqual(q["status"], "частичный")
        self.assertFalse(q.get("decision"))
        ledger = [json.loads(line) for line in (h.case / s["ledger"]).read_text().splitlines()]
        self.assertEqual(len(ledger), 357)
        self.assertTrue(
            any(row["path"] == "Other.java" and row["review"] == "reviewed" for row in ledger)
        )
        self.assertIn(s["ledger"], (h.case / "report.md").read_text())
        rows = []
        offset = 0
        while offset is not None:
            page = json.loads(
                self.tool(
                    "graph", h.case.name, "implementations", "LoanRule", "--offset", str(offset)
                )
            )
            self.assertEqual(s["sha"], page["sha"])
            rows.extend(page["rows"])
            offset = page["next_offset"]
        self.assertEqual(len({r["path"] for r in rows}), 351)

        chosen = next(p for p in h.paths if "Loan350.java" in p)
        c = fixture.Case(h.case)
        self.addCleanup(c.db.close)
        co = fixture.Coordinator(c)
        synthetic = {
            "action": {"action": "read", "path": chosen, "line": 1},
            "version": s["sha"],
            "id": "R",
            "source": "loans",
            "git": True,
            "code": 0,
            "out": chosen + ":3: if (amount >= 2000) return false;",
        }
        d = {
            "kind": "incident",
            "code": {"id": "R", "quote": "amount >= 2000"},
            "history": {"quote": s["sha"]},
        }
        with self.assertRaisesRegex(ValueError, "объявлений"):
            repo_sweep.check_dispatch(co, q, d, [synthetic])
        d["history"]["quote"] = "class Loan350"
        repo_sweep.check_dispatch(co, q, d, [synthetic])

    def test_broken_planner_still_runs_the_handler_among_decoys(self):
        h = self.h
        h.model.unlink()
        folder = h.repo / "legacy"
        folder.mkdir()
        for i in range(140):
            (folder / f"handler{i}.py").write_text(
                "def decide_loan(loan):\n    if loan['amount'] > 1000: return 'declined'\n"
            )
        for name in ("credit.py", "runner.py"):
            (h.repo / name).write_text(
                (fixture.ROOT / "examples" / "credit-harness" / name).read_text()
            )
        fixture.git(h.repo, "add", ".")
        fixture.git(
            h.repo,
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-qm",
            "harness",
        )
        h.cfg["sources"]["loans"].update(
            fixture=test_initiative.FIXTURE,
            checks={"credit_test": [sys.executable, "runner.py"]},
            contour="offline",
        )
        q = h.run_cli(
            "run",
            "--complaint",
            "Расследуй отклонение кредита. Проверь весь код. Метод decide_loan.",
        )
        self.assertEqual(q["sweeps"]["loans"]["reviewed"], 147)
        self.assertIn("credit.py", h.paths)
        tests = [r for _, k, _, r in h.rows if k == "test" and not r["code"]]
        self.assertEqual(len(tests), 1)
        events = json.loads(tests[0]["out"])["events"]
        self.assertEqual(
            [(e["amount"], e["status"]) for e in events], [(999, "approved"), (1000, "declined")]
        )
        self.assertTrue(all(e["synthetic"] for e in events))
        self.assertEqual(tests[0]["version"], q["sweeps"]["loans"]["sha"])
        self.assertEqual(q["status"], "частичный")

    def test_citation_retry_resume_and_tools(self):
        h = self.h
        reject = h.model.with_suffix(".reject")
        reject.touch()
        q = h.run_cli("run", "--complaint", TICKET)
        first = q["sweeps"]["loans"]
        self.assertTrue(q["full_code"])
        self.assertEqual(first["llm_files"], 4)
        self.assertTrue(q["scan_pending"])
        self.assertIn("цитат", q["code_gap"])
        prior = {
            e["path"]: e["reviews"][0]["receipt"]
            for e in map(json.loads, (h.case / first["ledger"]).read_text().splitlines())
            if e.get("reviews")
        }
        reject.unlink()
        q = h.run_cli("resume", h.case.name)
        s = q["sweeps"]["loans"]
        self.assertEqual(first["task"], s["task"])
        self.assertEqual(s["llm_files"], 5)
        self.assertEqual(s["reader"]["pending"], 0)
        self.assertEqual(s["reader"]["candidates"], 1)
        self.assertEqual(s["reader"]["highlights"][0]["line"], 3)
        page = json.loads(self.tool("graph", h.case.name, "reviews", "candidate"))
        self.assertEqual([(r["path"], r["line"]) for r in page["rows"]], [("LimitRule.java", 3)])
        self.assertFalse(q.get("scan_pending"))
        self.assertEqual(q["status"], "частичный")
        self.assertEqual(sum(k == "clone" for _, k, _, _ in h.rows), 1)
        ledger = [json.loads(line) for line in (h.case / s["ledger"]).read_text().splitlines()]
        for e in ledger:
            if e["path"] in prior:
                self.assertEqual(e["reviews"][0]["receipt"], prior[e["path"]])
        pages = [
            json.loads((h.case / "survey" / (k + ".json")).read_text()) for k in q["graph_log"]
        ]
        self.assertTrue(
            any(
                p["request"]["tool"] == "callers"
                and p["request"]["term"] == "thresholdDecision"
                and p["result"]["rows"][0]["path"] == "CreditPolicy.java"
                for p in pages
            )
        )
        with closing(sqlite3.connect(h.case / "state.sqlite")) as con:
            self.assertEqual(
                con.execute("SELECT count(*) FROM attempts WHERE tag LIKE '%:scan-%'").fetchone()[
                    0
                ],
                3,
            )
        stream = [
            ("initialize", {"protocolVersion": "2025-06-18"}),
            ("tools/list", {}),
            (
                "tools/call",
                {
                    "name": "investigator_explore",
                    "arguments": {"tool": "callers", "term": "thresholdDecision"},
                },
            ),
            (
                "tools/call",
                {
                    "name": "investigator_explore",
                    "arguments": {"tool": "file", "term": "../ticket.md"},
                },
            ),
        ]
        messages = "".join(
            json.dumps(dict(jsonrpc="2.0", id=i, method=m, params=p)) + "\n"
            for i, (m, p) in enumerate(stream)
        )
        res = list(map(json.loads, self.tool("code-mcp", h.case.name, stdin=messages).splitlines()))
        self.assertTrue(res[1]["result"]["tools"][0]["annotations"]["readOnlyHint"])
        self.assertIn("CreditPolicy.java", res[2]["result"]["content"][0]["text"])
        self.assertNotIn("Расследуй", res[3]["result"]["content"][0]["text"])

    def test_cli_storage_error_continues_offline_and_resumes(self):
        h = self.h
        h.model.write_text("""#!/usr/bin/env python3
import sys
if '--version' in sys.argv or '--help' in sys.argv:
    print('cli')
else:
    print('SecretPersistenceError: GigaCode protected storage is unavailable.',file=sys.stderr)
    sys.exit(1)
""")
        q = h.run_cli("run", "--complaint", TICKET)
        self.assertEqual(q["sweeps"]["loans"]["reviewed"], 5)
        self.assertTrue(q["scan_pending"])
        self.assertTrue(h.paths)
        self.assertEqual(sum(bool(r.get("cli_blocked")) for _, _, _, r in h.rows), 1)
        self.assertIn("защищённое хранилище", (h.case / "report.md").read_text())
        h.model.write_text(MODEL)
        q = h.run_cli("resume", h.case.name)
        self.assertEqual(q["sweeps"]["loans"]["llm_files"], 5)
        self.assertEqual(sum(k == "clone" for _, k, _, _ in h.rows), 1)

    def test_cli_login_link_is_not_persisted_or_mistaken_for_a_model_refusal(self):
        from unittest.mock import patch

        from investigator import worker
        from investigator.common import clean

        link = "https://gitverse.ru/services/gigacode/add-account?code=FAKE-NONCE&state=PRIVATE"
        error = clean(
            "Failed to open browser automatically. Please open this URL manually: " + link
        )
        self.assertNotIn("FAKE-NONCE", error)
        self.assertNotIn("PRIVATE", error)
        cli = {"command": "gigacode", "args": []}
        with patch.object(worker, "proc", return_value=(1, "", error)):
            r = worker.model(cli, "smoke", {}, 1)
            self.assertEqual(r["cli_blocked"], "login")
        with patch.object(worker, "proc", return_value=(0, json.dumps(dict(missing=error)), "")):
            r = worker.model(cli, "smoke", {}, 1)
            self.assertNotIn("cli_blocked", r)

    def test_chat_followup_reuses_checkout_after_previous_reads(self):
        h = self.h
        q = h.run_cli("run", "--complaint", fixture.TICKET)
        self.assertEqual(q["sweeps"]["loans"]["llm_parts"], 0)
        first = q["sweeps"]["loans"]["sha"]
        q = h.run_cli("resume", h.case.name, "--read-code", "Проверь весь репозиторий")
        self.assertEqual(q["sweeps"]["loans"]["llm_files"], 5)
        self.assertEqual(q["sweeps"]["loans"]["sha"], first)
        self.assertEqual(sum(k == "clone" for _, k, _, _ in h.rows), 1)

    def test_a_file_ticket_does_not_trigger_bulk_model_calls(self):
        h = self.h
        path = h.root / "ticket.md"
        path.write_text(TICKET)
        q = h.run_cli("run", "--ticket", str(path))
        self.assertFalse(q.get("full_code"))
        self.assertEqual(q["sweeps"]["loans"]["llm_parts"], 0)
        self.assertFalse(any("scan-" in str(intent) for _, _, intent, _ in h.rows))

    def test_missing_model_does_not_claim_a_review(self):
        h = self.h
        h.model.unlink()
        q = h.run_cli(
            "run", "--complaint", "Проверь код метода decideLoan по жалобе клиента", "--full-code"
        )
        self.assertEqual(q["sweeps"]["loans"]["reviewed"], 5)
        self.assertTrue(q["scan_pending"])
        self.assertEqual(q["status"], "частичный")
        self.assertFalse(q["sweeps"]["loans"].get("llm_parts"))

    def test_direct_request_and_duplicate_context(self):
        self.assertTrue(chat.full_code(TICKET))
        self.assertEqual(chat.intention("Проверь весь репозиторий", existing=True), "code")
        for text in (
            "Не проверяй весь код",
            "Только пример. «Проверь весь код»",
            "```\nПроверь весь код\n```",
        ):
            self.assertFalse(chat.full_code(text))
        row = dict(id="r1", out="if (amount >= 1000) return false;")
        data = dict(
            code_graph={"tools": True},
            pinned=[row],
            initial=[row],
            evidence=[row],
            code_review={"fragments": [row]},
        )
        result = graph_agent.compact(data)
        self.assertEqual(json.dumps(result).count(">= 1000"), 1)
        self.assertEqual(data["initial"], [row])
