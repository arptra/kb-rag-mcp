import random
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
from itertools import product
from pathlib import Path
from unittest.mock import patch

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
                list(range(16385)),
            )
        ]
        invalid += [
            None,
            [],
            {"domains": {}},
            dict(model, normal={"created": "20:00"}),
            dict(model, hypotheses=model["hypotheses"] * 2),
        ]
        for bad in invalid:
            with self.subTest(spec=bad), self.assertRaises(ValueError):
                validate(bad)


class ScalableSearch(unittest.TestCase):
    def test_no_fixed_hypothesis_or_domain_cap(self):
        model = {
            "domains": {"x": list(range(101)), "other": list(range(50))},
            "normal": {"x": 0, "other": 0},
            "hypotheses": [hypothesis(f"h{i}", op("ge", "$x", i)) for i in range(1, 101)],
        }
        info = {}
        case = solve(model, backend="python", diagnostics=info, timeout_ms=5000)
        self.assertEqual(case["score"], 2500)
        self.assertEqual(len(case["predictions"]), 100)
        self.assertEqual(case["boundary"], {"x": 50, "other": 0})
        self.assertTrue(info["optimal"])

    def test_large_grid_finds_useful_witness_within_partial_budget(self):
        model = {
            "domains": {f"x{i}": [False, True] for i in range(40)},
            "hypotheses": [hypothesis(f"h{i}", f"$x{i}") for i in range(40)],
        }
        info = {}
        case = solve(model, backend="python", max_nodes=2000, diagnostics=info)
        self.assertEqual(case["score"], 400)
        self.assertTrue(all(x is False for x in case["normal"].values()))
        self.assertEqual(info["combinations"], 2**40)
        self.assertFalse(info["complete"])
        self.assertEqual(info["reason"], "node_limit")
        self.assertLessEqual(info["nodes"], 2000)
        self.assertIsNone(solve(model, backend="python", max_nodes=1, diagnostics=info))
        self.assertFalse(info["complete"])

    def test_prunes_conflicting_prefixes_and_verifies_upper_bound(self):
        model = {
            "domains": {f"x{i}": [False, True] for i in range(60)},
            "constraints": [op("eq", f"$x{i}", True) for i in range(1, 60)],
            "hypotheses": [hypothesis("x", "$x0"), hypothesis("never", False)],
        }
        info = {}
        witness = solve(model, diagnostics=info, backend="python", max_nodes=300)
        self.assertTrue(all(witness["boundary"].values()))
        self.assertTrue(info["optimal"])
        self.assertLess(info["nodes"], 300)
        self.assertIsNone(
            solve(model, tried=[witness["boundary"]], backend="python", diagnostics=info)
        )
        self.assertTrue(info["complete"])
        self.assertLess(info["nodes"], 1000)

    def test_fallback_keeps_verified_witness_and_exposes_status(self):
        for reason in ("unavailable", "unknown", "timeout", "optimal"):
            proposal = dict(reason=reason, pair=({}, {}), score=1)
            with patch("investigator.solver_z3.search", return_value=proposal):
                info = {}
                case = solve(activation(), backend="z3", diagnostics=info)
                self.assertEqual(case["boundary"]["created"], "09:59")
                self.assertEqual(info["backend"], "python")
                self.assertTrue(info["fallback"].startswith("z3:"))

    @unittest.skipUnless(find_spec("z3"), "optional z3-solver binding")
    def test_z3_threads_and_unsat(self):
        def run(i):
            info = {}
            spec = activation()
            spec["domains"].update(signed=[-4, 1.25], flag=[True, False], letter=["а", "ё"])
            spec["constraints"].extend(
                [
                    op("ge", "$signed", 1.15),
                    op("ne", "$flag", 1),
                    op("not", op("eq", "$flag", False)),
                    op("lt", "$letter", "ё"),
                ]
            )
            if i % 2:
                spec["constraints"].append(op("lt", "$signed", 0))
            result = solve(spec, backend="z3", diagnostics=info, timeout_ms=8_000)
            self.assertEqual(info["backend"], "z3", info)
            self.assertTrue(info["complete"])
            if i % 2:
                self.assertIsNone(result)
                self.assertEqual(info["reason"], "unsat")
            else:
                self.assertEqual(result["boundary"]["letter"], "а")
                self.assertEqual(result["boundary"]["signed"], 1.25)
                self.assertIs(result["boundary"]["flag"], True)
                self.assertEqual(result["score"], 1)

        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(run, range(6)))

    def test_differential_against_exhaustive_pairs(self):
        generator = random.Random(42)
        names = ["a", "b", "c"]
        domain = [0, 1, 2]
        for i in range(100):
            model = {
                "domains": {name: domain for name in names},
                "normal": {generator.choice(names): generator.choice(domain)},
                "constraints": [op(generator.choice(["ne", "gt", "le", "ge"]), "$a", "$b")],
                "hypotheses": [
                    hypothesis(
                        f"h{h}",
                        op(
                            generator.choice(["lt", "ge", "eq", "ne"]),
                            "$" + generator.choice(names),
                            generator.choice(domain),
                        ),
                    )
                    for h in range(4)
                ],
            }
            possible = [dict(zip(names, row, strict=True)) for row in product(domain, repeat=3)]
            possible = [r for r in possible if evaluate(model["constraints"][0], r)]
            tried = generator.sample(possible, min(len(possible), 2))

            def rank(control, boundary):
                values = list(predictions(model, boundary).values())
                split = sum(x != y for j, x in enumerate(values) for y in values[:j])
                common = len(set(predictions(model, control).values())) == 1
                one = sum(control[k] != boundary[k] for k in names) == 1
                return split, common, one

            best = max(
                (
                    rank(c, b)
                    for c in possible
                    if model["normal"].items() <= c.items()
                    for b in possible
                    if b != c and b not in tried
                ),
                default=(0, False, False),
            )
            for backend in ["python"] + (["z3"] if i < 10 and find_spec("z3") else []):
                info = {}
                answer = solve(model, tried=tried, backend=backend, diagnostics=info)
                self.assertTrue(info["complete"])
                self.assertEqual(info["backend"], backend, info)
                if best[0]:
                    self.assertIsNotNone(answer)
                    self.assertEqual(rank(answer["normal"], answer["boundary"]), best)
                else:
                    self.assertIsNone(answer)
