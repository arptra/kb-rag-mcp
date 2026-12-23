"""Ranking and coverage checks on synthetic tickets. No model or incident verdict involved."""

import itertools
import json
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import contrasts, diagnosis, itinerary

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "diagnosis-cases.json"


def event(ref, attempt, **fields):
    return {"ref": ref, "operation": "P1", "attempt": attempt, "source": "audit", **fields}


def rank(ticket, events, **question):
    dossier = diagnosis.diagnose(dict(quote=ticket, **question), events)
    return {item["id"]: item for item in dossier["candidates"]}


class Examples(unittest.TestCase):
    def test_paired_ticket_only_vs_scoped_records(self):
        # Both invocations receive the exact same complaint; neither receives
        # any gold labels or the "deprioritized" assertion from the example.
        examples = json.loads(EXAMPLES.read_text(encoding="utf-8"))
        before, after = set(), set()
        for index, item in enumerate(examples, 1):
            with self.subTest(case=index):
                scoped = [
                    dict(
                        {itinerary.field(k): v for k, v in row.items()},
                        source="fixture",
                        ref=f"E{i}",
                    )
                    for i, row in enumerate(item.get("events", []))
                ]
                stripped = rank(item["ticket"], [])
                enriched = rank(item["ticket"], scoped)
                expected = set(item.get("expected", []))
                for ranked, matched in ((stripped, before), (enriched, after)):
                    if expected and expected <= set(list(ranked)[:5]):
                        matched.add(index)
                    self.assertFalse(set(item.get("exclude", [])) & ranked.keys())
                self.assertTrue(expected <= enriched.keys())
                for key in item.get("deprioritized", []):
                    self.assertGreater(enriched[key]["cost"], stripped[key]["cost"])
                    self.assertGreater(list(enriched).index(key), list(stripped).index(key))
                    self.assertTrue(enriched[key]["counter_refs"])
                if not scoped:
                    self.assertEqual(stripped, enriched)
        # Regression cases with extra signals: repeated event, missing ACK,
        # and a comparison across the activation-time boundary.
        self.assertEqual(after - before, {1, 3, 4})
        self.assertEqual(before - after, set())
        self.assertEqual((len(before), len(after)), (8, 11))

    def test_same_ticket_new_evidence_changes_the_first_check(self):
        ticket = "Клиент видит двойное списание в приложении"
        repeated = [event("E1", 0, postingid="P-1"), event("E2", 1, postingid="P-1")]
        split = [
            event("E1", 0, eventid="EV", postingid="P-1", idempotencykey="K1"),
            event("E2", 1, eventid="EV", postingid="P-2", idempotencykey="K2"),
        ]
        one, two = rank(ticket, repeated), rank(ticket, split)
        self.assertEqual(next(iter(one)), "projection")
        self.assertEqual(set(list(two)[:2]), {"redelivery", "dedup_key"})
        self.assertEqual(two["projection"]["counter_signal"], "postings")
        self.assertEqual(two["projection"]["counter_refs"], ["E1", "E2"])
        self.assertFalse(two["posting_retry"]["refs"])
        combined = diagnosis.diagnose(dict(quote="Списали дважды"), split)
        self.assertEqual(
            set(combined["explanations"]["sets"][0]["causes"]), {"dedup_key", "redelivery"}
        )
        self.assertEqual(combined, diagnosis.diagnose(dict(quote="Списали дважды"), split[::-1]))

    def test_repeated_postings_alone_do_not_imply_a_lost_ack(self):
        ticket = "Списание прошло дважды"
        events = [event("E1", "A", postingid="X"), event("E2", "B", postingid="Y")]
        start = rank(ticket, events)["posting_retry"]
        failure = rank(ticket, [dict(events[0], ack=False), events[1]])["posting_retry"]
        success = rank(ticket, [dict(r, ack=True) for r in events])["posting_retry"]
        self.assertLess(failure["cost"], start["cost"])
        self.assertGreater(success["cost"], start["cost"])
        self.assertEqual(failure["refs"], ["E1"])
        self.assertEqual(success["counter_signal"], "acknowledged")
        self.assertNotIn("acknowledged", diagnosis.detect([dict(events[0], ack=True), events[1]]))

    def test_nested_expressions_collect_all_inputs_only_once(self):
        condition = {
            "op": "and",
            "args": [
                "$enabled",
                {
                    "op": "or",
                    "args": [
                        {"op": "gt", "args": ["$amount", "$limit"]},
                        {"op": "not", "args": [{"op": "le", "args": ["$amount", 0]}]},
                    ],
                },
            ],
        }
        guard = dict(
            id="G-1",
            expression="if (...)",
            path="Gate.java",
            line=4,
            when=condition,
            evidence="E12",
        )
        dossier = diagnosis.diagnose(dict(quote="Лимит"), [], [guard])
        candidate = next(c for c in dossier["candidates"] if c["id"] == "G-1")
        self.assertEqual(candidate["fields"], ["amount", "enabled", "limit"])


