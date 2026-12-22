import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import trial

SHA = "4" * 40
FIXTURE = {
    "normal": {"created": "$normal.created", "processed": "$normal.processed"},
    "boundary": {"created": "$boundary.created", "processed": "$boundary.processed"},
    "active_from": "$normal.start",
}
TEST = {"source": "service", "check": "fixture", "input": FIXTURE}
SOLUTION = {
    "normal": {"created": "10:00", "processed": "10:01", "start": "10:00"},
    "boundary": {"created": "09:59", "processed": "10:01", "start": "10:00"},
    "control": {"a": "applied", "b": "applied", "c": "applied"},
    "predictions": {"a": "applied", "b": "pending", "c": "skipped"},
    "score": 3,
}
OUT = "normal=applied\nboundary=skipped\n"


def receipt(out=OUT, test=TEST, solution=SOLUTION):
    raw = trial.build(test, solution)
    intent = {k: raw[k] for k in ("source", "artifact", "predictions", "hypotheses")}
    intent["action"] = {k: raw[k] for k in ("action", "check", "input")}
    intent["source_version"] = SHA
    return dict(id="E7", version=SHA, intent=intent, out=out, code=0, start=1, end=3.6)


class Trial(unittest.TestCase):
    def test_bind_fixture_and_match_third_prediction(self):
        raw = trial.build(TEST, SOLUTION)
        self.assertEqual(
            raw["input"],
            {
                "normal": {"created": "10:00", "processed": "10:01"},
                "boundary": {"created": "09:59", "processed": "10:01"},
                "active_from": "10:00",
            },
        )
        self.assertNotIn("boundary=skipped", raw["predictions"])
        entry = trial.record(TEST, SOLUTION, receipt(), "test-1")
        self.assertEqual(entry["input"], raw["input"])
        self.assertEqual(entry["supported"], ["c"])
        self.assertEqual(entry["sha"], SHA)
        self.assertEqual(entry["contour"], "test-1")
        self.assertEqual(entry["stdout"], OUT)
        self.assertEqual(entry["events"], [])
        self.assertTrue(trial.quotes(TEST, entry, "boundary=skipped", "normal=applied"))
        self.assertFalse(trial.quotes(TEST, entry, "boundary=skip", "normal=applied"))
        self.assertFalse(trial.quotes(TEST, entry, "boundary=skipped", "applied"))

    def test_template_cannot_choose_code_or_supply_outcomes(self):
        for change in (
            {"argv": ["other"]},
            {"files": {"x": "script"}},
            {"source": None},
            {"check": ""},
            {"revision": "latest"},
            {"control_field": "boundary"},
            {"control_field": []},
            {"input": dict(FIXTURE, expected="skipped")},
            {"input": dict(FIXTURE, boundary=FIXTURE["normal"])},
            {"input": dict(FIXTURE, boundary={"created": "$boundary.created"})},
            {"input": dict(FIXTURE, active_from="$normal.created")},
            {"input": dict(FIXTURE, extra="$normal.unknown")},
            {"input": {k: FIXTURE[k] for k in ("normal", "boundary")}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                trial.build(dict(TEST, **change), SOLUTION)

    def test_explicit_revision_at_catalog_sha_and_historic_checkout(self):
        test = dict(TEST, revision=SHA)
        r = receipt(test=test)
        self.assertEqual(trial.record(test, SOLUTION, r, "qa")["status"], "matched")
        r["intent"]["action"]["revision"] = SHA
        self.assertEqual(trial.record(test, SOLUTION, r, "qa")["status"], "matched")
        test["revision"] = "a" * 40
        self.assertEqual(trial.record(test, SOLUTION, r, "qa")["status"], "inconclusive")

    def test_jsonl_event_order_and_boolean_markers(self):
        test = dict(TEST, control_field="base", result_field="result")
        solution = dict(
            SOLUTION,
            control={"a": "true", "b": "true"},
            predictions={"a": "true", "b": "false"},
            score=1,
        )
        out = '{"event":"enter","result":true}\n{"event":"exit"}\n{"base": true,"result": false}'
        entry = trial.record(test, solution, receipt(out, test, solution), "docker")
        self.assertEqual(entry["events"], [{"event": "enter", "result": True}, {"event": "exit"}])
        self.assertEqual(entry["actual"], "false")
        self.assertEqual(entry["supported"], ["b"])
        self.assertTrue(trial.quotes(test, entry, '"result": false', '"base": true'))
        self.assertFalse(trial.quotes(test, entry, '"result":true', '"base": true'))
        self.assertFalse(trial.quotes(test, entry, "false", '"base": true'))
        entry = trial.record(
            test, solution, receipt('{"base":true,"result":null}', test, solution), "docker"
        )
        self.assertEqual(entry["supported"], [])

    def test_no_partial_echo_or_contradiction(self):
        for out in (
            "boundary=skipped",
            "normal=applied\nboundary=skipped-later",
            "normal=failed\nboundary=skipped",
            OUT + "normal=failed",
            OUT + "boundary=applied",
            OUT + "[вывод усечён]",
            '{"input":{"normal":"applied","boundary":"skipped"}}',
            '{"normal":"applied","boundary":"applied","boundary":"skipped"}',
            '{"normal":"applied","boundary":"skipped"}\n{"normal":"failed"}',
            '{"normal":"applied","boundary":"skipped"}\n{',
        ):
            with self.subTest(out=out):
                entry = trial.record(TEST, SOLUTION, receipt(out), "qa")
                self.assertEqual(entry["status"], "inconclusive")
                self.assertEqual(entry["supported"], [])
                self.assertFalse(trial.quotes(TEST, entry, "boundary=skipped", "normal=applied"))

    def test_unknown_receipt_and_tampering(self):
        different = receipt()
        different["intent"]["action"]["input"]["normal"]["created"] = "08:00"
        posthoc = receipt()
        posthoc["intent"]["artifact"] = "new prediction"
        for r in (
            None,
            {},
            different,
            posthoc,
            dict(receipt(), end=None),
            dict(receipt(), version="0" * 40),
        ):
            self.assertEqual(trial.record(TEST, SOLUTION, r, "qa")["status"], "inconclusive")
        out = '{"events":["started","observed"],"normal":"applied","boundary":"skipped"}'
        entry = trial.record(TEST, SOLUTION, dict(receipt(out), code=124, error="timeout"), "qa")
        self.assertEqual(entry["status"], "error")
        self.assertEqual(entry["error"], "timeout")
        self.assertEqual(entry["events"], ["started", "observed"])
        self.assertEqual(entry["supported"], [])
