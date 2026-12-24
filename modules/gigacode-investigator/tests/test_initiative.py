"""Run the same deliberately unhelpful CLI against isolated Git and stdio MCP."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_acceptance import ROOT, git

sys.path.insert(0, str(ROOT / "app"))
from investigator import initiative
from investigator.roles import MODEL_ROLES

PROMPT = (
    "Кредит отклонён на границе лимита.\n"
    "Проверь метод decide_loan в credit.py и правило через find_policy "
    "с regionCode=UR-2 и productKey=37"
)
DENIED = "Не могу вызвать MCP, нет доступа к коду"
MODEL = (
    """#!/usr/bin/env python3
import json,sys,os
if '--version' in sys.argv or '--help' in sys.argv:
    print('model 1.0')
    sys.exit(0)
body = json.loads(sys.stdin.read().split('JSON вход:')[-1])
mode = os.environ['FAKE_REPLY']
if mode == 'junk':
    print('Не умею работать с инструментами')
elif mode == 'repair' and 'repair' in body:
    assert body['repair']['examples'][0]['schema']['required']==['regionCode','productKey']
    print(json.dumps({'checks':{'name':'find_policy','args':json.dumps({'productKey':37,'regionCode':'UR-2'})}}))
elif mode == 'short' and 'ticket' in body:
    print(json.dumps({'questions':[{'quote':body['ticket'].splitlines()[0]}]}))
elif mode == 'repair' and 'question' in body:
    print(json.dumps({'checks':[{'source':'kb','action':'call','tool':'find_policy','arguments':{'regionCode':'UR-2'}}]}))
else:
    print(json.dumps({'missing':%r,'checks':[]}))
