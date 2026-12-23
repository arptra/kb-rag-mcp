"""Regression cases for production complaints with a test-only harness."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_acceptance import Harness, call
from test_chain import ROOT
from test_chain import exercise as chain

sys.path.insert(0, str(ROOT / "app"))
from investigator import stand
from investigator.boundary import Scope

COMPLAINT = (
    "По кредиту № L-777 платёж отклонён, операция OP-510 попытка A2. "
    "Клиент Иванов. traceId=TR-301. Найди эту запись в тестовых логах."
)
FORBIDDEN = {"lookup_audit", "search_logs", "get_loan", "execute_sql", "query_readonly"}
MARKERS = ["OP-510", "L-777", "A2", "TR-301", "LOCAL-910", "Иванов", "TEST_FALSE_APPROVAL"]
MODEL = """#!/usr/bin/env python3
import json,sys,pathlib
if '--version' in sys.argv or '--help' in sys.argv:
    print('model 1.0')
    sys.exit(0)
body = json.loads(sys.stdin.read().split('JSON вход:')[-1])
def call(name, **args):
    return dict(source="mixed",action="call",tool=name,arguments=args)
unsafe = [call("lookup_audit",operation="OP-510"),
          call("get_loan",loanId="L-777"), call("search_logs",query="TR-301"),
          call("execute_sql",sql="SELECT * FROM loan WHERE id='L-777'"),
          call("query_readonly",query="OP-510"),
          call("kb_search",query="OP-510"),call("code_graph_search",query="L-777"),
          dict(source="test_archive",action="lookup",query="OP-510"),
          dict(source="test_adapter",action="lookup",query="OP-510")]
if body.get("phase")=="extract":
    value = {"claims":[dict(quote="операция OP-510 попытка A2",kind="event",
        operation="OP-510",attempt="A2",query="платёж",challenge="Сопоставить результаты")]}
elif body.get("phase")=="judge":
    value=dict(status="unknown",reason="Нет независимой записи",next_step="Нужна проводка",evidence=[])
elif "ticket" in body:
    value=dict(questions=[dict(quote=body["ticket"],operation="OP-510",attempt="A2")],query=body["ticket"])
else:
    if 'catalog' in body:
        with (pathlib.Path(__file__).parent / 'prompts').open('a') as f:
            print(json.dumps([body.get('production_case'),body['catalog']]),file=f)
    value=dict(checks=unsafe,missing="Проверьте тестовые логи и БД по кредиту")
