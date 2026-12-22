"""A source condition generates a test on a pinned revision, never an incident fact."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import active, branches, solver, trial
from investigator.store import ACTIVE_REV, PROMPT_REV

SHA = "b" * 40


def read(code, path="Bank.java"):
    return dict(
        owner="Q1",
        git=True,
        source="service",
        version=SHA,
        code=0,
        id="E1",
        action=dict(action="read", path=path, line=1),
        out=f"{path}:5: {code}",
    )


class Boundary(unittest.TestCase):
    def test_generate_integer_boundary_from_checkout(self):
        (guard,) = branches.mine([read("if (entry.getAge() >= 30L) {")], "Q1")
        model = {
            "branch": {
                "id": guard["id"],
                "bind": {"entry.age": "age"},
                "then": "blocked",
                "else": "ok",
            },
            "normal": {"age": 29},
            "test": {
                "source": "service",
                "check": "fixture",
                "input": {"normal": {"age": "$normal.age"}, "boundary": {"age": "$boundary.age"}},
            },
        }
        self.assertEqual(branches.apply(model, [guard])["sha"], SHA)
        active._validate(model)
        self.assertEqual(model["domains"]["age"], [29, 30, 31])
        self.assertEqual(set(solver.predictions(model, {}).values()), {None})
        result = solver.solve(model)
        self.assertEqual(result["boundary"], {"age": 30})
        self.assertEqual(
            result["predictions"], {"observed_branch": "blocked", "rival_branch": "ok"}
        )
        self.assertEqual(trial.build(model["test"], result)["revision"], SHA)

    def test_comparison_getters_and_python(self):
        j = read("if (tx.getAmount().compareTo(limit) < 0) {")
        py = read('return "ok" if event["created"] >= active_from else "skip"', "subscription.py")
        guards = branches.mine([j, py], "Q1")
        self.assertEqual(guards[0]["when"], {"op": "lt", "args": ["$tx.amount", "$limit"]})
        self.assertEqual(
            guards[1]["when"], {"op": "ge", "args": ["$event.created", "$active_from"]}
        )
        self.assertEqual(guards[1]["line"], 5)

    def test_refuse_dynamic_conditions_and_unverified_sources(self):
        j = read("if (a < 3) {")
        for e in (
            dict(j, owner="Q2"),
            dict(j, git=False),
            dict(j, code=2),
            dict(j, version="head"),
            read("if (x < 2 || y < 3) {"),
            read("if (a.run() >= 5) {"),
            read("if handler() < 3:", "x.py"),
        ):
            self.assertFalse(branches.mine([e], "Q1"))
        (guard,) = branches.mine([j], "Q1")
        with self.assertRaises(ValueError):
            branches.apply({"branch": {"id": guard["id"]}, "test": {"source": "other"}}, [guard])
        with self.assertRaises(ValueError):
            branches.apply({"branch": {"id": "invented"}}, [guard])

    def test_minority_prediction_and_unknown_stay_in_the_prompt(self):
        versions = [{"id": str(i), "description": "dominant explanation"} for i in range(100)]
        ledger = {
            "model": {"hypotheses": versions},
            "alive": [h["id"] for h in versions],
            "mechanisms": [h["id"] for h in versions],
            "predictions": {h["id"]: "applied" for h in versions},
        }
        ledger["predictions"].update({"2": "skipped", "3": None})
        visible = active._window(ledger, "dominant explanation")
        self.assertEqual(len(visible), 24)
        self.assertTrue({"2", "3"} <= {h["id"] for h in visible})
        self.assertEqual(len(ledger["alive"]), 100)
        self.assertIsNone(active.coverage_read({}, []))

    def test_old_protocol_can_be_resumed(self):
        self.assertEqual(ACTIVE_REV, "836f49910101e39f")
        self.assertNotEqual(ACTIVE_REV, PROMPT_REV)
