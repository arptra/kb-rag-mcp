"""Synthetic PL+ and Oracle sources only, in an isolated Git checkout."""

import asyncio
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import test_repo_index

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import (
    code_request,
    graph_query,
    repo_graph,
    repo_plsql,
    repo_reader,
    repo_sweep,
    repo_symbols,
    routing,
    source_focus,
)


class Case(dict):
    def event(self, *args):
        pass

    def save(self, q):
        pass


class PL(unittest.TestCase):
    def setUp(self):
        h = test_repo_index.GitIndex()
        h.setUp()
        self.addCleanup(h.doCleanups)
        self.h = h
        self.until = time.monotonic() + 10

    def create(self, padding=0):
        h = self.h
        self.sha = h.commit(
            {
                "flow/debit.PLP": """class CONTRACT;
-- Фиктивное описание метода UNKNOWN_FAKE()
method APPLY_PAYMENT is
  public procedure helper is begin null; end;
  APPLY_PAYMENT(x [NUMBER]) is
  execute
  begin
    ::[CONTRACT].[LIB_AMOUNT].Calculate_Part(x);
    [CONTRACT]::[LIB_CONTROL].Validate(x);
    x := q'[private 'quoted' text fake_call()]';
  end;
end;
""".encode("cp1251"),
                "lib/amount.pkb": """create or replace package body scheme.Lib_Amount as
-- Пакет для синтетического теста
procedure Calculate_Part(x in number) is
begin
   if x >= 10 then
      Update ledger.payment_part set applied=x;
      save_audit(x);
   end if;
end Calculate_Part;
end Lib_Amount;
""".replace("procedure Calculate_Part", "\n" * padding + "procedure Calculate_Part"),
                "spec/amount.pks": "create package LIB_AMOUNT is procedure Calculate_Part(x in number); end;",
                "other/different.pl+": "package body OTHER as procedure Calculate_Part is begin null; end; end;",
                "lib/control.plp": """class CONTRACT;
method LIB_CONTROL is
  public procedure Validate(x number) is
  begin
      [CONTRACT]::[LIB_AUDIT].Save(x);
  end;
end;
""",
                "a/Misleading.java": "class Misleading { void APPLY_PAYMENT(){ Calculate_Part(); } }",
                "a/readme.md": "not code",
            }
        )

    def scan(self, padding=0):
        self.create(padding)
        c = Case(epoch=1)
        c.path = self.h.db.parent
        c.deadline = time.time() + 10
        co = SimpleNamespace(
            c=c,
            adaptive=True,
            production=False,
            cfg={"checks_per_question": 12},
            catalog={"src": {"version": self.sha}},
            sources={"src": {"kind": "git"}},
            scan_locks={},
            scanned=set(),
            repos=self.h.root.parent,
            permitted=lambda source, job: True,
        )
        self.h.root.rename(co.repos / "src")
        self.h.root = co.repos / "src"
        quote = "Ищи только в PL+ операцию APPLY_PAYMENT и LIB_AMOUNT.Calculate_Part"
        q = dict(id="Q1", quote=quote, code_required=True, plsql_only=True, code_hints=quote)
        asyncio.run(repo_sweep.ensure(co, q, "src"))
        self.co, self.q = co, q
        self.db = repo_sweep.database(c, "src", self.sha)
        self.summary = q["sweeps"]["src"]
        self.assertEqual(self.summary["phase"], "ready", self.summary)
        self.task = self.summary["task"]

    def page(self, tool, term):
        result = graph_query.query(self.h.root, self.db, self.task, tool, term)
        self.assertNotIn("error", result)
        return result["rows"]

    def test_plplus_directives_and_legacy_file_names(self):
        prompt = "Найди в PL+ APPLY_PAYMENT и [CONTRACT]::[LIB_AMOUNT].Calculate_Part."
        self.assertEqual(repo_plsql.hints(prompt), ["APPLY_PAYMENT", "LIB_AMOUNT.Calculate_Part"])
        self.assertIn("LIB_AMOUNT.Calculate_Part", routing._targets(prompt)[2])
        self.assertTrue(repo_plsql.hints("процедура APPLY_PAYMENT"))
        self.assertFalse(
            repo_plsql.hints("PL+ https://example.test/path/LIB_NAME.method secret_ID_123456")
        )
        for ext in (".PLP", ".pl+", ".plsql", ".pks", ".pkb", ".fnc", ".prc", ".tbp", ".vw"):
            path = "src/Payment" + ext
            self.assertIn((path, 31), routing._targets("проверь " + path + ":31")[3])

    def test_calls_and_scopes_both_sides_of_a_qualified_link(self):
        self.scan()
        self.assertTrue(self.summary["indexed_route"])
        self.assertTrue(self.summary["plsql"])
        self.assertEqual((self.summary["tracked"], self.summary["reviewed"]), (7, 5))
        caller = self.page("callers", "lib_amount.calculate_part")
        self.assertEqual(
            [(r["path"], r["line"], r["scope"]) for r in caller],
            [("flow/debit.PLP", 8, "APPLY_PAYMENT")],
        )
        self.assertEqual(caller, self.page("callers", "[CONTRACT]::[LIB_AMOUNT].CALCULATE_PART"))
        self.assertEqual(caller, self.page("callers", "CALCULATE_PART"))
        calls = self.page("callees", "apply_payment")
        self.assertEqual(
            [r["name"] for r in calls], ["LIB_AMOUNT.Calculate_Part", "LIB_CONTROL.Validate"]
        )
        self.assertEqual(
            [r["name"] for r in self.page("callees", "LIB_AMOUNT.CALCULATE_PART")], ["save_audit"]
        )
        self.assertEqual(
            [r["name"] for r in self.page("callees", "lib_control.Validate")], ["LIB_AUDIT.Save"]
        )
        methods = self.page("symbols", "LIB_AMOUNT.Calculate_Part")
        self.assertEqual([r["path"] for r in methods if r["kind"] == "method"], ["lib/amount.pkb"])
        self.assertEqual(self.page("sql", "PAYMENT_PART")[0]["scope"], "Calculate_Part")
        self.assertFalse(self.page("symbols", "Misleading"))
        self.assertTrue(
            all(r["path"] != "a/Misleading.java" for r in self.page("search", "apply_payment"))
        )
        self.assertIn(
            "error", graph_query.query(self.h.root, self.db, self.task, "file", "a/Misleading.java")
        )
        self.assertFalse(self.page("search", "fake_call"))
        self.assertNotIn("quoted", str(self.page("file", "flow/debit.PLP")))
        self.assertTrue(self.page("search", "calculate_PART"))
        self.assertTrue(
            repo_graph.expand(
                self.db, "alias", "", ["APPLY_PAYMENT"], [], set(), self.until, plsql_only=True
            )
        )
        self.task = "alias"
        route = self.page("path", "lib/amount.pkb")
        self.assertEqual([r["path"] for r in route], ["flow/debit.PLP", "lib/amount.pkb"])
        self.assertEqual(self.page("path", "other/different.pl+")[0]["depth"], -1)

    def test_the_actual_read_queue_prefers_bodies_over_specs_and_java_namesakes(self):
        self.scan()
        reads = []
        for _ in range(2):
            raw = repo_sweep.lead(self.co, self.q, reads, query="Calculate_Part")
            self.assertTrue(raw)
            self.assertIn("тело PL", raw["artifact"])
            job = {k: raw[k] for k in ("action", "path", "line")}
            reads.append(
                dict(
                    owner="Q1",
                    source="src",
                    version=self.sha,
                    action=job,
                    git=True,
                    code=0,
                    out="read",
                    id=f"R{len(reads)}",
                )
            )
        self.assertEqual({r["action"]["path"] for r in reads}, {"flow/debit.PLP", "lib/amount.pkb"})

    def test_prior_java_reads_cannot_complete_a_new_pl_only_request(self):
        q = dict(id="Q1", quote="Проверь в PL+", code_hints="Проверь в PL+", plsql_only=True)
        co = SimpleNamespace(catalog={}, sources={}, reasons={})
        old = dict(
            owner="Q1",
            source="src",
            git=True,
            code=0,
            out="read",
            version="1" * 40,
            id="R",
            action=dict(action="read", path="old.java", line=1),
        )
        self.assertEqual(code_request.inspect(co, q, [old]), [])
        self.assertIn("Не удалось прочитать", q["code_gap"])

    def test_opaque_literals_are_not_calls_or_model_context(self):
        raw = """class T;
method APPLY_PAYMENT is
begin
  v := q'{hidden 'text' and
         fake_package.invoke()}';
  -- test.fake()
  x := 'other '' bogus.action()';
  call LIB_AUDIT.LogNow;
  ::[T].[LIB_AUDIT].
      Save_OK(x);
end;"""
        rows = list(repo_symbols.extract("audit.plp", raw))
        self.assertEqual(
            [(r[0], r[2]) for r in rows if r[1] == "call"],
            [("LIB_AUDIT.LogNow", 8), ("LIB_AUDIT.Save_OK", 10)],
        )
        view = "\n".join(line for _, line, _ in repo_reader._lines("audit.PLP", raw.encode()))
        self.assertNotRegex(view, "hidden|bogus|fake")
        self.assertNotRegex(str(rows), "hidden|bogus|fake")
        self.assertIn("Save_OK", view)
        with self.assertRaises(UnicodeDecodeError):
            repo_plsql.decode(b"select \x90")

    def test_identifiers_cannot_turn_an_operation_into_a_source_key(self):
        for text in (
            "Операция OP-510 попытка A4. Искать в PL+, а не в java.",
            "Операция OP_735, попытка А3. Только ПЛ+.",
            "Проверь операцию TX-992 и её статус",
            "operation OP_a42a-b1f2. Проверить PL/SQL",
            "Операция PAY_EVENT",
            "PL+ OP_001 CLIENT_ID ACCOUNT_NUMBER CUSTOMER_ID",
        ):
            with self.subTest(text=text):
                self.assertEqual(repo_plsql.hints(text), [])
                self.assertEqual(routing._targets(text)[2], [])
        self.assertEqual(
            repo_plsql.hints("Операция APPLY_PAYMENT. В PL+ LIB_AMOUNT.Calculate_Part"),
            ["APPLY_PAYMENT", "LIB_AMOUNT.Calculate_Part"],
        )

    def test_kb_operation_name_without_a_qualifier_is_a_source_anchor(self):
        co = SimpleNamespace(production=False)
        q = dict(
            quote="Ищи в PL+",
            code_required=True,
            plsql_only=True,
            source_symbols=["APPLY_PAYMENT", "LIB_AMOUNT.Calculate_Part"],
        )
        self.assertEqual(repo_sweep.context(co, q)[0], q["source_symbols"])
        data = "-- Комментарий\nprocedure Reopen is begin null; end;".encode("cp1251")
        self.assertIn("Reopen", list(repo_reader._lines("demo.prc", data))[1][1])

    def test_distant_package_owner_requires_real_same_line_git_definition(self):
        self.scan(padding=90)
        key = "LIB_AMOUNT.Calculate_Part"
        q = dict(self.q, code_hints="Ищи в PL+ " + key)
        path = "lib/amount.pkb"
        job = dict(action="read", path=path, line=92)
        lines = self.h.git("show", self.sha + ":" + path).splitlines()
        output = "\n".join(f"{path}:{i}: {lines[i - 1]}" for i in range(92, 97))
        row = dict(
            id="R14",
            owner="Q1",
            git=True,
            source="src",
            version=self.sha,
            code=0,
            action=job,
            out=output,
        )
        self.assertNotIn("package", output)
        self.assertIn(key, source_focus.coverage(q, [row]))
        self.assertFalse(source_focus.coverage(q, [row], self.co))
        self.assertEqual(q["pl_declarations"], {key: ["R14"]})
        self.assertIn(key, source_focus.coverage(q, [], self.co))
        for bad in (
            dict(row, version="a" * 40),
            dict(row, source_version="b" * 40),
            dict(row, owner="Q2"),
            dict(row, source="other"),
            dict(row, action=dict(job, revision="d" * 40)),
            dict(row, action=dict(job, line=93), out=f"{path}:93: begin {key}(12); end;"),
            dict(
                row,
                action=dict(job, line=93),
                out=f"{path}:93: procedure Calculate_Part(x number);",
            ),
            dict(
                row,
                action=dict(job, line=45),
                out=f"{path}:45: procedure Calculate_Part is begin null; end;",
            ),
            dict(
                row,
                action=dict(job, line=93),
                out=f"{path}:93: procedure OTHER.Calculate_Part is begin null; end;",
            ),
            dict(
                row,
                action=dict(job, path="other/different.pl+"),
                out=output.replace(path, "other/different.pl+"),
            ),
        ):
            with self.subTest(receipt=bad):
                self.assertIn(key, source_focus.coverage(q, [bad], self.co))
                self.assertEqual(q["pl_declarations"], {key: []})

        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE meta SET value=? WHERE key='sha'", ("d" * 40,))
        self.assertIn(key, source_focus.coverage(q, [row], self.co))
