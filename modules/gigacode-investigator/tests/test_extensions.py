"""Late hypotheses must be checked against new evidence, not scored retroactively."""

import json
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import active

SHA = "a" * 40


def hypothesis(name, threshold):
    return {
        "id": name,
        "description": f"Блокировка при возрасте записи от {threshold} дней",
        "when": {"op": "ge", "args": ["$age", threshold]},
        "then": "blocked",
        "else": "ok",
    }


def trial():
    return dict(
        id="T1",
        source="service",
        sha=SHA,
        status="matched",
        code=0,
        normal={"age": 0},
        boundary={"age": 1},
        control={"one": "ok", "two": "ok"},
        predictions={"one": "blocked", "two": "ok"},
        actual_control="ok",
        actual="blocked",
        supported=["one"],
        score=1,
    )


def proof(field):
    return dict(
        id="P1",
        key="k1",
        source="peer",
        channel="consumer",
        fact="Статус записи у потребителя",
        field=field,
        expected={"one": field + "=blocked", "two": field + "=ok"},
        value="blocked",
        supported=["one"],
        unknown=[],
        conflict=False,
        score=1,
    )


class Extensions(unittest.TestCase):
    def setUp(self):
        co = self.co = Mock()
        action = dict(action="lookup", query="E42 A7")
        intent = dict(source="ledger", action=action)
        co.c.rows.return_value = [
            dict(id="R1", q="Q1", kind="lookup", result=True, intent=json.dumps(intent))
        ]
        co.c.receipt.return_value = dict(
            id="R1", code=0, out="op=E42 attempt=A7 age=1", intent=intent
        )
        co.history.return_value = True
        model = dict(
            domains={"age": [0, 1, 2, 3, 4]},
            normal={"age": 0},
            hypotheses=[hypothesis("one", 1), hypothesis("two", 2)],
            outcome_field="state",
            probes=[],
        )
        active._validate(model)
        state = dict(
            model=model, design="D1", trials=[trial()], probes=[proof("state")], skipped=[]
        )
        self.q = dict(id="Q1", operation="E42", attempt="A7", active=state, notes=[])
        active._observe(co, self.q, state)
        active._resolve(state)
        self.assertEqual(state["alive"], ["one"])
        self.assertEqual(state["mechanisms"], ["one"])

    def test_extension_records_new_predictions_without_rewriting_past_runs(self):
        probe = dict(
            action="lookup",
            query="E42 A7",
            source="outbox",
            channel="outbox",
            fact="Статус отправки события",
            expected={"one": "sent=false", "three": "sent=true"},
        )
        extra = dict(hypotheses=[hypothesis("three", 3)], probes=[probe])
        self.assertTrue(active.extend(self.co, self.q, "D2", extra))
        state = self.q["active"]
        self.assertTrue(state["extensions"])
        self.assertEqual(state["observed"]["age"]["value"], 1)
        self.assertEqual(state["predictions"]["three"], "ok")
        self.assertEqual(state["model"]["probes"][0]["expected"], probe["expected"])
        self.assertEqual(state["alive"], ["one", "three"])
        self.assertEqual(state["mechanisms"], ["one", "three"])
        self.assertFalse(state["conflict"])
        self.assertNotIn("three", state["trials"][0]["predictions"])
        self.assertNotIn("three", state["probes"][0]["expected"])
        self.assertIn("three", state["probes"][0]["unknown"])
        self.co.c.save.assert_called_with(self.q)
        self.co.c.event.assert_called()
        # Replaying the same receipt cannot introduce another version, even with changed input.
        before = deepcopy(state)
        replay = dict(hypotheses=[hypothesis("four", 4)], probes=[])
        self.assertFalse(active.extend(self.co, self.q, "D2", replay))
        self.assertEqual(self.q["active"], before)

    def test_reject_domain_changes_duplicate_ids_and_relabelled_conditions(self):
        invalid = (
            dict(domains={"age": [0, 1, 2, 3]}, hypotheses=[hypothesis("three", 3)], probes=[]),
            dict(hypotheses=[hypothesis("one", 3)], probes=[]),
            dict(hypotheses=[hypothesis("three", 1)], probes=[]),
        )
        for index, extra in enumerate(invalid):
            with self.subTest(extra=extra):
                before = deepcopy(self.q["active"]["model"])
                try:
                    accepted = active.extend(self.co, self.q, f"F{index}", extra)
                except ValueError:
                    accepted = False
                self.assertFalse(accepted)
                self.assertEqual(self.q["active"]["model"], before)

    def test_late_attachment_requires_approved_check_and_matching_read(self):
        state = self.q["active"]
        state["trials"] = []
        state["deployed"] = SHA
        self.co.catalog = {"service": dict(version=SHA, checks=["fixture"])}
        read = dict(
            owner="Q1",
            git=True,
            code=0,
            source="service",
            version=SHA,
            action=dict(action="read", path="Gate.java", line=3),
            out="Gate.java:5: if (age >= 1) {",
        )
        self.co.evidence.return_value = [read]
        test = dict(source="service", revision=SHA, check="fixture")
        for invalid in [
            dict(test, source="another"),
            dict(test, revision="b" * 40),
            dict(test, check="other"),
        ]:
            self.assertFalse(active.extend(self.co, self.q, "bad", {"test": invalid}))
        self.assertNotIn("test", state["model"])
        old = dict(read, version="b" * 40)
        self.co.evidence.return_value = [old]
        self.assertFalse(active.extend(self.co, self.q, "stale", {"test": test}))
        self.assertEqual(active.revision_read(self.q, [old])["revision"], SHA)
        self.assertIsNone(active.revision_read(self.q, [old, read]))
        state["disputed_fields"] = ["sha"]
        self.assertIsNone(active.revision_read(self.q, [old]))

    def test_uncovered_hypothesis_needs_a_new_independent_prediction(self):
        state = self.q["active"]
        state["probes"] = [proof("consumer_state")]
        state["model"]["hypotheses"].append(hypothesis("three", 3))
        active._observe(self.co, self.q, state)
        active._resolve(state)
        self.assertEqual(state["alive"], ["one", "three"])
        self.assertEqual(state["mechanisms"], ["one", "three"])
        with self.assertRaises(ValueError):
            active.check_conclusion(self.q, dict(kind="incident", hypothesis_id="one"))
        state["probes"].append(
            dict(
                proof("delivery"),
                id="P2",
                key="k2",
                source="outbox",
                channel="outbox",
                expected={"one": "delivery=blocked", "three": "delivery=ok"},
            )
        )
        active._resolve(state)
        self.assertEqual(state["alive"], ["one"])
        self.assertFalse(state["conflict"])


