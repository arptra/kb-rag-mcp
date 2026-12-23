"""Approved synthetic contracts use only the branch actually read for this question."""

import json
import sys
import time
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import active, fixture, solver, trial

SHA = "a" * 40


def setup():
    spec = {
        "path": "credit.py",
        "line": 2,
        "check": "credit_test",
        "bind": {"loan.amount": "amount"},
        "normal": {"amount": 999},
        "then": "declined",
        "else": "approved",
    }
    source = {"kind": "git", "checks": {"credit_test": ["python3", "check.py"]}, "fixture": spec}
    row = {
        "id": "E3",
        "owner": "Q1",
        "source": "core",
        "version": SHA,
        "code": 0,
        "git": True,
        "action": {"action": "read", "path": "credit.py", "line": 1},
        "out": 'credit.py:2:     if loan["amount"] >= 1000:',
    }
    co = SimpleNamespace(
        sources={"core": source},
        catalog={"core": {"version": SHA, "checks": ["credit_test"]}},
        evidence=Mock(return_value=[row]),
        c=SimpleNamespace(
            deadline=time.time() + 60, rows=Mock(return_value=[]), event=Mock(), save=Mock()
        ),
        cfg={"checks_per_question": 4, "solver_backend": "python"},
        model=AsyncMock(side_effect=AssertionError("unexpected model call")),
        pin=Mock(),
        context=Mock(return_value={}),
        checks=AsyncMock(side_effect=AssertionError("unexpected test invocation")),
    )
    q = {"id": "Q1", "round": 0, "notes": [], "quote": "Кредит по заявке CLIENT-777 не одобрили."}
    return co, q, spec, row


class ConfiguredFixture(unittest.IsolatedAsyncioTestCase):
    async def test_no_model_call_and_no_inferred_client_fact(self):
        co, q, spec, _ = setup()
        original = deepcopy(spec)
        q["design_count"] = 2

        async def run(question, reply, *, receipts):
            (raw,) = reply["checks"]
            self.assertEqual(
                raw["input"], {"normal": {"amount": 999}, "boundary": {"amount": 1000}}
            )
            self.assertEqual(raw["revision"], SHA)
            self.assertNotIn("CLIENT-777", json.dumps(raw))
            intent = {k: raw[k] for k in ("artifact", "source", "predictions", "hypotheses")}
            intent["source_version"] = SHA
            intent["action"] = {k: raw[k] for k in ("action", "check", "input")}
            receipts.append(
                dict(
                    id="E4",
                    intent=intent,
                    version=SHA,
                    code=0,
                    out="normal=approved\nboundary=declined\n",
                    start=1,
                    end=2,
                )
            )
            return True

        co.checks = AsyncMock(side_effect=run)
        self.assertTrue(await active.advance(co, q))
        state = q["active"]
        self.assertEqual(state["model"]["domains"], {"amount": [999, 1000, 1001]})
        self.assertEqual(state["design"], "E3")
        self.assertEqual(state["design_source"], "fixture")
        self.assertEqual(state["trials"][0]["supported"], ["observed_branch"])
        self.assertEqual(len(state["alive"]), 2)
        self.assertFalse(state["observed"])
        self.assertEqual(spec, original)
        co.checks.assert_awaited_once()
        co.model.assert_not_awaited()

    async def test_supplied_domains_field_mapping_and_nested_payload(self):
        co, q, spec, row = setup()
        row["out"] = "credit.py:2: if loan.amount >= limit:"
        spec.update(
            domains={"amount": [999, 1000, 1001], "limit": [1000]},
            normal={"amount": 999, "limit": 1000},
            fields={"amount": "actualAmount"},
            outcome_field="decision",
            input={
                case: {"loan": {"amount": f"${case}.amount"}, "limit": f"${case}.limit"}
                for case in ("normal", "boundary")
            },
        )
        await active._design(co, q)
        model = q["active"]["model"]
        self.assertEqual(model["fields"], {"amount": "actualAmount"})
        self.assertEqual(model["outcome_field"], "decision")
        request = trial.build(model["test"], solver.solve(model, backend="python"))
        self.assertEqual(request["input"]["boundary"], {"loan": {"amount": 1000}, "limit": 1000})
        self.assertIsNot(model["test"]["input"], spec["input"])

    async def test_disabled_or_invalid_template_never_launches(self):
        for mutation in [
            lambda co, s, r: co.cfg.update(experiment_passes=0),
            lambda co, s, r: co.cfg.update(active_experiments=False),
            lambda co, s, r: co.catalog["core"].update(version="c" * 40),
            lambda co, s, r: co.catalog["core"].update(checks=[]),
            lambda co, s, r: r.update(source_version="b" * 40),
            lambda co, s, r: r["action"].update(revision="c" * 40),
            lambda co, s, r: co.sources["core"].pop("checks"),
            lambda co, s, r: s.update(check="auto_detected"),
            lambda co, s, r: s.update(argv=["arbitrary"]),
            lambda co, s, r: s.update(normal={"amount": 99999}),
            lambda co, s, r: s.update(domains=[]),
            lambda co, s, r: s.update(
                input={"normal": {"x": "$normal.amount"}, "boundary": {"x": "client-id"}}
            ),
            lambda co, s, r: co.evidence.return_value.append(dict(r, version="e" * 40)),
            lambda co, s, r: co.evidence.return_value.append(
                dict(r, out="credit.py:2: if loan.amount > 1000:")
            ),
        ]:
            with self.subTest(mutation=mutation):
                co, q, spec, row = setup()
                mutation(co, spec, row)
                self.assertFalse(await active.advance(co, q))
                co.checks.assert_not_awaited()
                co.model.assert_not_awaited()

    def test_require_exact_owned_successful_git_read(self):
        for change in [
            {"owner": "Q2"},
            {"git": False},
            {"version": "HEAD"},
            {"code": 1},
            {"action": {"action": "search", "path": "credit.py"}},
            {"out": "credit.py:3: if loan.amount >= 1000:"},
            {"source": "unrelated"},
        ]:
            with self.subTest(change=change):
                co, q, _, row = setup()
                row.update(change)
                self.assertIsNone(fixture.prepare(co, q))

    def test_do_not_synthesize_client_id_even_with_alias(self):
        co, q, spec, row = setup()
        spec["bind"] = {"loan.customerId": "amount"}
        row["out"] = "credit.py:2: if loan.customerId >= 1000:"
        with self.assertRaisesRegex(ValueError, "Идентификаторы"):
            fixture.prepare(co, q)

    async def test_without_template_legacy_design_path_remains_available(self):
        co, q, _, _ = setup()
        del co.sources["core"]["fixture"]
        co.model = AsyncMock(return_value={"code": 0, "id": "E8", "out": "{}"})
        await active._design(co, q)
        co.model.assert_awaited_once()
        self.assertNotIn("active", q)