class Signals(unittest.TestCase):
    def test_numeric_zero_is_a_valid_id_and_text_and_integer_ids_match(self):
        a = event("a", 0, operation=0, eventid=0, postingid=0, idempotencykey=0)
        b = event("b", "0", operation="0", eventid="0", postingid="0", idempotencykey="0")
        self.assertFalse(diagnosis.detect([a, b]))
        changed = dict(b, attempt=1)
        self.assertEqual(
            set(diagnosis.detect([a, changed])),
            {"attempts", "redelivery", "samekey", "single_post"},
        )
        self.assertFalse(diagnosis.detect([a, dict(b, attempt=False)]))
        self.assertFalse(diagnosis.detect([a, dict(b, attempt="unknown")]))
        # String identifiers with significant leading zeroes stay distinct.
        self.assertIn("attempts", diagnosis.detect([a, dict(b, attempt="00")]))

    def test_no_join_across_unrelated_operations_services_or_sources(self):
        a = event("a", "A", eventid="M", postingid="X")
        b = event("b", "B", eventid="M", postingid="Y")
        for other in (
            dict(b, operation="P2"),
            dict(b, source="consumer"),
            dict(b, service="postings"),
        ):
            self.assertFalse(diagnosis.detect([a, other]))
        deposits = [dict(a, service="payments"), dict(b, source="logs", service="payments")]
        self.assertIn("redelivery", diagnosis.detect(deposits))
        unrelated = [dict(b, operation="P2", status="rolled_back")]
        self.assertNotIn("rollback", rank("Дважды", unrelated, operation="P1"))

    def test_ambiguous_values_inside_one_attempt_do_not_select_a_key(self):
        rows = [
            event("A", "X", eventid="EV", idempotencykey="one"),
            event("B", "X", eventid="NEXT", idempotencykey="two"),
            event("C", "Y", eventid="EV", idempotencykey="one"),
        ]
        signs = diagnosis.detect(rows)
        self.assertEqual(set(signs), {"attempts"})

    def test_explicit_transition_only_with_contiguous_order_in_one_attempt(self):
        a = event("a", 0, state="POSTED", service="core", sequence=1)
        b = event("b", "0", state="pending", service="core", sequence=2)
        self.assertEqual(diagnosis.detect([b, a])["order"], ["a", "b"])
        for changed in (
            dict(b, sequence=4),
            dict(b, sequence="2"),
            dict(b, attempt="A2"),
            dict(b, operation="P2"),
            dict(b, service="mobile"),
            dict(b, state="reversed"),
            dict(b, state="unknown"),
            dict(b, status="failed"),
        ):
            self.assertNotIn("order", diagnosis.detect([a, changed]))
        self.assertNotIn("order", diagnosis.detect([a, b, dict(b, state="compensated")]))

    def test_status_variants_and_missing_values(self):
        for status, clue in (
            ("DLQ", "failed"),
            (" timed_out ", "timeout"),
            ("rollback", "rolledback"),
            ("sent", "published"),
            ("compensated", "reversed"),
            ("declined", "rejected"),
        ):
            self.assertEqual(diagnosis.detect([event("R", 0, status=status)]), {clue: ["R"]})
        self.assertFalse(
            diagnosis.detect([event("R", 0, status="rejected", state="posted", ack=0)])
        )
        self.assertEqual(
            diagnosis.detect([event("R", 0, status="ok", state="rolled_back")]),
            {"rolledback": ["R"]},
        )


