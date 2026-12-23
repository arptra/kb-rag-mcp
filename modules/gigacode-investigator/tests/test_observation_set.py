"""A set of observations is a request for evidence, never a set of measurements."""

import sys
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import solver


def rival(name, expr):
    return {"id": name, "description": name, "when": expr, "then": "reject", "else": "accept"}


def expr(op, *args):
    return {"op": op, "args": list(args)}


def model():
    return dict(
        domains={"amount": [999, 1000, 1001], "limit": [1000], "noise": [1, 2]},
        hypotheses=[
            rival("strict", expr("gt", "$amount", "$limit")),
            rival("inclusive", expr("ge", "$amount", "$limit")),
        ],
    )


class ObservationSet(unittest.TestCase):
    def setUp(self):
        self.spec = model()
        self.alive = ["strict", "inclusive"]

    def choose(self, facts=None, **options):
        return solver.next_observations(self.spec, facts or {}, self.alive, "accept", **options)

    def test_pair_is_minimal_without_inventing_limit(self):
        initial = deepcopy(self.spec)
        self.assertIsNone(solver.next_observation(self.spec, {}, self.alive, "accept"))
        self.assertEqual(self.choose(), ["amount", "limit"])
        self.assertEqual(self.choose({"amount": 1000}), ["limit"])
        self.assertEqual(self.choose({"limit": 1000}), ["amount"])
        self.assertEqual(self.choose({"amount": 1000, "limit": 1000}), [])
        self.assertEqual(self.choose({"amount": None}), ["amount", "limit"])
        self.assertEqual(solver.predictions(self.spec, {}), {"strict": None, "inclusive": None})
        self.assertEqual(initial, self.spec)

    def test_measurements_must_match_outcome_and_respect_constraints(self):
        self.spec["constraints"] = [expr("ne", "$amount", "$limit")]
        self.assertEqual(self.choose(), [])
        self.spec["constraints"] = [expr("eq", "$amount", "$noise")]
        self.assertEqual(self.choose(), [])
        self.spec["domains"]["noise"] = [1000]
        self.assertEqual(self.choose(), ["amount", "limit"])
        self.assertEqual(solver.next_observations(self.spec, {}, self.alive, "timeout"), [])
        self.assertEqual(solver.next_observations(self.spec, {}, ["strict"], "accept"), [])

    def test_one_missing_field_precedes_a_three_way_split(self):
        self.spec["domains"]["flag"] = [True, False]
        for h in self.spec["hypotheses"]:
            h["when"] = expr("and", "$flag", h["when"])
        self.assertEqual(self.choose(), ["amount", "flag", "limit"])
        self.assertEqual(self.choose({"flag": False}), [])
        self.spec["hypotheses"].append(rival("always", True))
        self.alive.append("always")
        self.assertEqual(self.choose(), ["flag"])

    def test_elapsed_time_and_node_budgets_are_hard_bounds(self):
        with patch("investigator.solver.monotonic", side_effect=[0, 1]):
            self.assertEqual(self.choose(timeout_ms=1), [])
        self.assertEqual(self.choose(max_nodes=1), [])
        self.assertEqual(self.choose(max_nodes=6), ["amount", "limit"])
        for bad in (0, -1, True):
            with self.assertRaises(ValueError):
                self.choose(max_nodes=bad)

    def test_singleton_choice_uses_all_domain_values(self):
        self.spec["domains"] = {"z": [True, False], "a": [True, False]}
        self.spec["hypotheses"] = [
            rival("strict", expr("and", "$z", False)),
            rival("inclusive", "$a"),
            rival("other", "$z"),
            rival("fourth", "$a"),
        ]
        self.alive = ["strict", "inclusive", "other", "fourth"]
        self.assertEqual(self.choose(), ["a"])
