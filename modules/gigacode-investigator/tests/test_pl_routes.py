"""Acceptance cases for deterministic PL reading, independent of the model."""

import asyncio
import json
import unittest

import test_repo_plsql
from investigator import code_request, graph_query, repo_plsql, repo_sweep, source_focus, sources


class RouteCoverage(unittest.TestCase):
    def setUp(self):
        h = test_repo_plsql.PL()
        h.setUp()
        self.addCleanup(h.doCleanups)
        self.h = h

    def prepare(self, files):
        h = self.h

        def create(padding=0):
            h.sha = h.h.commit(files)

        h.create = create
        h.scan()
        q = h.q
        q["quote"] = q["code_hints"] = "Ищи в PL+ INTAKE_SHARE"
        q["required_symbols"] = ["PKG_FEE.Calc_Part"]
        q["source_symbols"] = ["IRRELEVANT_NAME", "PKG_FEE.Calc_Part"]
        asyncio.run(repo_sweep.ensure(h.co, q, "src"))
        self.reads = []
        self.q = q
        self.co = h.co

    def advance(self):
        job = repo_sweep.lead(self.co, self.q, self.reads)
        if not job:
            return False
        cmd = {k: job[k] for k in ("action", "path", "line")}
        result = sources.file_action(self.h.h.root, cmd, self.h.sha, 5)
        self.assertEqual(result["code"], 0)
        self.reads.append(
            dict(
                id=f"E{len(self.reads) + 1}",
                owner="Q1",
                source="src",
                action=cmd,
                git=True,
                version=self.h.sha,
                code=0,
                out=result["out"],
            )
        )
        return True

    def gap(self):
        return source_focus.coverage(self.q, self.reads, self.co)

    def test_overloads_and_alternative_require_each_definition_and_distant_amount(self):
        self.prepare(
            {
                "flow.plp": "procedure INTAKE_SHARE is begin PKG_FEE.Calc_Part(p_amount); end;",
                "spec.pks": "package PKG_FEE is procedure Calc_Part(p_amount number); end;",
                "extra.pkb": "package body UNRELATED as procedure Calc_Part is begin null; end; end;",
                "impl.pkb": "package body PKG_FEE as\nprocedure Calc_Part(p_amount in number) is begin\n"
                "if p_amount > 100 then v_amount := p_amount; end if;\nend;\n"
                + "\n" * 60
                + "procedure Calc_Part(p_amount in number, p_scale in number) is begin\n"
                + "\n" * 60
                + "if p_amount >= 100 then v_amount := round(p_amount, p_scale); end if;\n"
                "exception when others then rollback; end; end;",
                "extra.xyz": "this source is not known",
            }
        )
        self.assertTrue(self.advance())
        self.assertIn("PKG_FEE.Calc_Part", self.gap())
        self.assertTrue(self.advance())
        self.assertIn("PKG_FEE.Calc_Part", self.gap())
        self.assertTrue(self.advance())
        self.assertIn("PKG_FEE.Calc_Part", self.gap())
        self.assertTrue(self.advance())
        self.assertFalse(self.gap(), self.q["pl_routes"])
        self.assertEqual(
            [e["action"]["path"] for e in self.reads],
            ["flow.plp", "impl.pkb", "impl.pkb", "impl.pkb"],
        )
        mandatory = [r for r in self.q["pl_routes"] if r["required"]]
        self.assertEqual(len(mandatory), 3)
        self.assertTrue(all(r["state"] == "verified" for r in mandatory))
        self.assertNotIn("IRRELEVANT_NAME", str(mandatory))
        facts = self.q["pl_facts"]
        self.assertEqual({r["op"] for r in facts if r["kind"] == "condition"}, {">", ">="})
        self.assertTrue(
            {"assign", "pass", "exception", "rollback", "round", "input", "call"}
            <= {f["kind"] for f in facts}
        )
        self.assertTrue(all(r["receipt"] and r["sha"] == self.h.sha for r in facts))
        self.assertIn("округление", str(source_focus.narrative(self.q)))
        db = repo_sweep.database(self.co.c, "src", self.h.sha)
        task = self.q["sweeps"]["src"]["task"]

        def page(tool, key):
            return graph_query.query(self.h.h.root, db, task, tool, key)["rows"]

        self.assertEqual([row["path"] for row in page("excluded", "unsupported")], ["extra.xyz"])
        self.assertIn("pass", {r["kind"] for r in page("pl_sites", "pkg_fee.calc_part")})

    def test_synonym_definition_counts_only_after_the_alias_and_body_are_read(self):
        self.prepare(
            {
                "dispatch.plp": "procedure INTAKE_SHARE is begin PKG_FEE.Calc_Part(10); end;",
                "alias.sql": "create or replace synonym PKG_FEE for schema.NEW_FEES;",
                "impl.pkb": "package body NEW_FEES as procedure Calc_Part(x number) is begin null; end; end;",
            }
        )
        for _ in range(2):
            self.assertTrue(self.advance())
            self.assertIn("PKG_FEE.Calc_Part", self.gap())
        self.assertTrue(self.advance())
        self.assertFalse(self.gap(), self.q["pl_routes"])
        self.assertEqual(len(self.q["pl_declarations"]["PKG_FEE.Calc_Part"]), 2)

    def test_dynamic_sql_is_blocked_and_the_literal_is_not_evidence(self):
        self.prepare(
            {
                "dispatch.plp": "procedure INTAKE_SHARE is begin Calc_Part(10); end;",
                "impl.pkb": "package body PKG_FEE as procedure Calc_Part(x number) is begin\n"
                "execute immediate 'PRIVATE_CALL(101)';\n end; end;",
            }
        )
        self.assertTrue(self.advance())
        self.assertTrue(self.advance())
        self.assertIn("PKG_FEE.Calc_Part", self.gap())
        self.assertEqual({r["state"] for r in self.q["pl_routes"]}, {"verified", "blocked"})
        self.assertNotIn("PRIVATE_CALL", json.dumps(self.q))
        self.assertTrue(self.q["pl_limits"])

    def test_amount_without_a_routine_name_prioritizes_the_expression_and_its_header(self):
        self.prepare(
            {
                "a.plp": "procedure Foo is begin null; end;",
                "z.plp": "procedure Compute_Part is begin\n"
                + "\n" * 62
                + "v_sum := p_amount + p_fee;\nend;",
            }
        )
        self.co.sources["src"].update(
            branch="release/testing", url="ssh://git@example.invalid/TEAM/ledger.git"
        )
        self.q["quote"] = self.q["code_hints"] = "Неверная сумма. Только PL+."
        self.q["source_symbols"] = self.q["required_symbols"] = []
        asyncio.run(repo_sweep.ensure(self.co, self.q, "src"))
        self.assertTrue(self.advance())
        self.assertTrue(self.advance())
        self.assertFalse(self.gap())
        self.assertEqual([r["path"] for r in self.q["pl_windows"]], ["z.plp", "z.plp"])
        self.assertTrue(
            all(
                r["branch"] == "release/testing" and "ledger" in r["repository"]
                for r in self.q["pl_windows"]
            )
        )
        self.assertIn("assign", {r["kind"] for r in self.q["pl_facts"]})

    def test_unqualified_caller_is_a_possible_route_without_claiming_dispatch(self):
        self.prepare(
            {
                "dispatch.plp": "procedure INTAKE_SHARE is begin null; end;",
                "caller.sql": "procedure Other_Route is begin Calc_Part(42); end;",
                "impl.pkb": "package body PKG_FEE as procedure Calc_Part(x number) is begin null; end; end;",
            }
        )
        self.assertTrue(self.advance())
        self.assertTrue(self.advance())
        self.assertFalse(self.gap())
        candidate = next(r for r in self.q["pl_routes"] if r["symbol"] == "OTHER_ROUTE")
        self.assertFalse(candidate["required"])
        self.assertEqual(candidate["state"], "pending")
        self.assertTrue(self.advance())
        self.assertFalse(self.gap())
        self.assertIn("caller.sql", [r["path"] for r in self.q["pl_windows"]])

    def test_scope_keeps_two_symptoms_and_a_shared_instruction(self):
        ids = ["Сумма неверна.", "Платёж списали дважды."]
        text = "\n".join(
            [*ids, "Только PL+.", "Репозиторий EXAMPLE/ledger.", "Вложения: one.xlsx, two.xlsx"]
        )
        questions = source_focus.symptoms(
            [dict(quote=t, goal="incident") for t in text.splitlines()], text
        )
        self.assertEqual([q["quote"] for q in questions], ids)
        for q in questions:
            code_request.direct(q, text, "", single=False, checkout=None)
            source_focus.apply(q, {"a": {"attachment": True}, "b": {"attachment": True}})
            self.assertTrue(q["plsql_only"])
            self.assertEqual(q["source_scope"]["repositories"], ["EXAMPLE/ledger"])
            self.assertEqual(q["source_scope"]["attachments"], ["a", "b"])
            q["code_directions"] = ["Java тоже разрешена, как и PL+."]
            source_focus.apply(q)
            self.assertFalse(q.get("plsql_only"))
            self.assertIn("Java", q["source_scope"]["languages"])

    def test_explicit_amount_conditions_do_not_import_literals_or_ids(self):
        facts = list(
            repo_plsql.facts(
                "if p_amount is null then rollback; end if;\n"
                "if operation_id > 987654321 then fee:=100; end if;\n"
                "p_sum := 'sensitive'; -- if amount >= 30"
            )
        )
        self.assertEqual(facts[1]["op"], "is null")
        self.assertNotRegex(str(facts), "sensitive|987654321|30")


class PredicateShape(unittest.TestCase):
    def test_compound_conditions_and_nonliteral_results_have_no_branch_contract(self):
        body = "then return high; else return low; end if;"
        facts = [
            f for f in repo_plsql.facts("if x >= 10 and y < 3 " + body) if f["kind"] == "condition"
        ]
        self.assertEqual([f["simple"] for f in facts], [False, False])
        self.assertFalse(any("then_label" in f for f in facts))
        for expr in (
            "if x >= 10 then return 'high'; else return 'low'; end if;",
            "if x >= 10 then return high(); else return low; end if;",
            "if x >= 10 then\nreturn high; else return secret_key; end if;",
        ):
            fact = next(f for f in repo_plsql.facts(expr) if f["kind"] == "condition")
            self.assertTrue(fact["simple"])
            self.assertNotIn("then_label", fact)
        fact = next(f for f in repo_plsql.facts("if (x >= 10) " + body) if f["kind"] == "condition")
        self.assertEqual((fact["then_label"], fact["else_label"]), ("high", "low"))
