"""Offline evaluation using isolated SQLite journals and deterministic candidate inputs."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import diagnosis, evaluation
from investigator.store import Case

ROOT = Path(__file__).resolve().parents[1]
SHA = "e" * 40


def label(case):
    return dict(
        case=case,
        operation="OP-101",
        attempts=["A1"],
        service="payments",
        confirmed_ids=["gold_id"],
        accepted_summaries=["Повтор исполнил платёж"],
    )


class Evaluation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "private cases"
        self.path = self.root / "independent.json"

    def run_eval(self, *items):
        self.path.write_text(json.dumps(items))
        return evaluation.evaluate(self.home, self.path)

    def cli(self, strict=True):
        return subprocess.run(
            [
                sys.executable,
                "-B",
                str(ROOT / "app"),
                "--home",
                str(self.home),
                "evaluate",
                str(self.path),
                *(["--strict"] if strict else []),
            ],
            text=True,
            capture_output=True,
            timeout=15,
        )

    def journal(
        self,
        name,
        *,
        partial=False,
        cause="generated",
        summary="Повтор исполнил платёж",
        attempts=("A1",),
        wrong_record=False,
        closed=True,
        timed=True,
    ):
        case = Case(self.home / name, create=True)
        try:
            case.put("epoch", 2)
            case.put("status", "готово" if closed else "работает")
            case.put(
                "config",
                {
                    "sources": {
                        "checkout": {"kind": "git", "service": "payments"},
                        "audit": {"kind": "history_files"},
                        "docs": {"kind": "files"},
                    }
                },
            )
            (case.path / "evidence").mkdir()

            def add(rid, kind, source, start, out="", scope="Q1", epoch=2):
                job = {"action": kind}
                intent = dict(source=source, action=job)
                r = dict(id=rid, code=0, out=out, start=start, version=SHA, intent=intent)
                if timed:
                    r["end"] = start + 1
                path = "evidence/" + rid + ".json"
                (case.path / path).write_text(json.dumps(r))
                case.db.execute(
                    "INSERT INTO attempts VALUES (?,?,?,?,?,?,?,?,?)",
                    (rid, rid, epoch, scope, kind, json.dumps(intent), start, start + 10, path),
                )

            add("before", "plan", "", 0, epoch=1)
            add("other", "read", "checkout", 900, scope="Q2")
            add("split", "split", "", 10, scope="*")
            add("docs", "read", "docs", 11)
            add("src", "read", "checkout", 12, "handle()")
            parts = []
            for index, attempt in enumerate(attempts):
                rid = "history" + str(index)
                line = f"op=OP-101 attempt={attempt} service=payments sha={SHA}"
                if wrong_record:
                    line = line.replace("OP-101", "OP-1011")
                add(rid, "lookup", "audit", 14 + index, line)
                parts.append(
                    dict(
                        kind="trace",
                        summary=summary,
                        operation="OP-101",
                        attempt=attempt,
                        evidence=rid,
                        quote=line,
                        hypothesis_id=cause,
                        code=dict(id="src", quote="handle()"),
                        history=dict(id=rid, quote=line),
                    )
                )
            add("plan", "plan", "", 19)
            decision = (
                parts[0]
                if len(parts) == 1
                else dict(kind="attempts", attempts=parts, summary=summary, operation="OP-101")
            )
            case.save(
                dict(
                    id="Q1",
                    goal="incident",
                    status="частичный" if partial else "установлен",
                    operation="OP-101",
                    attempt=attempts[0] if len(attempts) == 1 else "",
                    quote="Чужие данные, которые нельзя выводить",
                    decision=None if partial else decision,
                    missing="Проводка" if partial else "",
                    repeats=1,
                    active={"model": {"hypotheses": [{"id": cause}]}},
                    diagnosis={"candidates": [{"id": "retry"}]},
                )
            )
        finally:
            case.db.close()

    def test_correctness_is_independent_of_id_and_counts_only_scored_decisions(self):
        self.journal("good")
        self.journal("bad", cause="gold_id", summary="Неверная причина")
        self.journal("partial", partial=True)
        self.journal("ungraded", timed=False)
        files = set(self.home.rglob("*"))
        result = self.run_eval(
            label("good"),
            label("bad"),
            label("partial"),
            {"case": "ungraded", "confirmed_ids": ["generated"]},
        )
        good, bad, partial, missing = result["results"]
        self.assertTrue(good["correct"])
        self.assertFalse(good["id_match"])
        self.assertTrue(good["service_top5"])
        self.assertEqual((good["model_calls"], good["tools"], good["elapsed_seconds"]), (2, 3, 10))
        self.assertTrue(bad["id_match"])
        self.assertFalse(bad["correct"])
        self.assertFalse(partial["accepted"])
        self.assertIsNone(missing["correct"])
        self.assertIsNone(missing["elapsed_seconds"])
        stats = result["summary"]
        self.assertEqual((stats["accepted"], stats["scored"], stats["scored_accepted"]), (3, 3, 2))
        self.assertEqual(stats["false_confirmation"], 0.5)
        self.assertEqual(stats["correct"], 0.3333)
        self.assertEqual(stats["partial_with_missing"], 1)
        self.assertEqual(stats["elapsed_seconds"], {"median": 10, "p95": 10})
        self.assertEqual(set(self.home.rglob("*")), files)
        text = json.dumps(result, ensure_ascii=False)
        for token in ("OP-101", "Повтор исполнил платёж", "gold_id", "Чужие данные", SHA):
            self.assertNotIn(token, text)

    def test_scope_and_cited_history_must_agree(self):
        self.journal("multi", attempts=("A1", "A2"))
        self.journal("foreign", wrong_record=True)
        gold = dict(label("multi"), attempts=["A1", "A2"])
        self.assertTrue(self.run_eval(gold)["results"][0]["correct"])
        for change in (dict(attempts=["A1"]), dict(service="docs"), dict(operation="OP-1011")):
            with self.subTest(change=change):
                self.assertFalse(self.run_eval(dict(gold, **change))["results"][0]["correct"])
        self.assertFalse(self.run_eval(label("foreign"))["results"][0]["correct"])

    def test_candidate_inputs_do_not_receive_gold(self):
        sample = dict(
            ticket="Платёж прошёл дважды",
            events=[
                {"operationId": "P1", "attemptId": "A", "eventId": "EV", "postingId": "X"},
                {"operationId": "P1", "attemptId": "B", "eventId": "EV", "postingId": "Y"},
            ],
        )
        with patch.object(diagnosis, "diagnose", wraps=diagnosis.diagnose) as spy:
            a, b = self.run_eval(
                dict(sample, expected=["redelivery"]),
                dict(sample, expected=["redelivery", "absent"], exclude=["retry"]),
            )["results"]
            self.assertEqual(spy.call_args_list[0], spy.call_args_list[1])
            self.assertEqual(spy.call_args_list[0].args[0], {"quote": sample["ticket"]})
        self.assertEqual((a["predicted"], a["sets"]), (b["predicted"], b["sets"]))
        self.assertTrue(a["top5"])
        self.assertFalse(b["top5"])
        self.assertEqual(b["recall"], 0.5)
        self.assertFalse(self.home.exists())

    def test_cli_and_invalid_inputs(self):
        self.journal("case")
        self.run_eval(label("case"))
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["summary"]["correct"], 1)
        self.run_eval(dict(label("case"), service="wrong"))
        self.assertEqual(self.cli().returncode, 1)
        self.assertEqual(self.cli(False).returncode, 0)
        self.path.write_text("[]")
        self.assertEqual(self.cli().returncode, 2)

    def test_reject_unfinished_mixed_and_duplicate_samples(self):
        self.journal("done")
        self.journal("running", closed=False)
        example = {"ticket": "Пропущен платёж", "expected": ["outbox"]}
        for items in (
            [label("running")],
            [label("../done")],
            [label("done"), label("done")],
            [example, label("done")],
            [dict(example, exclude=["outbox"])],
            [dict(example, events=[{"op": "X", "operationId": "Y"}])],
        ):
            with self.subTest(items=items), self.assertRaises(ValueError):
                self.run_eval(*items)
