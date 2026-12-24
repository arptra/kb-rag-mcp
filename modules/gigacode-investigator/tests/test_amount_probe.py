import sys
import unittest
from copy import deepcopy

import test_code_flow
from investigator import amount_probe
from test_acceptance import git
from test_pair_experiment import MODEL

RUNNER = """import json,sys
from decimal import Decimal
payload=json.load(sys.stdin)
assert payload["normal"]=={"base_amount":"81.20","fee":"0.00"}
assert payload["boundary"]=={"base_amount":"81.20","fee":"0.01"}
print(json.dumps({k:{"before":v,"after":str(Decimal(v["base_amount"])+Decimal(v["fee"]))} for k,v in payload.items()}))
"""


class AmountProbe(unittest.TestCase):
    def test_precommitted_amount_trace_does_not_prove_history(self):
        h = test_code_flow.CodeFlow()
        h.setUp()
        self.addCleanup(h.doCleanups)
        h.cfg.pop("mcp_settings")
        h.cfg.update(rounds=4, speculation=False)
        h.model.write_text(MODEL)
        h.model.chmod(0o700)
        for symbol, expr in [("BUILD_DEBT", "base_amount + fee"), ("PASS_DEBT", "base_amount")]:
            (h.repo / (symbol + ".plp")).write_text(
                f"procedure {symbol}(base_amount in number, fee in number, out_amount out number) is\n"
                f"begin\n  out_amount := {expr};\nend;\n"
            )
        (h.repo / "amounts.py").write_text(RUNNER)
        spec = {
            "assign": {"path": "BUILD_DEBT.plp", "line": 3},
            "pass": {"path": "PASS_DEBT.plp", "line": 3},
            "base": "base_amount",
            "increment": "fee",
            "output": "out_amount",
            "check": "amounts",
        }
        h.cfg["sources"]["loans"].update(
            contour="offline", checks={"amounts": [sys.executable, "amounts.py"]}, amount_probe=spec
        )
        git(h.repo, "add", ".")
        git(
            h.repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-qm",
            "trace",
        )
        q = h.run_cli(
            "run",
            "--complaint",
            "Расследуй неверную сумму просрочки.\nИщи в PL+ BUILD_DEBT и PASS_DEBT, а не в Java.",
        )
        self.assertFalse(q["decision"])
        self.assertEqual(
            len(q.get("amount_tests", {})),
            1,
            (q.get("code_gap"), q.get("pl_facts"), q.get("notes")),
        )
        (plan,) = q["amount_tests"].values()
        self.assertEqual(plan["observed"], ["81.20", "81.21"])
        self.assertEqual(plan["sha"], git(h.repo, "rev-parse", "HEAD"))
        self.assertEqual(
            {m["kind"]: m["status"] for m in q["mechanisms"] if m.get("test")},
            {"assign": "compatible", "pass": "falsified"},
        )
        ((ident, _, intent, test),) = [r for r in h.rows if r[1] == "test"]
        self.assertEqual(plan["receipt"], ident)
        self.assertEqual(set(plan["code"]), {v[0] for v in h.rows if v[1] == "read"})
        self.assertEqual(amount_probe._measure(plan, dict(test, intent=intent)), plan["observed"])
        for changes in (
            dict(version="f" * 40),
            dict(code=75),
            dict(out=test["out"].replace("81.20", "81.00", 1)),
            dict(out=test["out"].replace("81.21", "81.29")),
            dict(out='{"normal":1,"normal":2}'),
        ):
            self.assertIsNone(amount_probe._measure(plan, dict(test, intent=intent) | changes))
        spec2 = deepcopy(spec)
        spec2["assign"]["line"] = 4
        self.assertIsNone(amount_probe._plan("loans", plan["sha"], spec2, q["mechanisms"]))