class CoverageReads(unittest.TestCase):
    def setUp(self):
        self.hit = dict(source="service", sha=SHA, path="pkg/handler.py", line=18, score=0.7)
        self.q = dict(id="Q1", active=dict(trials=[trial()], coverage=[self.hit]))

    def test_read_is_pinned_to_a_matching_successful_trial(self):
        for changes in (
            dict(path="../config.py"),
            dict(sha="b" * 40),
            dict(source="another"),
        ):
            with self.subTest(changes=changes):
                invalid = dict(self.hit, **changes, score=1.0)
                self.q["active"]["coverage"] = [invalid]
                self.assertIsNone(active.coverage_read(self.q, []))
                self.q["active"]["coverage"].append(self.hit)
                read = active.coverage_read(self.q, [])
                self.assertEqual(read["source"], "service")
                self.assertEqual(read["revision"], SHA)
                self.assertEqual(read["path"], "pkg/handler.py")
                self.assertEqual(read["action"], "read")
                self.assertEqual(read["line"], 14)
                self.assertTrue(read["artifact"])
        self.q["active"]["trials"] = [dict(trial(), code=1, status="error", supported=[])]
        self.assertIsNone(active.coverage_read(self.q, []))

    def test_first_line_and_duplicate_read(self):
        self.hit["line"] = 1
        read = active.coverage_read(self.q, [])
        self.assertEqual(read["line"], 1)
        owned = dict(
            id="R2",
            owner="Q1",
            source=read["source"],
            action=dict(action="read", revision=SHA, path=read["path"], line=1),
            version=SHA,
            source_version=SHA,
            git=True,
            code=0,
            out="1: def handle():",
        )
        self.assertIsNone(active.coverage_read(self.q, [owned]))


if __name__ == "__main__":
    unittest.main()