class Contrasts(unittest.TestCase):
    def test_minimal_joint_difference_uses_all_pairs(self):
        # XOR: neither alone separates all pairs. IDs and private fields cannot serve as predictors.
        rows = [
            event(
                f"E{i}",
                i,
                status="yes" if a != b else "no",
                amount=a,
                enabled=b,
                traceid=f"T{i}",
                email=f"x{i}",
                message=f"msg{i}",
            )
            for i, (a, b) in enumerate(itertools.product([0, 1], repeat=2))
        ]
        (result,) = contrasts.candidates(rows, diagnosis.covers)
        self.assertEqual(result["fields"], ["amount", "enabled"])
        self.assertEqual(result["different_pairs"], 4)
        self.assertEqual(result["kind"], "association")
        self.assertEqual(result["covers"], [])
        self.assertEqual(result["refs"], ["E0", "E1", "E2", "E3"])

    def test_no_contrast_for_ambiguous_attempt_or_different_scope(self):
        a = event("a", 0, amount=10, state="posted")
        b = event("b", 1, amount=20, state="failed")
        for changed in (
            dict(b, attempt="0"),
            dict(b, source="logs"),
            dict(b, service="other"),
            dict(b, operation="P2"),
            dict(b, amount=10),
            dict(b, amount="20"),
            dict(b, state="POSTED"),
        ):
            self.assertFalse(list(contrasts.candidates([a, changed], diagnosis.covers)), changed)
        self.assertFalse(
            list(contrasts.candidates([a, b, dict(b, state="rejected")], diagnosis.covers))
        )

    def test_contrasts_with_the_same_variable_are_scoped_independently(self):
        rows = [
            event("a", 0, amount=10, state="posted"),
            event("b", 1, amount=20, state="rejected"),
        ]
        other = [dict(row, service="debit", ref="D" + row["ref"]) for row in rows]
        result = diagnosis.diagnose(dict(quote="Статус"), rows + other)
        found = [i for i in result["candidates"] if i.get("kind") == "association"]
        self.assertEqual(len(found), 2)
        self.assertNotEqual(found[0]["id"], found[1]["id"])


class MinimalExplanations(unittest.TestCase):
    def test_unreachable_goals_and_search_budget(self):
        self.assertEqual(
            diagnosis.covers({"no_data"}, []),
            {"sets": [], "explored": 0, "complete": True, "uncovered": ["no_data"]},
        )
        options = [("a", {"A"}, 3), ("b", {"B"}, 1), ("ab", {"A", "B"}, 5)]
        result = diagnosis.covers({"A", "B", "C"}, options)
        self.assertEqual(
            result["sets"], [{"causes": ["a", "b"], "cost": 4}, {"causes": ["ab"], "cost": 5}]
        )
        self.assertEqual(result["uncovered"], ["C"])
        cut = diagnosis.covers({"A", "B"}, options, budget=1)
        self.assertFalse(cut["complete"])
        self.assertEqual(cut["sets"], [])

    def test_weighted_search_matches_exhaustive_irredundant_sets(self):
        rng = random.Random(147)
        goals = set(range(4))
        for _ in range(60):
            options = [
                (i, {g for g in goals if rng.choice((True, False))}, rng.randint(1, 8))
                for i in range(7)
            ]
            wanted = set.union(*(x[1] for x in options))
            expected = []
            for n in range(1, len(options) + 1):
                for selected in itertools.combinations(options, n):

                    def covered(subset):
                        return set().union(*(row[1] for row in subset))

                    if covered(selected) != wanted:
                        continue
                    if any(covered(selected[:i] + selected[i + 1 :]) == wanted for i in range(n)):
                        continue
                    expected.append(
                        (sum(row[2] for row in selected), tuple(row[0] for row in selected))
                    )
            result = diagnosis.covers(goals, options, limit=128)
            self.assertTrue(result["complete"])
            self.assertEqual(
                [(r["cost"], tuple(r["causes"])) for r in result["sets"]], sorted(expected)
            )
            self.assertEqual(set(result["uncovered"]), goals - wanted)


