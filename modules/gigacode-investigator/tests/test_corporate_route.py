"""Regression for a split planner, test-only MCP, legacy PL+ and two real OOXML files."""

import json
import sqlite3
import sys
import unittest
import zipfile
from contextlib import closing

import test_code_flow
from investigator import branches, chat, discovery, reconciliation, routing, scm_read, source_focus
from test_acceptance import ROOT, git

TEXT = (
    "Расследуй ошибку распределения суммы гашения просрочки. Операция OP-735 попытка A4.\n"
    "Искать в PL+, а не в java.\n"
    "Выгрузки attachment-1234567.xlsx и attachment-2345678.xlsx"
)

MODEL = """#!/usr/bin/env python3
import json,sys
if '--version' in sys.argv or '--help' in sys.argv:
    print('model 1.0')
    sys.exit()
body=json.loads(sys.stdin.read().split('JSON вход:')[-1])
if 'ticket' in body:
    lines=body['ticket'].splitlines()
    result=dict(questions=[dict(quote=lines[0], operation='OP-735',attempt='A4'),dict(quote=lines[1])])
else:
    result=dict(missing='Не могу вызвать инструменты',checks=[
       dict(source='corporate-kb',action='call',tool='kb_system_graph',
            arguments=dict(feature='гашение просрочки',start_service='wrong.app')),
       dict(source='loans',action='read',path='CreditPreview.java',line=1),
       dict(source='corporate-kb',action='call',tool='search_logs',arguments=dict(query='OP-735'))])
print(json.dumps(result))
"""


def xlsx(path, amount):
    with zipfile.ZipFile(path, "w") as f:
        f.writestr(
            "xl/workbook.xml",
            '<workbook xmlns:r="urn:test"><sheets><sheet name="Export" r:id="r1"/></sheets></workbook>',
        )
        f.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships><Relationship Id="r1" Target="worksheets/sheet1.xml"/></Relationships>',
        )
        data = []
        for n, values in enumerate(
            [
                ["Операция", "Попытка", "Сумма", "Вид задолженности"],
                ["OP-735", "A4", amount, "проценты"],
            ],
            1,
        ):
            cells = "".join(
                f'<c r="{col}{n}" t="inlineStr"><is><t>{value}</t></is></c>'
                for col, value in zip("ABCD", values)
            )
            data.append(f'<row r="{n}">{cells}</row>')
        f.writestr(
            "xl/worksheets/sheet1.xml",
            "<worksheet><sheetData>" + "".join(data) + "</sheetData></worksheet>",
        )


def run(h, remote=False, *, probe=False, no_source=False):
    gitdir = h.repo
    (gitdir / "routine.plp").write_text(
        "procedure ASSIGN_BALANCE_TEST is\nbegin\n PKG_SAMPLE.Calc_Balance();\nend;\n"
    )
    (gitdir / "logic.pkb").write_bytes(
        "create or replace package body PKG_SAMPLE as\n procedure Calc_Balance is\n begin\n  null; -- начисление\n end;\nend;\n".encode(
            "cp1251"
        )
    )
    if probe:
        (gitdir / "logic.pkb").write_text(
            "package body PKG_SAMPLE as\n procedure Calc_Balance is\n begin\n"
            " IF amount >= 1000 THEN\n null;\n end if;\n end;\nend;\n"
        )
        # A synthetic test adapter, with no database or PL+ runtime dependency.
        (gitdir / "runner.py").write_text(
            "import json, sys\n"
            "data = json.load(sys.stdin)\n"
            "assert data == {'normal': {'amount': 999}, 'boundary': {'amount': 1000}}\n"
            "print(json.dumps({k: 'capped' if v['amount'] >= 1000 else 'regular' for k,v in data.items()}))\n"
        )
        h.cfg["sources"]["loans"].update(
            checks={"allocation": [sys.executable, "runner.py"]},
            contour="offline",
            fixture={
                "path": "logic.pkb",
                "line": 4,
                "normal": {"amount": 999},
                "check": "allocation",
                "then": "capped",
                "else": "regular",
            },
        )
    git(gitdir, "add", ".")
    git(
        gitdir,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "packages",
    )
    h.model.write_text(MODEL)
    h.model.chmod(0o700)
    server = [str(ROOT / "tests/corporate_route_mcp.py"), str(h.calls)]
    servers = {"corporate-kb": dict(command=sys.executable, args=server)}
    if no_source or remote:
        h.cfg["sources"] = {}
    if remote:
        servers["bitbucket"] = dict(command=sys.executable, args=[*server, "code"])
    (h.root / "settings.json").write_text(json.dumps(dict(mcpServers=servers)))
    for n, amount in [(1234567, 327), (2345678, 329)]:
        xlsx(h.root / f"attachment-{n}.xlsx", amount)
    h.cfg["rounds"] = 5
    q = h.run_cli("run", "--complaint", TEXT)
    with closing(sqlite3.connect(h.case / "state.sqlite")) as db:
        count = db.execute("select count(*) from questions").fetchone()[0]
    calls = (
        [json.loads(line) for line in h.calls.read_text().splitlines()] if h.calls.exists() else []
    )
    return q, count, calls


