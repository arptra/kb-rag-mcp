"""Real coordinator, two PL sources, a silent planner and a pinned offline test adapter."""

import sys
import unittest

import test_code_flow
from test_acceptance import git

MODEL = """#!/usr/bin/env python3
import json,sys
if '--version' in sys.argv or '--help' in sys.argv:
    print('local model')
    sys.exit()
body=json.loads(sys.stdin.read().split('JSON вход:')[-1])
if 'ticket' in body:
    print(json.dumps(dict(questions=[dict(quote=line) for line in body['ticket'].splitlines()])))
else:
    print('{}')
"""

TICKET = (
    "Расследуй ошибку выбора лимита задолженности при погашении.\n"
    "Ищи в PL+ LIMIT_APPLY и LIMIT_PREVIEW, а не в Java."
)

# The adapter models the approved branch only. It is not an Oracle runtime.
RUNNER = """import json,sys
payload=json.load(sys.stdin)
assert payload == {'normal':{'amount':999},'boundary':{'amount':1000}}
print(json.dumps({k:'capped' if row['amount'] >= 1000 else 'regular'
                  for k,row in payload.items()}))
"""


class PairExperiment(unittest.TestCase):
    def run_case(self, with_adapter, *, reverse=False):
        h = test_code_flow.CodeFlow()
        h.setUp()
        self.addCleanup(h.doCleanups)
        self.h = h
        h.cfg.pop("mcp_settings")
        h.cfg.update(rounds=5, speculation=False)
        h.model.write_text(MODEL)
        h.model.chmod(0o700)
        for name, op in [("LIMIT_APPLY", ">="), ("LIMIT_PREVIEW", ">")]:
            first, second = (
                ("regular", "capped")
                if reverse and name == "LIMIT_PREVIEW"
                else ("capped", "regular")
            )
            (h.repo / (name + ".plp")).write_text(
                f"function {name}(amount in number) return varchar2 is\n"
                "  capped constant varchar2(8) := 'capped';\n"
                "  regular constant varchar2(8) := 'regular';\nbegin\n"
                f"  if amount {op} 1000 then\n"
                f"    return {first};\n  else\n    return {second};\n"
                "  end if;\nend;\n"
            )
        if with_adapter:
            (h.repo / "check_amount.py").write_text(RUNNER)
            h.cfg["sources"]["loans"].update(
                checks={"threshold": [sys.executable, "check_amount.py"]},
                contour="offline",
                fixture=dict(
                    path="LIMIT_APPLY.plp",
                    line=5,
                    normal={"amount": 999},
                    check="threshold",
                    then="capped",
                    **{"else": "regular"},
                ),
            )
        git(h.repo, "add", ".")
        git(
            h.repo,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=f@example.invalid",
            "commit",
            "-qm",
            "test two thresholds",
        )
        sha = git(h.repo, "rev-parse", "HEAD")
        q = h.run_cli("run", "--complaint", TICKET)
        reads = [
            (job["action"]["path"], r["version"])
            for _, kind, job, r in h.rows
            if kind == "read" and not r["code"]
        ]
        self.assertEqual(
            set(reads), {("LIMIT_APPLY.plp", sha), ("LIMIT_PREVIEW.plp", sha)}, q.get("code_gap")
        )
        self.assertFalse(q.get("decision"))
        self.assertEqual(q["status"], "частичный")
        return q, [row for row in h.rows if row[1] == "test"], sha

    def test_rival_conditions_get_the_same_control_and_exact_boundary(self):
        q, tests, sha = self.run_case(True)
        self.assertEqual(len(tests), 1)
        ident, _, job, result = tests[0]
        self.assertEqual(result["version"], sha)
        self.assertEqual(result["code"], 0)
        self.assertEqual(
            job["action"]["input"], {"normal": {"amount": 999}, "boundary": {"amount": 1000}}
        )
        branch = [m for m in q["mechanisms"] if m["kind"] == "condition"]
        self.assertEqual(
            {m["op"]: m["status"] for m in branch}, {">=": "compatible", ">": "falsified"}
        )
        self.assertTrue(all(m["test"] == ident for m in branch))
        self.assertEqual(
            {m["symbol"].split(".")[-1] for m in branch}, {"LIMIT_APPLY", "LIMIT_PREVIEW"}
        )

    def test_missing_adapter_neither_proves_nor_disproves_a_branch(self):
        q, tests, _ = self.run_case(False)
        self.assertFalse(tests)
        conditions = [m for m in q["mechanisms"] if m["kind"] == "condition"]
        self.assertEqual({m["op"]: m["status"] for m in conditions}, {">=": "open", ">": "open"})
        self.assertFalse(any(m.get("test") for m in conditions))

    def test_reversed_returns_change_the_rival_predictions(self):
        q, tests, _ = self.run_case(True, reverse=True)
        self.assertEqual(len(tests), 1)
        rival = next(m for m in q["mechanisms"] if m.get("op") == ">")
        self.assertTrue(rival["simple"])
        self.assertEqual((rival["then_label"], rival["else_label"]), ("regular", "capped"))
        self.assertEqual(rival["observations"][0]["predicted"], ["capped", "capped"])
        self.assertEqual(rival["observations"][0]["observed"], ["regular", "capped"])
        self.assertEqual(rival["status"], "falsified")
