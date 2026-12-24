"""Run with isolated synthetic receipts. No real settings, credentials or network."""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_code_flow
from test_acceptance import ROOT, Harness, call
from test_reconciliation_local import BASE, match

sys.path.insert(0, str(ROOT / "app"))
from investigator import case_work, mechanisms, memory, progress
from investigator.store import Case


class Journal(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.c = c = Case(Path(tmp.name), create=True)
        self.addCleanup(c.db.close)
        (c.path / "evidence").mkdir(exist_ok=True)
        c.deadline = time.time() + 8
        c.put("epoch", 1)
        c.put("config", dict(sources={}, timeout=3))
        c.save(
            dict(
                id="Q1",
                goal="incident",
                quote="ошибка расчёта",
                status="открыт",
                decision=None,
                local=None,
            )
        )

    def insert(self, ident, kind, src, code=0, out="", error="", *, pending=False, **fields):
        c = self.c
        t = time.time()
        action = dict(action=kind)
        if kind == "call":
            action.update(tool="kb_get_document", arguments={"max_tokens": 1500})
        intent = json.dumps(dict(source=src, action=action))
        c.db.execute(
            "insert into attempts values (?,?,?,?,?,?,?,?,NULL)",
            (ident, ident, 1, "Q1", kind, intent, t, t + 1),
        )
        if not pending:
            path = c.path / "evidence" / (ident + ".json")
            path.parent.mkdir(exist_ok=True)
            path.write_text(
                json.dumps(
                    dict(id=ident, code=code, out=out, error=error, start=t, end=t + 0.1, **fields)
                )
            )
            c.complete(c.rows()[-1])

    def test_four_mcp_outcomes_and_git_are_separate(self):
        self.insert("E1", "discover", "a", 1, error="Connection refused")
        self.insert("E2", "discover", "b", tools={"read": {}, "unsafe": {}})
        self.insert("E3", "call", "c", out='{"results":[]}')
        self.insert("E4", "call", "d", 1, error="max_tokens must be between 1 and 160")
        self.insert("E5", "clone", "git", 1, error="Permission denied (publickey)")
        self.insert("E6", "plan", "model", out="не умею работать с MCP")
        co = SimpleNamespace(
            c=self.c,
            sources={**{k: dict(kind="mcp") for k in "abcd"}, "git": dict(kind="git")},
            cfg={},
            excluded={},
            reasons={},
            catalog={
                "b": {
                    "tools": {"read": {"schema": {"properties": {"key": {}}, "required": ["key"]}}}
                }
            },
        )
        inventory = case_work.inventory(co)
        self.assertEqual(
            {k: v["state"] for k, v in inventory.items()},
            dict(a="offline", b="available", c="empty", d="schema_error", git="denied"),
        )
        self.assertIn("SSH", inventory["git"]["reason"])
        self.assertEqual(inventory["b"]["contracts"]["read"]["required"], ["key"])
        self.assertEqual(inventory["b"]["declared"], ["read", "unsafe"])
        self.c.put("inventory", inventory)
        shown = "\n".join(case_work.overview(self.c))
        for key in ("offline", "available", "empty", "schema_error", "denied"):
            self.assertIn(case_work.LABELS[key], shown)
        self.assertNotIn("не умею", shown)

    async def test_journal_queue_survives_interruption_unknown_is_not_failure(self):
        c = self.c
        self.insert("E1", "test", "loans", pending=True)
        work = progress.snapshot(c)["questions"][0]["work_queue"]
        self.assertEqual([(w["kind"], w["state"]) for w in work], [("experiment", "running")])
        await c.recover()
        self.assertEqual(c.receipt(c.rows()[0])["code"], 75)
        memory.archive(c)
        record = json.loads((c.path / "experience.json").read_text())["records"][0]
        self.assertEqual(record["unknown"], ["loans/test"])
        self.assertFalse(record["failures"])
        self.assertEqual(record["receipts"][0]["status"], "unknown")

    async def test_admission_before_spawn_and_cache_not_charged_twice(self):
        c = self.c
        c.put("config", dict(sources={}, timeout=4, case_calls=1, case_input_bytes=1))
        job = dict(
            type="model",
            role="smoke",
            payload={},
            cli={"command": "invalid", "args": []},
            version="",
        )
        with patch("asyncio.create_subprocess_exec") as spawn:
            self.assertEqual((await c.attempt("Q1", "m", "smoke", {}, job))["code"], 78)
            self.assertFalse(c.rows())
            c.put("config", dict(sources={}, timeout=4, case_calls=1))
            c.put("resources", dict(epoch=1, calls=1, input_bytes=700))
            self.assertEqual((await c.attempt("Q1", "next", "smoke", {}, job))["code"], 78)
            spawn.assert_not_called()
        self.insert("1:Q1:done", "test", "loans", out="normal=yes")
        self.assertEqual((await c.attempt("Q1", "done", "test", {}, {}))["out"], "normal=yes")
        self.assertEqual(c.get("resources")["calls"], 1)

    def test_reserve_keeps_two_places_for_sources(self):
        q = dict(code_required=True)
        prior = [{}] * 10
        self.assertTrue(case_work.reserve(q, 12, prior, {}, dict(action="call", tool="kb_search")))
        for src, job in [
            ({"kind": "git"}, dict(action="search")),
            ({}, dict(action="call", tool="get_file")),
            ({"attachment": True}, dict(action="lookup")),
        ]:
            self.assertFalse(case_work.reserve(q, 12, prior, src, job))


class Conclusions(unittest.TestCase):
    def test_false_reviewer_and_missing_exception_cannot_promote_incident(self):
        for extra in [
            dict(document_gaps=["exception not read"]),
            dict(local_match={"state": "ambiguous"}),
        ]:
            with self.assertRaises(ValueError):
                mechanisms.validate(
                    extra, dict(kind="incident", summary="всё проверено", accept=True)
                )
        with self.assertRaises(ValueError):
            mechanisms.validate(dict(plsql_only=True), dict(kind="trace", accept=True))
        with self.assertRaises(ValueError):
            mechanisms.validate({}, dict(kind="implementation", summary="Сторнируйте операцию."))

    def test_only_proven_multiple_final_postings_get_manual_review(self):
        d = dict(
            kind="incident",
            summary="Двойное списание",
            code=dict(id="E2"),
            history=dict(id="E1"),
            control="unchanged",
            evidence="E4",
        )
        for other, eligible in [
            (dict(BASE, eventType="notification"), False),
            (dict(BASE, postingId="P-2"), True),
            (dict(BASE, loanId="L-77", postingId="P-2"), False),
            (dict(BASE, status="REVERSED"), False),
        ]:
            q = dict(local_match=match(BASE, other), operation="OP-735", attempt="A4")
            self.assertFalse(mechanisms.recommendation(q))
            q.update(decision=d)
            self.assertEqual(bool(mechanisms.recommendation(q)), eligible)
            if eligible:
                self.assertIn("E4", mechanisms.recommendation(q))
                self.assertFalse(mechanisms.recommendation(dict(q, attempt="A9")))
                self.assertFalse(
                    mechanisms.recommendation(
                        dict(q, decision=dict(d, summary="Нет двойного списания"))
                    )
                )
                self.assertFalse(
                    mechanisms.recommendation(dict(q, decision=dict(d, history=dict(id="E8"))))
                )

    def test_numeric_scale_null_and_unreadable_operand(self):
        self.assertTrue(mechanisms.outcome("1000,00", ">=", "1000"))
        self.assertFalse(mechanisms.outcome("1000.0", ">", "1000.000"))
        self.assertTrue(mechanisms.outcome(None, "is null", "null"))
        self.assertIsNone(mechanisms.outcome(None, "<", "10"))
        self.assertIsNone(mechanisms.outcome("NaN", "=", "1"))
        self.assertIsNone(mechanisms.outcome("1", "<", "other.amount"))

    def test_failed_model_does_not_consume_whole_question(self):
        h = test_code_flow.CodeFlow()
        h.setUp()
        self.addCleanup(h.doCleanups)
        h.model.write_text(test_code_flow.MODEL)
        h.model.chmod(0o700)
        h.cfg.update(case_input_bytes=1)
        q = h.run_cli("run", "--complaint", test_code_flow.TICKET)
        self.assertTrue(h.paths)
        self.assertTrue(q["work_queue"])
        self.assertFalse(q["decision"])
        self.assertEqual(q["stop"], "Исчерпан бюджет входа модели")

    def test_twelve_calls_leave_resume_queue_with_same_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp))
            cfg = json.loads(h.cfg.read_text())
            h.cfg.write_text(json.dumps(dict(cfg, case_calls=12, checks_per_question=12)))
            h.run()
            first = h.status()
            self.assertEqual(first["state"], "готово")
            self.assertEqual(first["investigation_status"], "blocked")
            self.assertEqual(first["resources"]["calls"], 12)
            before = h.journal()
            self.assertEqual(len(before), 12)
            self.assertTrue(
                any(w["state"] == "blocked" for q in first["questions"] for w in q["work_queue"])
            )
            result = call([*h.base_cmd, "resume", h.case.name, "--extend"])
            self.assertEqual(result.returncode, 0, result.stderr)
            after = h.journal()
            self.assertGreater(len(after), 12)
            self.assertLessEqual(len(after), 24)
            self.assertEqual(before, after[:12])
            self.assertEqual(len({row["tag"] for row, _ in after}), len(after))

    def test_missing_checkout_falls_back_to_two_versioned_scm_reads(self):
        import test_corporate_route

        h = test_code_flow.CodeFlow()
        h.setUp()
        self.addCleanup(h.doCleanups)
        invoke = h.run_cli

        def with_invalid_checkout(*args):
            h.cfg["sources"] = {"broken": dict(kind="git", url=str(h.root / "unavailable.git"))}
            return invoke(*args)

        with patch.object(h, "run_cli", with_invalid_checkout):
            q, count, calls = test_corporate_route.run(h, remote=True)
        self.assertEqual(count, 1)
        self.assertTrue(
            any(kind == "clone" and result["code"] for _, kind, _, result in h.rows),
            [(k, r["code"]) for _, k, _, r in h.rows],
        )
        self.assertEqual(
            {(a["path"], a["sha"]) for t, a in calls if t == "get_file"},
            {("src/routine.plp", "e" * 40), ("src/logic.pkb", "e" * 40)},
        )
        self.assertEqual(q["coverage"]["files"], 2)
        self.assertFalse(q["decision"])