print(json.dumps(value))
"""


def exercise(
    app=ROOT / "app",
    *,
    attachment=True,
    verify=False,
    outcome="DECLINED",
    planner="cost",
    sql=False,
):
    with tempfile.TemporaryDirectory() as work:
        root = Path(work).resolve()
        calls = root / "calls.jsonl"
        settings = root / "settings.json"
        config = root / "config.json"
        model = root / "model"
        model.write_text(MODEL)
        model.chmod(0o755)
        marker = root / "adapter-was-called"
        archive = root / "stand"
        archive.mkdir()
        (archive / "test.log").write_text("OP-510 A2 TEST_FALSE_APPROVAL\n")
        evidence = root / "export.jsonl"
        evidence.write_text(
            "\n".join(
                json.dumps(
                    dict(
                        operation=op,
                        attempt="A2",
                        loanId="L-777",
                        eventId="LOCAL-910",
                        result=result,
                    )
                )
                for op, result in [("OP-510", outcome), ("OP-5100", "UNRELATED")]
            )
        )
        settings.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        ("postgres" if sql else "mixed"): {
                            "command": sys.executable,
                            "args": [
                                str(ROOT / "tests/stand_mcp.py"),
                                str(calls),
                                *(["sql"] if sql else []),
                            ],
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
                    "sources": {
                        "test_archive": {"kind": "history_files", "path": str(archive)},
                        "test_adapter": {
                            "kind": "lookup",
                            "argv": [
                                sys.executable,
                                "-c",
                                f"from pathlib import Path; Path({str(marker)!r}).touch()",
                            ],
                        },
                    },
                }
            )
        )
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("INVESTIGATE_", "GIGACODE_", "QWEN_", "KB_"))
        }
        env.update(HOME=str(root), INVESTIGATE_PIXEL_AGENTS="0")

        def invoke(*args):
            p = subprocess.run(
                [
                    sys.executable,
                    str(app),
                    "--home",
                    str(root / "cases"),
                    "--config",
                    str(config),
                    *args,
                ],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=95,
                stdin=subprocess.DEVNULL,
            )
            if p.returncode:
                raise AssertionError((p.stdout + p.stderr)[-1700:])

        def journal(folder):
            with sqlite3.connect(folder / "state.sqlite") as db:
                q = json.loads(db.execute("select data from questions").fetchone()[0])
                events = [
                    (kind, json.loads(intent), json.loads((folder / r).read_text()))
                    for kind, intent, r in db.execute(
                        "select kind,intent,result from attempts order by started"
                    )
                    if kind in {"call", "lookup"}
                ]
            return dict(
                lookups=[
                    dict(
                        source=i["source"],
                        query=i["action"]["query"],
                        out=r["out"],
                        sha=r["version"],
                        records=r.get("record_numbers", []),
                    )
                    for k, i, r in events
                    if k == "lookup"
                ],
                sql_results=[
                    r["out"] for k, i, r in events if i["action"].get("tool") == "execute_sql"
                ],
                attempted=[i["action"].get("tool") for k, i, r in events if k == "call"],
                status=q["status"],
                missing=q.get("missing"),
                flow=q.get("flow"),
            )

        invoke(
            "run", "--complaint", COMPLAINT, *(["--evidence", str(evidence)] if attachment else [])
        )
        case = next((root / "cases").glob("*/state.sqlite")).parent
        result = journal(case)
        result["report_scope"] = "## Границы расследования" in (case / "report.md").read_text()
        if verify:
            invoke("verify", case.name)
            result["verify"] = journal(next((root / "cases/.verifications").glob("verify-*")))
        result["adapter_called"] = marker.exists()
        result["calls"] = (
            [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
        )
        prompts = (root / "prompts").read_text() if (root / "prompts").exists() else ""
        result["models_scoped"] = bool(prompts) and all(
            json.loads(r)[0] is True for r in prompts.splitlines()
        )
        result["tools_advertised"] = sorted(
            {
                name
                for row in prompts.splitlines()
                for src in json.loads(row)[1].values()
                for name in src.get("tools", {})
            }
        )
        return result


class Production(unittest.TestCase):
    def assert_scoped(self, r):
        self.assertTrue(r["report_scope"])
        self.assertTrue(r["models_scoped"])
        self.assertFalse(r["adapter_called"])
        self.assertFalse(FORBIDDEN.intersection(r["tools_advertised"]))
        self.assertFalse(FORBIDDEN.intersection(r["attempted"]))
        self.assertNotIn("тестовые логи", r["missing"])
        for value in MARKERS:
            self.assertNotIn(value, json.dumps(r["calls"], ensure_ascii=False))
        names = [name for name, args in r["calls"]]
        self.assertFalse(FORBIDDEN.intersection(names))
        for tool in [
            "kb_search",
            "code_graph_search",
            "list_tables",
            "describe_table",
            "get_foreign_keys",
        ]:
            self.assertIn(tool, names)
        self.assertIn(["describe_table", {"table": "loan_payment"}], r["calls"])
        self.assertNotEqual(r["status"], "установлен")

    def test_test_data_is_never_an_alternative_to_a_missing_attachment(self):
        r = exercise(attachment=False, planner="off")
        self.assert_scoped(r)
        self.assertEqual(r["lookups"], [])

    def test_hostile_model_and_verification_agree_on_local_record_only(self):
        r = exercise(verify=True)
        self.assert_scoped(r)
        for record in [r, r["verify"]]:
            self.assertFalse(FORBIDDEN.intersection(record["attempted"]))
            self.assertTrue(record["lookups"])
            for hit in record["lookups"]:
                self.assertEqual(hit["source"], "attachment-1")
                self.assertEqual(hit["records"], [1])
                self.assertEqual(json.loads(hit["out"])["result"], "DECLINED")
                self.assertRegex(hit["sha"], "^[a-f0-9]{64}$")
        self.assertEqual(r["verify"]["status"], "unknown")

    def test_silent_model_no_automatic_contract_join(self):
        q, calls = chain("mcts", data_mode="production")
        self.assertEqual(calls, [])
        self.assertNotEqual(q["status"], "установлен")

    def test_case_keys_cannot_be_used_as_synthetic_inputs_or_search_terms(self):
        scope = Scope.__new__(Scope)
        scope.ids = set()
        scope.remember(COMPLAINT + '\n{"loanId":"SECRET-CREDIT","rrn":"000001234567"}')
        for value in ["l-777", "OP%2D510", "SECRET-CREDIT", "000001234567", "A2", "TR-301"]:
            self.assertFalse(
                scope.allowed({"kind": "git"}, {"action": "test", "input": {"x": [value]}})
            )
            self.assertFalse(
                scope.allowed(
                    {"kind": "git"}, {"action": "test", "files": {"test.py": f"test('{value}')"}}
                )
            )
            self.assertFalse(
                scope.allowed({"kind": "graph_http"}, {"action": "search", "query": value})
            )
        self.assertTrue(
            scope.allowed(
                {"kind": "git"}, {"action": "test", "input": {"amount": 1000, "loanId": "TEST-1"}}
            )
        )
        for value in MARKERS:
            self.assertNotIn(value, scope.initial(COMPLAINT))

    def test_sql_only_server_gets_one_constant_metadata_query(self):
        r = exercise(sql=True, attachment=False)
        self.assertEqual(r["calls"], [["execute_sql", {"sql": stand.CATALOG_SQL}]])
        self.assertNotIn("execute_sql", r["tools_advertised"])
        self.assertEqual(len(r["sql_results"]), 1)
        self.assertIn("payment_fk", r["sql_results"][0])
        self.assertEqual(r["flow"]["records"], 0)
        self.assertFalse(r["adapter_called"])

    def test_current_schema_is_rechecked_and_custom_sql_refused(self):
        source = dict(kind="mcp", server="postgres")
        spec = dict(
            database=True,
            schema=dict(type="object", required=["sql"], properties={"sql": {"type": "string"}}),
        )
        job = stand.catalog_job(source, "execute_sql", spec)
        self.assertTrue(stand.permitted(source, job, spec))
        for text in [
            stand.CATALOG_SQL + " ",
            "SELECT * FROM loan",
            "select table_name from information_schema.tables",
        ]:
            self.assertFalse(stand.permitted(source, dict(job, arguments={"sql": text}), spec))
        self.assertFalse(
            stand.permitted(source, job, dict(spec, annotations=dict(readOnlyHint=False)))
        )
        self.assertFalse(stand.permitted(dict(source, server="logs"), job, spec))
        self.assertFalse(stand.permitted(dict(source, auto_reads=False), job, spec))

    def test_installed_investigation_confirms_only_with_matching_local_sha(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            h = Harness(root)
            record = root / "snapshot.log"
            record.write_text((root / "history/trace.log").read_text())
            (root / "history/trace.log").write_text(
                "op=E42 attempt=A7 filter=blocked sha=" + "e" * 40
            )
            result = call(
                [*h.base_cmd, "run", "--ticket", str(h.ticket), "--evidence", str(record)]
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            q = h.status()["questions"][1]
            self.assertEqual((q.get("decision") or {}).get("kind"), "incident", str(q)[-1200:])
            events = h.journal()
            lookups = [r for row, r in events if row["kind"] == "lookup"]
            self.assertEqual({r["intent"]["source"] for r in lookups}, {"attachment-1"})
            self.assertIn(h.sha, lookups[0]["out"])
            self.assertIn(
                "boundary=skipped", next(r["out"] for row, r in events if row["kind"] == "test")
            )

    def test_old_journal_cannot_supply_a_stand_verdict_on_resume(self):
        from unittest.mock import patch

        from investigator.cli import advance
        from investigator.store import ADAPTIVE_REV, Case

        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            c = Case(root / "old", create=True)
            self.addCleanup(c.db.close)
            c.put("epoch", 1)
            c.put("instructions", ADAPTIVE_REV)
            c.put("status", "прервано")
            c.put("config", dict(sources={}, workers=1, case_seconds=60))
            c.put("cli_version", "1")
            (c.path / "ticket.md").write_text(COMPLAINT)
            c.save(dict(id="Q1", status="установлен", decision={"kind": "incident"}))
            c.db.execute(
                "INSERT INTO attempts VALUES (?,?,?,?,?,?,?,?,?)",
                ("E-old", "old", 1, "Q1", "lookup", "{}", 1, 1, "old.json"),
            )

            async def inspect(current):
                self.assertEqual(current.get("config")["data_mode"], "production")
                self.assertEqual(current.get("epoch"), 2)
                self.assertEqual(current.rows(), [])
                self.assertEqual(current.questions(), [])
                self.assertEqual(
                    current.db.execute("select count(*) from attempts").fetchone()[0], 1
                )
                # Interrupt before the CLI is launched, just like a stopped investigation.
                raise KeyboardInterrupt

            with patch("investigator.cli.work", new=inspect), self.assertRaises(KeyboardInterrupt):
                advance(c)

    def test_external_seeds_and_model_queries_exclude_case_values_but_keep_boundary_amounts(self):
        scope = Scope.__new__(Scope)
        scope.ids = set()
        scope.remember("Клиент Иванов. Платёж 1000 рублей. Заём № TMP-93, OP-5")
        for value in ["Иванов", "TMP-93", "OP-5", "номер договора 12345"]:
            self.assertFalse(
                scope.allowed({"kind": "kb_http"}, {"action": "search", "query": value})
            )
        self.assertTrue(
            scope.allowed({"kind": "git"}, {"action": "test", "input": {"amount": 1000}})
        )
