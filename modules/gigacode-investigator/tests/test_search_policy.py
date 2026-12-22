"""Search-policy invariants independent of model and MCP access."""

import sys
import unittest
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from investigator.search_policy import context_window, diverse, ochiai, ordered


class SearchPolicyTests(unittest.TestCase):
    def test_diversity_recency_and_relevance(self):
        rows = ["payment blocked", "payment blocked", "payment retry"]
        self.assertEqual(diverse(rows, "payment", 3), rows)
        self.assertEqual(diverse(rows, "payment", 2), ["payment retry", "payment blocked"])
        self.assertEqual(diverse(rows, "payment", 0), [])
        older = "PaymentHandler ERR42"
        noise = [f"unrelated {n}" for n in range(100)]
        self.assertEqual(diverse([older, *noise], "payment handler ERR42", 1), [older])
        self.assertEqual(diverse(noise, "unknown", 1), [noise[-1]])

    def test_rank_code_and_graph(self):
        code = {"out": "read", "git": True, "action": {"action": "read"}}
        graph = {"out": "graph", "graph_hits": ["handler"]}
        plain = {"out": "ordinary"}
        self.assertEqual(diverse([code, graph, plain], "", 1), [code])
        self.assertEqual(diverse([graph, plain], "", 1), [graph])

    def test_window_keeps_relevant_code_tail_and_pins_without_mutating_receipts(self):
        hits = list(range(20))
        initial = [
            {"id": f"I{n}", "owner": "*", "out": "x" * 900, "graph_hits": hits} for n in range(52)
        ]
        later = [
            {"id": f"R{n}", "owner": "Q1", "out": "z" * 900, "graph_hits": hits} for n in range(25)
        ]
        later[0]["out"] = "PaymentHandler ERR42 " + "z" * 900
        evidence = initial + later
        original = deepcopy(evidence)
        q = {"quote": "payment handler ERR42", "pin": [row["id"] for row in later]}
        start, recent, pinned = context_window(evidence, q)
        self.assertEqual((len(start), len(recent), len(pinned)), (48, 10, 8))
        self.assertTrue(all(len(row["out"]) == 650 for row in start))
        self.assertEqual(recent[0]["out"], later[0]["out"])
        self.assertEqual([r["id"] for r in recent[-4:]], ["R21", "R22", "R23", "R24"])
        shown = {r["id"] for r in recent}
        eligible = [r["id"] for r in later if r["id"] not in shown]
        self.assertEqual([r["id"] for r in pinned], eligible[-8:])
        self.assertTrue(all(r["graph_hits"] == hits[:12] for r in start + recent + pinned))
        self.assertEqual(evidence, original)

    def test_schedule_respects_independence_novelty_and_catalog(self):
        q = {"operation": "OP42", "attempt": "T7", "quote": "payment declined"}
        old = dict(source="ledger", action="lookup", query="OP42 T7 payment declined")
        first = dict(source="ledger", action="lookup", query="OP42 T7 payment declined fee")
        same = dict(source="ledger", action="lookup", query="OP42 T7 payment")
        logs = dict(source="logs", action="lookup", query="OP42")
        unknown = dict(first, source="absent")
        prior = {"old": {"source": "ledger", "action": {"action": "lookup", "query": old["query"]}}}
        options = [unknown, old, same, logs, first, dict(first, artifact="new description")]
        catalog = {"ledger": {}, "logs": {}}
        ranked = ordered(options, q, prior.values(), catalog)
        self.assertEqual(ranked, [first, logs, same, old, unknown])
        self.assertEqual(ordered(options[:2], q, prior.values(), catalog), options[:2])

    def test_mcp_arguments_are_distinct_and_wrong_types_are_safe(self):
        args = dict(source="db", action="call", tool="find", arguments={"id": "P1"})
        other = dict(args, arguments={"id": "P2"})
        malformed = {"source": [], "action": {}, "query": []}
        result = ordered(
            [malformed, args, other, None],
            {"operation": "P2", "attempt": {}},
            iter([False, malformed]),
            {"db": {"tools": {"find": {}}}},
        )
        self.assertEqual(result, [other, args, malformed])
        self.assertEqual(ordered(None, None, None, None), [])


def event(test, outcome, line, file="src/p.py"):
    return {"event": "coverage", "file": file, "line": line, "test": test, "outcome": outcome}


def trial(*events, sha="a" * 40, source="payments", code=0):
    return {"source": source, "sha": sha, "code": code, "events": events}


class OchiaiTests(unittest.TestCase):
    def test_unique_tests_flaky_tests_and_replays(self):
        failing = trial(event("fa", "fail", 1), event("fa", "fail", 2), event("fb", "fail", 1))
        others = trial(event("pa", "pass", 2), event("flaky", "fail", 3), event("pa", "pass", 2))
        rerun = trial(event("flaky", "pass", 4), event("pa", "pass", 5))
        rows = ochiai([failing, others, rerun, failing])
        common = dict(source="payments", sha="a" * 40, path="src/p.py")
        self.assertEqual(
            rows,
            [
                dict(common, line=1, failed=2, passed=0, score=1.0),
                dict(common, line=2, failed=1, passed=1, score=0.5),
            ],
        )

    def test_source_revision_exit_status_and_malformed_events(self):
        fail = event("f", "fail", 1)
        ok = event("p", "pass", 2)
        runs = [
            trial(fail),
            trial(ok, source="logs"),
            trial(ok, sha="b" * 40),
            trial(ok, fail, sha="unspecified"),
            trial(ok, code=1),
            trial(ok, code=False),
            trial(
                None,
                {},
                dict(ok, event="log"),
                dict(ok, line=True),
                dict(ok, file="../external.py"),
                dict(ok, file="/tmp/not-repo.py"),
            ),
        ]
        self.assertEqual(ochiai(runs), [])


if __name__ == "__main__":
    unittest.main()