class CorporateRoute(unittest.TestCase):
    def test_directions_do_not_drop_independent_symptoms(self):
        for text in ["Искать в PL+, а не в java", "Смотри в PL/SQL", "Ищи в PL+"]:
            self.assertTrue(chat.requires_code(text), text)
            self.assertEqual(chat.intention(text, existing=True), "code")
            items = [
                dict(quote=s)
                for s in ("Не прошёл платёж", text, "Проверь в PL+ почему списали дважды?")
            ]
            self.assertEqual(source_focus.symptoms(items), [items[0], items[2]])
            self.assertEqual(source_focus.symptoms(items[1:2]), items[1:2])
        self.assertFalse(chat.requires_code("Не ищи в PL+"))

    def check_case(self, remote):
        h = test_code_flow.CodeFlow()
        h.setUp()
        self.addCleanup(h.doCleanups)
        q, count, calls = run(h, remote=remote)
        self.assertEqual(count, 1)
        self.assertTrue(q["plsql_only"])
        self.assertEqual(q["status"], "частичный")
        self.assertEqual(
            q["flow"]["records"], 2, (q.get("notes"), (h.case / "report.md").read_text()[:1500])
        )
        self.assertLessEqual(q["flow"]["checks"], 12)
        self.assertNotIn("OP-735", json.dumps(calls))
        self.assertNotIn("1234567", json.dumps(calls))
        self.assertFalse(any(t in {"search_logs", "get_loan"} for t, _ in calls))
        self.assertEqual(
            sorted(a["document_id"] for t, a in calls if t == "kb_get_document"),
            ["p1", "p2"],
            calls,
        )
        self.assertEqual(
            [a for t, a in calls if t == "kb_get_chunk"], [dict(chunk_id="c2", index_id="lending")]
        )
        graph = [a for t, a in calls if t == "kb_system_graph"]
        self.assertEqual([a.get("start_service") for a in graph], ["wrong.app", None], calls)
        self.assertEqual(
            set(q.get("source_symbols", [])), {"ASSIGN_BALANCE_TEST", "PKG_SAMPLE.Calc_Balance"}
        )
        self.assertEqual(q["flow"]["files"], 2, (calls, q.get("notes"), q.get("code_gap"), h.paths))
        self.assertFalse(q["code_gap"])
        self.assertFalse(q["decision"])
        self.assertTrue(q["pl_declarations"]["ASSIGN_BALANCE_TEST"])
        self.assertTrue(q["pl_declarations"]["PKG_SAMPLE.Calc_Balance"])
        self.assertIn("Значения различаются", q["amount_observations"][0])
        self.assertIn("этап расчёта", q["missing"])
        self.assertIn("харнеса", q["test_gap"])
        self.assertNotIn("Нужна запись исходной операции", (h.case / "report.md").read_text())
        if remote:
            self.assertEqual(
                {a["path"] for t, a in calls if t == "get_file"},
                {"src/routine.plp", "src/logic.pkb"},
            )
            self.assertTrue(all(a["sha"] == "e" * 40 for t, a in calls if t == "get_file"))
        else:
            self.assertEqual(set(h.paths), {"routine.plp", "logic.pkb"})
            self.assertEqual(sum(k == "clone" for _, k, _, _ in h.rows), 1)
        self.assertIn("источник усечён", (h.case / "report.md").read_text())

    def test_matching_is_local_and_ambiguous_rows_cannot_be_compared(self):
        base = dict(
            operation="OP-735",
            attempt="A4",
            debtType="проценты",
            workbookSheet=1,
            workbookRow=2,
            amount="200,00",
        )

        def compare(other, additional="", text=TEXT):
            rows = [("e1", "one", json.dumps(base)), ("e2", "two", json.dumps(other) + additional)]
            return reconciliation.compare({"quote": text}, rows, {"one", "two"})

        self.assertIn("совпадают", compare(dict(base, amount="200"))[0])
        self.assertFalse(compare(base, text="Операция OP-735"))
        for bad in [
            dict(attempt="A5"),
            dict(operation="OP-7355"),
            dict(currency="RUB"),
            dict(debtType="пеня"),
            dict(paymentDate="2020-01-01"),
        ]:
            self.assertFalse(compare(dict(base, **bad)))
        self.assertFalse(compare(base, "\n" + json.dumps(dict(base, workbookRow=3))))

    def test_namesake_or_call_instead_of_definition_is_incomplete(self):
        q = dict(plsql_only=True, quote="Ищи в PL+ PKG_SAMPLE.Calc_Balance")
        row = dict(git=True, action=dict(action="read", path="x.pkb"), code=0, id="E1")
        prefix = "x.pkb:1: "
        for code in [
            "begin PKG_SAMPLE.Calc_Balance(); end;",
            "package body OTHER as procedure Calc_Balance is begin null; end;",
            "package PKG_SAMPLE as procedure Calc_Balance; end;",
        ]:
            self.assertIn(
                "PKG_SAMPLE.Calc_Balance", source_focus.coverage(q, [dict(row, out=prefix + code)])
            )
        self.assertFalse(
            source_focus.coverage(
                q,
                [
                    dict(
                        row,
                        out=prefix
                        + "package body PKG_SAMPLE as procedure Calc_Balance is begin null; end;",
                    )
                ],
            )
        )

    def test_untrusted_search_paths_are_not_file_grants(self):
        row = dict(path="x.pkb", repository="CORE/ledger", sha="a" * 40)
        self.assertFalse(scm_read.hits([row], "kb_search"))
        for field in [
            dict(repository="https://example.invalid"),
            dict(path="../x.pkb"),
            dict(path="/x.pkb"),
            dict(path=".ssh/id.sql"),
        ]:
            self.assertFalse(scm_read.hits([dict(row, **field)], "search_code"))

    def test_wrong_or_empty_file_is_not_a_read(self):
        sha = "a" * 40
        args = dict(path="src/ledger.pkb", repositorySlug="loans", projectKey="CORE", sha=sha)
        payload = dict(path=args["path"], sha=sha, content="procedure post is begin null; end;")

        def pin(data):
            return discovery.pinned_file("bitbucket", "get_file", args, [data])

        self.assertEqual(pin(payload)["revision"], sha)
        for bad in [
            dict(path="src/other.pkb"),
            dict(commit="b" * 40),
            dict(content=""),
            dict(repository="OTHER/loans"),
            dict(error="not found"),
        ]:
            self.assertIsNone(pin(dict(payload, **bad)))
        self.assertIsNone(discovery.pinned_file("bitbucket", "search_code", args, [payload]))
        self.assertIsNone(discovery.pinned_file("bitbucket", "get_file", args, []))
        self.assertTrue(
            scm_read.outside_scope(
                dict(plsql_only=True),
                dict(kind="mcp", server="bitbucket"),
                dict(
                    action="call", tool="get_file", arguments=dict(file_path="src/irrelevant.java")
                ),
            )
        )

    def test_root_graph_supplies_only_a_repository_lookup(self):
        service = dict(
            id="loans",
            role="root",
            repository="CORE/loans",
            name="Lending",
            source_url="ssh://example.invalid/other",
            commit="a" * 40,
        )
        result = dict(
            status="ready",
            services=[
                service,
                dict(service, role="dependency", id="aux"),
                dict(service, repository="https://example.invalid"),
                dict(service, repository="../x"),
            ],
        )
        hits = routing.graph_hits([result], "kb_system_graph")
        self.assertEqual([v["repository"] for v in hits], ["CORE/loans"])
        self.assertNotIn("ssh://", json.dumps(hits))
        self.assertFalse(
            routing.graph_hits([dict(result, status="needs_service")], "kb_system_graph")
        )

    def test_no_scm_preserves_observations_and_reports_missing_source(self):
        h = test_code_flow.CodeFlow()
        h.setUp()
        self.addCleanup(h.doCleanups)
        q, count, calls = run(h, no_source=True)
        self.assertEqual(count, 1)
        self.assertEqual(q["flow"]["files"], 0)
        self.assertEqual(q["flow"]["records"], 2)
        self.assertIn("--repo", q["code_gap"])
        self.assertIn("--repo", q["missing"])
        self.assertEqual(q["status"], "частичный")
        self.assertNotIn("OP-735", json.dumps(calls))

    def test_pl_condition_drives_configured_test_on_pinned_checkout(self):
        h = test_code_flow.CodeFlow()
        h.setUp()
        self.addCleanup(h.doCleanups)
        q, count, calls = run(h, probe=True)
        self.assertEqual(count, 1)
        self.assertFalse(q["test_gap"])
        self.assertEqual(q["flow"]["tests"], 1, (q["flow"], q.get("notes"), q["code_conditions"]))
        self.assertEqual(q["flow"]["test_errors"], 0)
        [(job, result)] = [(intent, r) for _, k, intent, r in h.rows if k == "test"]
        self.assertEqual(
            job["action"]["input"], {"normal": {"amount": 999}, "boundary": {"amount": 1000}}
        )
        self.assertEqual(result["version"], git(h.repo, "rev-parse", "HEAD"))
        self.assertIn("capped", result["out"])
        self.assertNotIn("OP-735", json.dumps(job["action"]))
        self.assertFalse(q["decision"])

    def test_only_a_single_numeric_pl_condition_can_generate_a_boundary(self):
        self.assertEqual(
            branches._guard("x.pkb", "ELSIF (row.amount > 1000) THEN")["args"],
            ["$row.amount", 1000],
        )
        for code in [
            "IF x > 0 AND y > 0 THEN",
            "IF f(x) > 0 THEN",
            "IF id IS NULL THEN",
            "-- IF amount > 1000 THEN",
            "if amount > 0 then null; end if;",
        ]:
            self.assertIsNone(branches._guard("x.plp", code))

    def test_local_repo(self):
        self.check_case(False)

    def test_mcp_only(self):
        self.check_case(True)
