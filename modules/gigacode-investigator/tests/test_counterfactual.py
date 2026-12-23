"""Run a real handler in disposable Git clones. No external service or model is needed."""

import json
import sys
import tempfile
import time
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from test_acceptance import git

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import active, counterfactual, experiments
from investigator.engine import Coordinator
from investigator.store import PROMPT_REV, Case

FIXTURE = """
import json, sys
def handle(x):
    return "duplicate" if x["a"] and x["b"] else "ok"
pair = json.load(sys.stdin)
print(json.dumps({key: handle(pair[key]) for key in ("normal", "boundary")}))
"""


def model():
    fields = ("a", "b", "c", "d")
    when = dict(op="and", args=["$" + k for k in fields])
    hypotheses = [
        {"id": key, "description": key, "when": expr, "then": "duplicate", "else": "ok"}
        for key, expr in (("together", when), ("never", False))
    ]
    return dict(
        domains={k: [False, True] for k in fields},
        normal=dict.fromkeys(fields, False),
        hypotheses=hypotheses,
        test={
            "source": "service",
            "check": "fixture",
            "input": {
                section: {k: "$" + section + "." + k for k in fields}
                for section in ("normal", "boundary")
            },
        },
    )


class Replay(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        repo = base / "origin"
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "fixture.py").write_text(FIXTURE)
        git(repo, "add", ".")
        git(
            repo,
            "-c",
            "user.name=Replay",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-qm",
            "case",
        )
        self.sha = git(repo, "rev-parse", "HEAD")
        journal = Case(base / "case", create=True)
        self.addCleanup(journal.db.close)
        journal.output = lambda _: None
        journal.deadline = time.time() + 60
        journal.put("instructions", PROMPT_REV)
        journal.put("epoch", 1)
        source = dict(kind="git", url=str(repo), checks={"fixture": [sys.executable, "fixture.py"]})
        journal.put("config", dict(timeout=10, checks_per_question=12, sources={"service": source}))
        self.co = Coordinator(journal)
        await self.co.source("service", "")
        self.state = dict(
            model=model(),
            model_version=1,
            trials=[],
            probes=[],
            mechanisms=["together", "never"],
            alive=["together", "never"],
            disputed_fields=[],
            observed={},
            unknown=list("abcd"),
        )
        self.q = dict(
            id="Q1", round=0, operation="", attempt="", hypotheses=[], notes=[], active=self.state
        )
        active._validate(self.state["model"])
        self.assertTrue(await active._run(self.co, self.q, self.state), self.q["notes"])
        self.assertEqual(self.state["trials"][0]["actual"], "duplicate")

    def _tests_run(self):
        return [r for r in self.co.c.rows("Q1") if r["kind"] == "test"]

    async def test_real_checks_shrink_and_do_not_resolve_incident(self):
        initial = deepcopy(self.state)
        self.assertTrue(await counterfactual.advance(self.co, self.q))
        info = counterfactual.view(self.q)
        self.assertEqual(info["status"], "minimal")
        self.assertEqual(info["retained"], ["a", "b"])
        self.assertEqual(
            [x["result"] for x in info["runs"]], ["restored", "kept", "restored", "restored"]
        )
        self.assertTrue(info["synthetic_only"])
        self.assertEqual(info["contradicted"], ["together"])
        self.assertEqual({k: v for k, v in self.state.items() if k != "replay"}, initial)
        self.assertIn("2 из 4", counterfactual.narrative(self.q)[0])
        self.assertEqual(experiments.comparisons(self.co.c, "Q1", self.state), [])
        with self.assertRaisesRegex(ValueError, "противоречит"):
            self.co.decide(self.q, {"kind": "incident", "hypothesis_id": "together"})
        with self.assertRaisesRegex(ValueError, "повтор"):
            self.co.decide(
                self.q,
                {"kind": "component", "evidence": info["runs"][0]["id"], "quote": "duplicate"},
            )
        self.assertNotIn("replay_kept", self.q["hypotheses"])
        self.assertEqual(len(self._tests_run()), 5)
        for row in self._tests_run()[1:]:
            intent = json.loads(row["intent"])
            self.assertTrue(intent["artifact"].startswith("replay:"))
            self.assertEqual(intent["source_version"], self.sha)
            self.assertEqual(intent["action"]["check"], "fixture")
            self.assertEqual(intent["action"]["input"]["normal"], dict.fromkeys("abcd", True))
            self.assertNotIn("files", intent["action"])
        saved = self.co.c.questions()[0]
        self.assertFalse(await counterfactual.advance(self.co, saved))
        self.assertEqual(len(self._tests_run()), 5)
        saved["active"]["deployed"] = "b" * 40
        self.assertIsNone(counterfactual.view(saved))
        self.assertEqual(counterfactual.narrative(saved), [])

    async def test_swapping_order_must_preserve_both_results(self):
        real = self.co.checks

        async def unstable(*a, **kwargs):
            await real(*a, **kwargs)
            kwargs["receipts"][0]["out"] = '{"normal":"duplicate","boundary":"duplicate"}'

        with patch.object(self.co, "checks", unstable):
            self.assertFalse(await counterfactual.advance(self.co, self.q))
        self.assertEqual(counterfactual.view(self.q)["status"], "inconclusive")
        self.assertEqual(len(self._tests_run()), 2)

    async def test_interruption_does_not_repeat_worker(self):
        real = self.co.checks

        async def aborted(*a, **kwargs):
            await real(*a, **kwargs)
            raise InterruptedError

        with patch.object(self.co, "checks", aborted), self.assertRaises(InterruptedError):
            await counterfactual.advance(self.co, self.q)
        self.assertEqual(len(self._tests_run()), 2)
        resumed = self.co.c.questions()[0]
        self.assertTrue(await counterfactual.advance(self.co, resumed))
        self.assertEqual(counterfactual.view(resumed)["status"], "minimal")
        self.assertEqual(len(self._tests_run()), 5)

    async def test_reserve_and_replay_budget_are_hard_limits(self):
        self.co.cfg["replay_max_checks"] = 0
        self.assertFalse(await counterfactual.advance(self.co, self.q))
        self.assertNotIn("replay", self.state)
        self.co.cfg["replay_max_checks"] = 2
        self.assertTrue(await counterfactual.advance(self.co, self.q))
        self.assertEqual(counterfactual.view(self.q)["status"], "partial")
        self.assertFalse(await counterfactual.advance(self.co, self.q))
        self.assertEqual(len(self._tests_run()), 3)
        self.assertIn("Минимальность не подтверждена", counterfactual.narrative(self.q)[0])

    async def test_reserve_prevents_extra_checks(self):
        self.co.cfg["checks_per_question"] = 3
        self.assertFalse(await counterfactual.advance(self.co, self.q))
        self.assertEqual(len(self._tests_run()), 1)
        self.assertEqual(counterfactual.view(self.q)["status"], "partial")

    async def test_budget_not_spent_on_infeasible_changes(self):
        self.state["model"]["constraints"] = [{"op": "eq", "args": ["$a", "$" + k]} for k in "bcd"]
        self.assertFalse(await counterfactual.advance(self.co, self.q))
        self.assertEqual(len(self._tests_run()), 1)
        self.assertEqual(counterfactual.view(self.q)["status"], "partial")

    async def test_reject_stale_or_unauthorized_fixture(self):
        for update in (dict(deployed="0" * 40), dict(conflict=True), dict(disputed_fields=["sha"])):
            with patch.dict(self.state, update):
                self.assertFalse(await counterfactual.advance(self.co, self.q))
        with patch.dict(self.co.sources["service"], {"checks": {}}):
            self.assertFalse(await counterfactual.advance(self.co, self.q))
        with patch.dict(self.state["test"], {"revision": "b" * 40}):
            self.assertFalse(await counterfactual.advance(self.co, self.q))
        with patch.dict(self.state["test"], {"files": {"test.py": "print(1)"}}):
            self.assertFalse(await counterfactual.advance(self.co, self.q))
        with patch.dict(self.state["trials"][0], {"actual": "forged"}):
            self.assertFalse(await counterfactual.advance(self.co, self.q))
        self.assertNotIn("replay", self.state)
        self.assertEqual(len(self._tests_run()), 1)

    async def test_ambiguous_receipt_never_proves_minimality(self):
        real = self.co.checks

        async def ambiguous(*a, **kwargs):
            await real(*a, **kwargs)
            kwargs["receipts"][0]["out"] = (
                '{"normal":"duplicate","boundary":"ok","boundary":"duplicate"}'
            )

        with patch.object(self.co, "checks", ambiguous):
            self.assertFalse(await counterfactual.advance(self.co, self.q))
        self.assertEqual(counterfactual.view(self.q)["status"], "inconclusive")
        self.assertEqual(counterfactual.view(self.q)["retained"], [])
        self.assertEqual(len(self._tests_run()), 2)


class DeltaDebugging(unittest.IsolatedAsyncioTestCase):
    async def test_interacting_fields_in_opposite_halves(self):
        async def probe(retained):
            return {"a", "d"} <= set(retained)

        self.assertEqual(await counterfactual._ddmin("abcd", probe), (("a", "d"), True))

    async def test_infeasible_removal_is_not_necessary(self):
        async def probe(retained):
            return None if "a" not in retained else False

        self.assertEqual(await counterfactual._ddmin("ab", probe), (("a", "b"), False))