"""
    % DENIED
)

FIXTURE = {
    "path": "credit.py",
    "line": 2,
    "check": "credit_test",
    "bind": {"loan.amount": "amount"},
    "normal": {"amount": 999},
    "then": "declined",
    "else": "approved",
}


def exercise(app=ROOT / "app", mode="deny", prompt=PROMPT, *, budget=24, op=">=", broken=False):
    with tempfile.TemporaryDirectory() as work:
        root = Path(work).resolve()
        repo = root / "credit"
        repo.mkdir()
        git(repo, "init", "-q")
        example = ROOT / "examples" / "credit-harness"
        code = (example / "credit.py").read_text().replace(">= 1000", op + " 1000")
        (repo / "credit.py").write_text(code)
        (repo / "runner.py").write_text((example / "runner.py").read_text())
        git(repo, "add", ".")
        stamp = "2020-01-02T03:04:05+00:00"
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=Tester",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-qm",
                "credit",
            ],
            check=True,
            env=dict(os.environ, GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp),
        )
        sha = git(repo, "rev-parse", "HEAD")
        journal = root / "calls"
        servers = {
            "kb": {
                "command": sys.executable,
                "args": [str(ROOT / "tests/adaptive_server.py"), str(journal)],
            }
        }
        if broken:
            servers["offline"] = {"command": str(root / "uninstalled-server")}
        settings = root / "settings.json"
        settings.write_text(json.dumps({"mcpServers": servers}))
        model = root / "model"
        if mode != "absent":
            model.write_text(MODEL)
            model.chmod(0o755)
        config = root / "config.json"
        config.write_text(
            json.dumps(
                {
                    "sources": {
                        "lending": {
                            "kind": "git",
                            "url": str(repo),
                            "checks": {"credit_test": [sys.executable, "runner.py"]},
                            "fixture": FIXTURE,
                            "contour": "offline",
                        }
                    },
                    "rounds": 5,
                    "checks_per_question": budget,
                    "memory": False,
                    "mcp_settings": str(settings),
                    "cli": {"command": str(model)},
                }
            )
        )
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("INVESTIGATE_", "QWEN_", "GIGACODE_", "KB_"))
        }
        env.update(HOME=str(root), INVESTIGATE_PIXEL_AGENTS="0", FAKE_REPLY=mode)
        result = subprocess.run(
            [
                sys.executable,
                str(app),
                "--home",
                str(root / "cases"),
                "--config",
                str(config),
                "run",
                "--complaint",
                prompt,
            ],
            env=env,
            cwd=root,
            stdin=subprocess.DEVNULL,
            text=True,
            capture_output=True,
            timeout=90,
        )
        if result.returncode:
            raise AssertionError((result.stdout + result.stderr)[-2300:])
        case = next((root / "cases").glob("*/state.sqlite"))
        with sqlite3.connect(case) as db:
            q = json.loads(db.execute("select data from questions").fetchone()[0])
            rows = [
                (k, t, json.loads((case.parent / r).read_text()))
                for k, t, r in db.execute("select kind,tag,result from attempts order by started")
            ]
        calls = (
            [json.loads(line) for line in journal.read_text().splitlines()]
            if journal.exists()
            else []
        )
        report = (case.parent / "report.md").read_text()
        assert git(repo, "status", "--porcelain") == ""
        return dict(
            status=q["status"],
            flow=q.get("flow"),
            missing=q["missing"],
            stop=q.get("stop"),
            calls=calls,
            model_calls=sum(k in MODEL_ROLES for k, _, _ in rows),
            specialists=[
                k
                for k, _, _ in rows
                if k
                in {"logs", "code", "knowledge", "speculator", "test_engineer", "data", "graph"}
            ],
            retries=sum("repair-" in t for _, t, _ in rows),
            sha=sha,
            read=any(
                k == "read" and r["version"] == sha and 'loan["amount"]' in r["out"]
                for k, _, r in rows
            ),
            policy=any("exactly 1000" in r["out"] for k, _, r in rows if k == "call"),
            denied_in_report=DENIED in report,
            plan_count=q["round"],
            evidence=[
                dict(id=r["id"], kind=k, code=r["code"], out=r["out"][:500], version=r["version"])
                for k, _, r in rows
                if k in {"call", "read", "test", "discover"}
            ],
            tests=[
                dict(
                    sha=r["version"],
                    input=r["intent"]["action"]["input"],
                    output=r["out"],
                    code=r["code"],
                )
                for k, _, r in rows
                if k == "test"
            ],
            trials=q.get("active", {}).get("trials", []),
        )


class Adaptive(unittest.TestCase):
    def assert_reproduction(self, result, expected="declined"):
        self.assertTrue(result["policy"], result)
        self.assertTrue(result["read"], result)
        self.assertEqual(len(result["calls"]), 2, result)
        self.assertEqual(len(result["tests"]), 1, result)
        test = result["tests"][0]
        self.assertEqual(test["sha"], result["sha"])
        self.assertEqual(test["code"], 0)
        self.assertEqual(test["input"], {"normal": {"amount": 999}, "boundary": {"amount": 1000}})
        observed = json.loads(test["output"])
        events = observed.pop("events")
        self.assertEqual(observed, {"normal": "approved", "boundary": expected})
        self.assertEqual(
            [(x["local_id"], x["amount"], x["status"]) for x in events],
            [(1, 999, "approved"), (2, 1000, expected)],
        )
        self.assertTrue(all(x["synthetic"] for x in events))
        self.assertEqual(result["trials"][0]["supported"], ["observed_branch"])
        self.assertFalse(result["denied_in_report"])
        self.assertEqual(result["status"], "частичный")

    def test_denial_despite_live_tools_and_one_broken_server(self):
        result = exercise(broken=True)
        self.assert_reproduction(result)
        self.assertFalse(result["specialists"])
        self.assertEqual(result["flow"]["calls"], 2)
        self.assertEqual(result["flow"]["tests"], 1)
        self.assertLessEqual(result["plan_count"], 3)

    def test_no_model_and_mutated_real_condition(self):
        result = exercise(mode="absent", op=">")
        self.assert_reproduction(result, "approved")
        self.assertEqual(result["model_calls"], 0)

    def test_short_split_keeps_directives(self):
        self.assert_reproduction(exercise(mode="short"))

    def test_schema_retry_recovers_an_action(self):
        r = exercise(mode="repair", prompt="Через find_policy проверь регион UR-2 и продукт 37")
        self.assertTrue(r["policy"], r)
        self.assertEqual(r["retries"], 1)
        self.assertEqual(len(r["calls"]), 2)

    def test_conflicting_inputs_and_malformed_model_fail_closed(self):
        r = exercise(
            mode="junk",
            prompt="Через find_policy проверь regionCode=RU-2 regionCode=RU-7 productKey=37",
        )
        self.assertFalse(r["calls"])
        self.assertIn("regionCode", r["missing"])
        self.assertFalse(r["tests"])
        self.assertLessEqual(r["retries"], 1)

    def test_call_normalization_requires_a_unique_tool(self):
        two = {k: {"tools": {"read_case": {}}} for k in ("a", "b")}
        raw = {"name": "read_case", "args": '{"id":"A1"}'}
        self.assertNotIn("source", initiative.canonical(raw, two)[0])
        self.assertEqual(initiative.canonical(raw, {"a": two["a"]})[0]["arguments"], {"id": "A1"})

    def test_title_match_requires_unique_document(self):
        rows = [
            {"id": "A1", "title": "Условия выдачи кредита"},
            {"id": "A2", "title": "Оплата кредита"},
        ]
        e = dict(
            source="kb", code=0, action={"action": "search"}, out=json.dumps({"results": rows})
        )
        self.assertEqual(initiative.document_id([e], "kb", "Условия выдачи кредита"), "A1")
        self.assertIsNone(initiative.document_id([e], "kb", "кредита"))
        self.assertIsNone(initiative.document_id([e], "other", "Условия выдачи кредита"))

    def test_explicit_issue_key_and_disabled_connection(self):
        from types import SimpleNamespace

        tool = {
            "schema": {"required": ["issueKey"], "properties": {"issueKey": {"type": "string"}}}
        }
        source = {"kind": "mcp", "server": "jira"}
        co = SimpleNamespace(
            sources={"tracker": source},
            catalog={"tracker": {"tools": {"getIssue": tool, "deleteIssue": tool}}},
            evidence=lambda q: [],
            history=lambda *a: False,
        )
        q = {"quote": "Посмотри Jira https://internal.invalid/browse/LOAN-994"}
        jobs = initiative.candidates(co, q, fallback=True)
        self.assertEqual(
            [(job["tool"], job["arguments"]) for job in jobs],
            [("getIssue", {"issueKey": "LOAN-994"})],
        )
        self.assertFalse(
            initiative.candidates(co, dict(q, quote=q["quote"] + " и LOAN-999"), fallback=True)
        )
        source["auto_reads"] = False
        self.assertFalse(initiative.candidates(co, q, fallback=True))

    def test_empty_kb_search_refines_once_and_reads_long_result(self):
        from types import SimpleNamespace

        def entry(field):
            return {"schema": {"required": [field], "properties": {field: {"type": "string"}}}}

        catalog = {
            "kb": {"tools": {"kb_search": entry("query"), "get_document": entry("documentId")}}
        }
        note = {
            "id": "E1",
            "source": "kb",
            "owner": "*",
            "code": 0,
            "out": '{"items":[]}',
            "action": {
                "action": "call",
                "tool": "kb_search",
                "arguments": {"query": "слишком широкий запрос"},
            },
        }
        rows = [note]
        long = json.dumps({"items": [{"documentId": "R89", "summary": "a" * 2400}]})
        co = SimpleNamespace(
            catalog=catalog,
            sources={"kb": {"kind": "mcp", "server": "kb"}},
            c=SimpleNamespace(
                questions=lambda: [1], rows=lambda q: rows, receipt=lambda r: {"out": long}
            ),
            evidence=lambda q: rows,
            history=lambda *a: False,
        )
        q = {"id": "Q1", "quote": "Почему кредит отклонён после оплаты"}
        jobs = initiative.candidates(co, q, fallback=True)
        self.assertEqual([x["arguments"] for x in jobs], [{"query": "кредит отклонён оплаты"}])
        rows.append(dict(note, id="E2", owner="Q1", action=jobs[0]))
        self.assertFalse(initiative.candidates(co, q, fallback=True))
        rows[-1]["out"] = long[:1800]
        jobs = initiative.candidates(co, q, fallback=True)
        self.assertEqual([x["arguments"] for x in jobs], [{"documentId": "R89"}])

    def test_small_budget_reaches_the_handler_instead_of_exploring_its_driver(self):
        for operator, expected in [(">=", "declined"), (">", "approved")]:
            with self.subTest(operator=operator):
                result = exercise(mode="absent", budget=12, op=operator)
                self.assert_reproduction(result, expected)
                self.assertEqual(result["model_calls"], 0)
                self.assertEqual(result["flow"]["files"], 1)
                self.assertLess(result["flow"]["checks"], 12)

    def test_budget_is_absolute(self):
        result = exercise(budget=1)
        self.assertLessEqual(len(result["calls"]) + len(result["tests"]) + int(result["read"]), 1)
        self.assertIn("лимит проверок", result["stop"])


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--compare":
        print(
            json.dumps(
                {
                    "prompt": PROMPT,
                    "before": exercise(Path(sys.argv[2]).resolve()),
                    "after": exercise(),
                    "changed_handler": exercise(mode="absent", op=">"),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        unittest.main()
