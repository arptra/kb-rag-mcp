import random
import sys
import tempfile
import unittest
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import sources
from investigator.common import dump
from investigator.engine import Coordinator
from investigator.resolver import assess, identity, match, observations, observe, rank

PROBE = dict(
    fact="Какой статус обработки указан у потребителя для E42, попытки A7?",
    action="lookup",
    source="reader",
    query="E42 A7",
    channel="consumer",
    expected={"lost": "ack=false", "late": "ack=true", "done": "ack=true"},
)
CALL = dict(
    PROBE,
    action="call",
    source="ledger",
    tool="lookup_audit",
    arguments={"operation_id": "E42", "attempt_id": "A7"},
)
EVENT = {"operation_id": "E42", "attempt_id": "A7", "ack": False}
LOG = "op=E42 attempt=A7 ack=false"


def receipt(out, probe=PROBE, code=0):
    keys = ["action", "query"] if probe["action"] == "lookup" else ["action", "tool", "arguments"]
    return dict(
        code=code,
        out=out if isinstance(out, str) else dump(out),
        intent=dict(source=probe["source"], action={k: probe[k] for k in keys}),
    )


class Resolver(unittest.TestCase):
    def test_wide_models_partial_forecasts_and_redundant_queries(self):
        alive = [f"h{i}" for i in range(6001)]
        expected = {h: f"ack={str(i % 2 == 0).lower()}" for i, h in enumerate(alive[:-1])}
        wide = dict(PROBE, expected=expected)
        narrow = dict(PROBE, expected={"h0": "ack=false", "h1": "ack=true"})
        top, second = rank([narrow] * 40 + [wide], alive)
        self.assertEqual(top["score"], 9_000_000)
        self.assertEqual(top["coverage"], 6000)
        self.assertEqual(second["score"], 1)
        result = assess(top, receipt(EVENT), "E42", "A7", alive)
        self.assertEqual(result["unknown"], ["h6000"])
        self.assertEqual(result["supported"], alive[1::2])
        self.assertIs(result["value"], False)
        self.assertFalse(result["conflict"])

    def test_random_forecasts_agree_with_pairwise_oracle(self):
        rng = random.Random(349)
        for _ in range(100):
            alive = list(map(str, range(rng.randint(2, 52))))
            expected = {h: "ack=" + str(rng.randrange(4)) for h in alive if rng.random() < 0.8}
            split = sum(expected[a] != expected[b] for a, b in combinations(expected, 2))
            ranked = rank([dict(PROBE, expected=expected)], alive)
            self.assertEqual(ranked[0]["score"] if ranked else 0, split)

    def test_rank_adapts_to_history_and_uses_new_channel_on_ties(self):
        alive = list(PROBE["expected"])
        posting = dict(CALL, channel="posting")
        choices = [PROBE, posting]
        self.assertEqual(rank(choices, alive)[0]["source"], "reader")
        for row in (
            dict(source="reader", code=1),
            dict(source="reader", value=None),
            dict(source="reader", value=False, seconds=90),
            dict(source="other", channel="consumer"),
        ):
            self.assertEqual(rank(choices, alive, history=[row])[0]["source"], "ledger")
        result = assess(PROBE, dict(receipt(EVENT), start=1, end=3.5), "E42", "A7", alive)
        self.assertEqual(result["seconds"], 2.5)
        known = dict(result, source="reader")
        self.assertEqual(rank(choices, alive, history=[known])[0]["source"], "ledger")
        fast = rank(choices, alive, history=[dict(known, seconds=0)])
        self.assertEqual(fast[0]["source"], "reader")

    def test_conflicts_are_distinct_from_silence_and_bound_to_job(self):
        rows = [dict(EVENT, count=0), dict(EVENT, count=0, ack=True)]
        result = receipt(rows)
        values, conflicts = observations(result, "E42", "A7", ["ack", "count", "absent"])
        self.assertEqual(values, {"count": 0})
        self.assertEqual(conflicts, {"ack"})
        alive = list(PROBE["expected"])
        conflict = assess(PROBE, result, "E42", "A7", alive)
        self.assertTrue(conflict["conflict"])
        self.assertIsNone(conflict["value"])
        unrelated = (receipt([]), receipt(rows, CALL), receipt(EVENT, CALL), receipt(rows, code=1))
        for other in unrelated:
            missing = assess(PROBE, other, "E42", "A7", alive)
            self.assertFalse(missing["conflict"])
            self.assertIsNone(missing["value"])
            self.assertEqual(missing["supported"], [])
            self.assertEqual(missing["unknown"], [])

    def test_anchor_requires_a_single_record_and_unique_pair(self):
        anchor = "ORD-1943"
        event = dict(EVENT, order_id=anchor)
        probe = dict(CALL, arguments={"order": anchor})
        expected = ("E42", "A7")
        self.assertEqual(identity(receipt({"rows": [event, event]}, probe), anchor), expected)
        self.assertEqual(identity(receipt("order=ORD-1943 " + LOG), anchor), expected)
        self.assertEqual(identity(receipt(LOG), "E42"), expected)
        self.assertEqual(identity(receipt(dict(EVENT, externalId=12345)), "12345"), expected)
        for out in (
            "ORD-1943 " + LOG,
            "order=ORD-19430 " + LOG,
            "order=ORD-1943\n" + LOG,
            "order=ORD-1943 op=E42\norder=ORD-1943 attempt=A7",
            "query: order=ORD-1943 " + LOG,
            {"query": anchor, "rows": [EVENT]},
            {"order": anchor, "rows": [EVENT]},
            {"rows": [event, dict(event, attempt_id="A9")]},
            {"rows": [dict(event, operation="other")]},
            {"rows": [dict(event, attempt_id=None)]},
            {"params": event},
            dict(EVENT, query=anchor),
            dict(EVENT, status=anchor),
            dict(EVENT, order=anchor + "9"),
        ):
            with self.subTest(out=out):
                self.assertIsNone(identity(receipt(out, probe), anchor))
        for wrong in ("A7", "Z1", "ORD", "ORD-", "ORD-194", None, 1234):
            self.assertIsNone(identity(receipt(event, probe), wrong))
        self.assertIsNone(identity(receipt(event, probe, 1), anchor))
        self.assertIsNone(identity(receipt(event, dict(probe, arguments=event)), anchor))
        self.assertIsNone(identity(receipt(event, dict(probe, action="test")), anchor))

    def test_real_history_lookup_and_stdio_mcp(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            order = "ORD-1943"
            sha = "b" * 40
            (base / "trace.log").write_text("order=" + order + " " + LOG)
            (base / "stand.json").write_text(dump({"order": order, "sha": sha}))
            cfg = base / "settings.json"
            fixture = Path(__file__).resolve().with_name("discovery_mcp.py")
            cfg.write_text(
                dump(
                    {
                        "mcpServers": {
                            "ops": {
                                "command": sys.executable,
                                "args": [str(fixture), "ops", folder],
                            }
                        }
                    }
                )
            )
            co = SimpleNamespace(
                sources={
                    "reader": {"kind": "history_files", "path": str(base / "trace.log")},
                    "ledger": {"kind": "mcp", "server": "ops", "settings": str(cfg)},
                    "docs": {"kind": "mcp", "server": "corp-kb"},
                },
                catalog={
                    "reader": {},
                    "ledger": {"tools": {"lookup_audit": {"schema": {"required": ["order"]}}}},
                    "docs": {},
                },
            )
            self.assertFalse(
                Coordinator.history(co, "docs", {"action": "call", "tool": "kb_search"})
            )
            for probe in (
                PROBE,
                dict(
                    CALL,
                    arguments={"order": order},
                    expected={"late": "filter=passed", "lost": "filter=blocked"},
                ),
            ):
                (raw,) = rank([probe], ["lost", "late"])
                name, job, *_ = Coordinator.normalize(co, raw)
                self.assertTrue(Coordinator.history(co, name, job))
                result = sources.execute(co.sources[name], None, job, "", 10)
                self.assertEqual(result["code"], 0, result["error"])
                result["intent"] = {"source": name, "action": job}
                if name == "reader":
                    self.assertEqual(identity(result, order), ("E42", "A7"))
                    self.assertEqual(match(raw, result, "E42", "A7"), ["lost"])
                else:
                    self.assertIsNone(identity(result, order))  # bare order prefix in a text line
                    self.assertEqual(identity(result, "E42"), ("E42", "A7"))
                    self.assertEqual(observe(result, "E42", "A7", "sha"), sha)
                    self.assertEqual(match(raw, result, "E42", "A7"), ["late"])

    def test_rank_counts_pairs_on_remaining_versions_and_skips_dependent_source(self):
        separate = dict(
            CALL,
            channel="posting",
            expected={"lost": "status=cancel", "late": "status=queued", "done": "status=done"},
        )
        both = [PROBE, separate]
        active = list(PROBE["expected"])
        top, next_best = rank(both, active)
        self.assertEqual([top["score"], next_best["score"]], [3, 2])
        self.assertEqual(top["field"], "status")
        self.assertEqual(top["predictions"], [top["expected"][h] for h in top["hypotheses"]])
        self.assertEqual(top["artifact"], separate["fact"])
        self.assertEqual(rank(both, active, ["ledger"]), [next_best])
        self.assertEqual([r["source"] for r in rank(both, ["late", "done"])], ["ledger"])
        (confirm,) = rank([PROBE], ["done"])
        self.assertEqual(confirm["score"], 0)
        self.assertEqual(confirm["hypotheses"], ["done", "lost"])

    def test_reject_ambiguous_or_incomplete_predictions_and_invalid_jobs(self):
        candidates = [[], {}, None] + [
            dict(PROBE, **changes)
            for changes in (
                dict(fact=""),
                dict(action="test"),
                dict(action="call", tool="read", arguments="E42"),
                dict(channel=["outbox"]),
                dict(source="bad name"),
                dict(expected={"lost": "ack=true", "done": "ack=true"}),
                dict(expected={"lost": "ack=true", "done": "seen=false"}),
                dict(expected={"lost": "ack=true", "done": "ack=unknown"}),
                dict(expected={"lost": "ack=true", "late": "ack=false"}),
                dict(expected={"lost": "attempt=A7", "done": "attempt=A8"}),
                dict(expected={"lost": "query=lost", "done": "query=done"}),
            )
        ]
        self.assertEqual(rank(candidates, ["lost", "done"]), [])
        self.assertEqual(rank([PROBE], []), [])

    def test_observe_real_log_typed_values_and_repeated_records(self):
        record = LOG + " created=09:59 processed=10:01 count=0"
        result = receipt(f"trace.log:2: {record}\ntrace.log:4: {record}")
        self.assertIs(observe(result, "E42", "A7", "ack"), False)
        self.assertEqual(observe(result, "E42", "A7", "created"), "09:59")
        self.assertEqual(observe(result, "E42", "A7", "processed"), "10:01")
        self.assertIs(type(observe(result, "E42", "A7", "count")), int)
        self.assertIsNone(observe(result, "E42", "A7", "missing"))
        self.assertIsNone(observe(receipt(dict(EVENT, count=2**300)), "E42", "A7", "count"))
        (probe,) = rank([PROBE], ["lost", "done"])
        self.assertEqual(match(probe, result, "E42", "A7"), ["lost"])
        result = receipt({"record": "order=R9 op=E42 attempt=A7 ack=true"})
        self.assertEqual(match(probe, result, "E42", "A7"), ["late", "done"])
        self.assertEqual(match(probe, receipt("[INFO] " + LOG), "E42", "A7"), ["lost"])

    def test_call_matches_only_the_measured_field_on_original_attempt(self):
        wrong_attempt = dict(EVENT, attempt_id="A70", ack=True)
        result = receipt({"rows": [wrong_attempt, EVENT]}, CALL)
        self.assertEqual(match(CALL, result, "E42", "A7"), ["lost"])
        self.assertIs(observe(result, "E42", "A7", "ack"), False)
        nested = receipt(dict(EVENT, data={"internal": "audit event"}), CALL)
        self.assertEqual(match(CALL, nested, "E42", "A7"), ["lost"])
        self.assertEqual(match(CALL, result, "E42", ""), [])
        self.assertEqual(match(CALL, result, "E42", "A"), [])
        self.assertEqual(match(CALL, result, "E4", "A7"), [])
        self.assertEqual(match(CALL, receipt(EVENT, CALL, 1), "E42", "A7"), [])
        for changes in (dict(source="other"), dict(arguments={}), dict(tool="other")):
            self.assertEqual(match(dict(CALL, **changes), result, "E42", "A7"), [])

    def test_empty_conflicting_and_echoed_results_are_unknown(self):
        for output in (
            "",
            "op=E42 attempt=A7 ack=false_positive",
            "op=E42 attempt=A7 other_ack=false",
            "op=E42 attempt=A70 ack=false",
            "op=E42\nattempt=A7 ack=false",
            "op=E42 attempt=A7 ack=false ack=true",
            "Запрос: " + LOG,
            LOG + "\nop=E42 attempt=A7 ack=true",
            '{"op":"E42","attempt":"A7","ack":true,"ack":false}',
            {"rows": [EVENT, dict(EVENT, ack=True)]},
            {"rows": [dict(EVENT, ack=None)]},
            {"rows": [dict(EVENT, op="E420")]},
            {"query": EVENT, "rows": []},
            {"errors": ["sql"], "rows": [EVENT]},
            {"result_count": 0, "content": LOG},
            {"attempt_id": "A7", "operation_id": "E42", "rows": [{"ack": False}]},
            {"metadata": EVENT, "data": {"ack": False}},
            {"params": EVENT},
        ):
            with self.subTest(output=output):
                self.assertEqual(match(PROBE, receipt(output), "E42", "A7"), [])
        echo = dict(CALL, arguments={"query": LOG})
        self.assertEqual(match(echo, receipt({"content": LOG}, echo), "E42", "A7"), [])
        echo = dict(CALL, arguments=EVENT)
        self.assertEqual(match(echo, receipt(EVENT, echo), "E42", "A7"), [])


if __name__ == "__main__":
    unittest.main()
