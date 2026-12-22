import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator.solver import evaluate, next_observation, predictions, solve, validate


def op(name, *args):
    return {"op": name, "args": list(args)}


def hypothesis(name, condition):
    return {
        "id": name,
        "description": name,
        "when": condition,
        "then": "applied",
        "else": "skipped",
    }


def activation():
    return {
        "domains": {
            "created": ["09:59", "10:00"],
            "processed": ["09:59", "10:01"],
            "active_from": ["10:00"],
        },
        "normal": {"created": "10:00"},
        "constraints": [op("le", "$created", "$processed")],
        "hypotheses": [
            hypothesis("creation", op("ge", "$created", "$active_from")),
            hypothesis("processing", op("ge", "$processed", "$active_from")),
        ],
    }


class Solver(unittest.TestCase):
    def test_choose_one_missing_fact_among_unrelated_unknowns(self):
        model = activation()
        model["domains"]["account"] = [1, 2]
        alive = ["creation", "processing"]
        facts = {"created": "09:59", "processed": "10:01"}
        self.assertEqual(next_observation(model, facts, alive, "skipped"), "active_from")
        self.assertIsNone(
            next_observation(model, {**facts, "active_from": "10:00"}, alive, "skipped")
        )

    def test_unknown_is_not_false(self):
        observed = {"pending": None}
        for expr in (
            op("eq", "$missing", False),
            op("ne", "$pending", True),
            op("not", "$missing"),
            op("or", "$missing", False),
            op("and", True, "$pending"),
            op("le", "$missing", "$pending"),
        ):
            self.assertIsNone(evaluate(expr, observed))
        self.assertIs(evaluate(op("and", "$missing", False), {}), False)
        self.assertIs(evaluate(op("or", "$pending", True), observed), True)
        self.assertIs(evaluate(op("eq", 0, False), {}), False)
        self.assertIs(evaluate(op("ne", True, 1), {}), True)
        self.assertIs(evaluate(op("eq", 1, 1.0), {}), True)

    def test_synthetic_inputs_never_complete_partial_measurements(self):
        model = activation()
        self.assertEqual(
            predictions(model, {"created": "09:59"}), {"creation": None, "processing": None}
        )
        for value in (None, False, 1, []):
            self.assertEqual(
                predictions(
                    model, {"created": value, "processed": "11:00", "active_from": "10:00"}
                ),
                {"creation": None, "processing": "applied"},
            )

    def test_control_and_counterexample_must_be_reachable(self):
        model = activation()
        case = solve(model)
        self.assertEqual(
            case["normal"], dict(created="10:00", processed="10:01", active_from="10:00")
        )
        self.assertEqual(case["boundary"], dict(case["normal"], created="09:59"))
        self.assertEqual(case["control"], {"creation": "applied", "processing": "applied"})
        self.assertEqual(case["predictions"], {"creation": "skipped", "processing": "applied"})
        self.assertEqual(case["score"], 1)
        self.assertIsNone(solve(model, tried=[case["boundary"]]))
        self.assertIsNone(solve(model, alive=["processing"]))
        self.assertIsNone(solve(dict(model, normal={"created": "10:00", "processed": "09:59"})))
        model["constraints"].append(op("eq", "$created", "$processed"))
        self.assertIsNone(solve(model))

    def test_best_split_changes_after_elimination(self):
        model = {
            "domains": {"x": [0, 1, 2, 3, 4]},
            "hypotheses": [hypothesis(f"h{i}", op("ge", "$x", i)) for i in range(1, 5)],
        }
        case = solve(model)
        self.assertEqual(case["boundary"], {"x": 2})
        self.assertEqual(case["score"], 4)
        self.assertEqual(set(case["control"].values()), {"skipped"})
        followup = solve(model, alive=["h3", "h4"], tried=[case["boundary"]])
        self.assertEqual(followup["boundary"], {"x": 3})
        self.assertEqual(followup["score"], 1)
        self.assertEqual(len(followup["predictions"]), 4)
        self.assertEqual(solve(model), case)
        self.assertIsNone(solve(dict(model, constraints=[op("gt", "$x", 3)])))

    def test_single_change_preferred_and_ties_stable(self):
        model = {
            "domains": {"a": [False, True], "b": [False, True]},
            "normal": {"a": True, "b": True},
            "hypotheses": [
                hypothesis("both", op("and", "$a", "$b")),
                hypothesis("always", True),
            ],
        }
        case = solve(model)
        self.assertEqual(case["boundary"], {"a": False, "b": True})
        model["constraints"] = [op("eq", "$a", "$b")]
        self.assertEqual(solve(model)["boundary"], {"a": False, "b": False})
        model["normal"] = {"a": False}
        self.assertIsNone(solve(model))

    def test_no_split_even_when_several_inputs_feasible(self):
        model = activation()
        model["constraints"].append(op("ge", "$created", "$active_from"))
        model["domains"]["processed"].append("10:02")
        self.assertIsNone(solve(model))

    def test_reject_unsafe_or_invalid_specs_before_enumeration(self):
        model = activation()
        nested = True
        for _ in range(14):
            nested = op("not", nested)
        invalid = [
            dict(model, constraints=[expr])
            for expr in (
                nested,
                op("and", *([True] * 256)),
                op("call", "x", "y"),
                op("lt", "09:59", 1),
                op("lt", True, False),
                op("eq", "$absent", 1),
                op("and", 1, 2),
                op("gt", 1),
                op("not", False, True),
                None,
                "__import__('os')",
                {"op": [], "args": []},
            )
        ]
        invalid += [
            dict(model, domains=dict(model["domains"], x=items))
            for items in (
                [1, True],
                [1, 1.0],
                [None],
                [float("nan")],
                [float("inf")],
                [],
                [{}],
                list(range(33)),
            )
        ]
        invalid += [
            None,
            [],
            {"domains": {}},
            dict(model, normal={"created": "20:00"}),
            dict(model, hypotheses=model["hypotheses"] * 2),
            dict(
                model,
                domains=dict(model["domains"], x=list(range(32)), y=list(range(32)), z=[0, 1]),
            ),
        ]
        for bad in invalid:
            with self.subTest(spec=bad), self.assertRaises(ValueError):
                validate(bad)