class StructuredEvents(unittest.TestCase):
    def test_processed_order_is_not_arrival_order(self):
        older = event("a", 1, sequence=8, processedat="2026-07-14T08:03:00Z", partition=1)
        newer = event("b", 1, sequence=9, processedat="2026-07-14T13:02:00+05:00", partition=1)
        self.assertEqual(diagnosis.detect([older, newer])["order"], ["a", "b"])
        self.assertEqual(diagnosis.detect([newer, older])["order"], ["a", "b"])
        for change in (
            {"partition": 2},
            {"attempt": 2},
            {"operation": "X"},
            {"processedat": "08:02"},
            {"processedat": "2026-07-14T08:03:00Z"},
            {"processedat": "2026-07-14T08:04:00Z"},
        ):
            self.assertNotIn("order", diagnosis.detect([older, dict(newer, **change)]))

    def test_configuration_scope(self):
        a = event("a", 1, environment="office", inputid="APP1", configversion="v1")
        b = event("b", 2, environment="test", inputid="APP1", configversion="v2")
        self.assertEqual(diagnosis.detect([a, b])["drift"], ["a", "b"])
        for change in (
            {"environment": "office"},
            {"inputid": "APP2"},
            {"configversion": "v1"},
            {"service": "new"},
        ):
            self.assertNotIn("drift", diagnosis.detect([a, dict(b, **change)]))

    def test_statuses_and_versions_are_stage_specific(self):
        self.assertNotIn("boundary", diagnosis.symptoms("Сначала попробовали отменить"))
        self.assertIn(
            "rolledback",
            diagnosis.detect([event("a", 1, transactionstatus="ROLLED_BACK", status="OK")]),
        )
        self.assertNotIn(
            "rolledback", diagnosis.detect([event("a", 1, rollback="true", commit=False)])
        )
        self.assertNotIn(
            "failed", diagnosis.detect([event("a", 1, consumerstatus="OK", outboxstatus="FAILED")])
        )
        self.assertIn("failed", diagnosis.detect([event("a", 1, consumerstatus="DEAD_LETTER")]))
        self.assertIn(
            "stale", diagnosis.detect([event("a", 1, sourceversion=2, projectionversion=1)])
        )
        self.assertNotIn(
            "stale", diagnosis.detect([event("a", 1, sourceversion=1, projectionversion=2)])
        )
        self.assertIn(
            "misrouted",
            diagnosis.detect([event("a", 1, expectedhandler="Manual", actualhandler="Automatic")]),
        )
        self.assertIn(
            "crossing",
            diagnosis.detect(
                [event("a", 1, createdat="23:10:00", processedat="23:11:01", activefrom="23:11:00")]
            ),
        )

    def test_cross_service_observations_require_identity_and_time(self):
        write = event("w", 1, service="core", loanid="L-01", revision=2, recordedat="09:12:00")
        read = event("r", 1, service="cache", loanid="L-01", revision=1, servedat="09:13:00")
        self.assertIn("stale", diagnosis.detect([write, read]))
        for changes in (
            {"loanid": "L-02"},
            {"attempt": 2},
            {"operation": "P2"},
            {"servedat": "09:10:00"},
            {"revision": 2},
        ):
            self.assertNotIn("stale", diagnosis.detect([write, dict(read, **changes)]))

    def test_multiple_screen_rows_are_not_multiple_postings(self):
        a = event("a", 1, itemid="A", postingid="P-1")
        b = event("b", 1, itemid="B", postingid="P-1")
        self.assertIn("single_post", diagnosis.detect([a, b]))
        self.assertNotIn("single_post", diagnosis.detect([a, a]))
        self.assertNotIn("single_post", diagnosis.detect([a, dict(b, postingid="P-2")]))

    def test_delivery_is_reopened_after_publication(self):
        first = event("a", 1, messageid="M", tries=0, status="unsent")
        second = event("b", 1, messageid="M", tries=1, status="published")
        self.assertNotIn("consumer", rank("Деньги не дошли", [first]))
        self.assertIn("consumer", rank("Деньги не дошли", [first, second]))

    def test_duration_and_fractional_amounts_are_not_lexical(self):
        self.assertIn("timeout", diagnosis.detect([event("a", 1, durationms=3001, timeoutms=3000)]))
        self.assertNotIn(
            "timeout", diagnosis.detect([event("a", 1, durationms=90, timeoutms=3000)])
        )
        self.assertIn(
            "roundingdiff", diagnosis.detect([event("a", 1, calculated="0.49975", charged="0.49")])
        )
        self.assertNotIn(
            "roundingdiff", diagnosis.detect([event("a", 1, calculated="0.49", charged="0.480")])
        )

    def test_rounding_witness_requires_matching_totals_and_an_explicit_policy(self):
        row = event(
            "Q",
            1,
            rawdaily="14.126",
            daycount=3,
            scale=2,
            roundingmode="HALF_UP",
            aggregatebeforeround="42.378",
            bookedamount="42.38",
        )
        witness = rank("Разница в одну копейку", [row])["rounding"]["arithmetic"]
        self.assertEqual(
            (witness["per_unit"], witness["at_end"], witness["difference"]),
            ("42.39", "42.38", "0.01"),
        )
        for changes in (
            {"daycount": True},
            {"aggregatebeforeround": "42.372"},
            {"roundingmode": None},
            {"bookedamount": "42.35"},
            {"scale": -2},
            {"rawdaily": "nan"},
        ):
            self.assertNotIn("roundingdiff", diagnosis.detect([dict(row, **changes)]))

    def test_handler_selection_requires_consistent_actual_target(self):
        row = event("Q", 1, expectedhandler="Savings", handler="Credit")
        self.assertIn("routing", rank("Проверить переход", [row]))
        for changes in (
            {"handler": "Savings"},
            {"actualhandler": "Debit"},
            {"expectedhandler": ""},
        ):
            self.assertNotIn("misrouted", diagnosis.detect([dict(row, **changes)]))
