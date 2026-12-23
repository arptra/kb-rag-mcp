"""Exercise an installed Investigator against real Git checkouts and primary records."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scenario_cli import INCIDENT_Q
from test_acceptance import Harness, call, git


class ActiveCases(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.h = h = Harness(self.base)
        h.ticket.write_text(INCIDENT_Q)
        self.audit = self.base / "history/trace.log"
        self.original = self.audit.read_text()
        self.audit.write_text(self.original.replace(" sha=", " active_from=10:00 sha="))
        cfg = json.loads(h.cfg.read_text())
        cfg["sources"]["service"]["contour"] = "local-regression"
        cfg["sources"]["alias"] = cfg["sources"]["audit"]
        peer = self.base / "peer"
        peer.mkdir()
        self.peer = peer / "result.log"
        cfg["sources"]["peer"] = {"kind": "history_files", "path": str(peer), "role": "history"}
        h.cfg.write_text(json.dumps(cfg))
        self.cfg = cfg
        env = patch.dict(os.environ, SOLVE_SCENARIO="true")
        env.start()
        self.addCleanup(env.stop)

    def test_early_experiment_bound_to_attempt(self):
        h = self.h
        self.peer.write_text("op=E42 attempt=A7 state=skipped\n")
        output = h.run()
        q = h.status()["questions"][0]
        self.assertEqual(q["status"], "установлен", output)
        self.assertEqual(q["decision"]["hypothesis_id"], "creation")
        s = q["active"]
        self.assertEqual(s["observed"]["created"]["value"], "09:59")
        self.assertEqual(s["unknown"], [])
        self.assertEqual(s["predictions"], {"creation": "skipped", "processing": "applied"})
        self.assertEqual(s["alive"], ["creation"])
        self.assertEqual([v["source"] for v in s["probes"]], ["peer"])
        self.assertEqual(len(s["trials"]), 1)
        trial = s["trials"][0]
        self.assertEqual(trial["sha"], h.sha)
        self.assertEqual(trial["contour"], "local-regression")
        self.assertEqual(trial["actual_control"], "applied")
        self.assertEqual(trial["actual"], "skipped")
        self.assertEqual(trial["input"]["boundary"]["created"], "09:59")
        phases = [r["kind"] for r, _ in h.journal()]
        self.assertLess(phases.index("experiment"), phases.index("test"))
        self.assertLess(phases.index("test"), phases.index("plan"))
        self.assertEqual(phases.count("test"), 1)
        journal = json.loads((h.case / "experiments-v1.json").read_text())["Q1"]
        self.assertEqual(journal["trials"], s["trials"])
        report = (h.case / "report.md").read_text()
        self.assertIn("Проверенная версия (creation)", report)
        self.assertIn("экспериментов](experiments-v1.json)", report)
        self.assertIn(
            "Автоматические эксперименты",
            call([*h.base_cmd, "slash", "investigate-status", "--", "metrics"]).stdout,
        )
        self.assertFalse(any(h.case.rglob("isolated-diagnostic.txt")))
        self.assertEqual(call([*h.base_cmd, "resume", h.case.name]).returncode, 0)
        self.assertEqual(len(phases), len(h.journal()))

    def test_test_contract_is_added_after_a_history_only_model(self):
        self.peer.write_text("op=E42 attempt=A7 state=skipped\n")
        with patch.dict(os.environ, LATE_TEST_SCENARIO="true"):
            output = self.h.run()
        q = self.h.status()["questions"][0]
        self.assertEqual(q["status"], "установлен", output)
        ledger = q["active"]
        phases = [row["kind"] for row, _ in self.h.journal()]
        self.assertLess(phases.index("experiment"), phases.index("read"))
        self.assertLess(phases.index("read"), phases.index("test"))
        self.assertEqual(phases.count("test"), 1)
        self.assertEqual(len(ledger["probes"]), 1)
        self.assertEqual(ledger["extensions"][0]["test"]["revision"], self.h.sha)
        self.assertEqual(ledger["trials"][0]["supported"], ["creation"])
        self.assertEqual(ledger["alive"], ["creation"])

    def test_condition_from_checkout_generates_equality_case(self):
        repo = self.base / "original"
        code = repo / "subscription.py"
        code.write_text(code.read_text().replace(">=", ">"))
        git(
            repo,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-qam",
            "strict boundary",
        )
        sha = git(repo, "rev-parse", "HEAD")
        self.audit.write_text(
            self.audit.read_text().replace(self.h.sha, sha).replace("09:59", "10:00")
        )
        self.peer.write_text("op=E42 attempt=A7 state=skipped\n")
        with patch.dict(os.environ, BRANCH_SCENARIO="true"):
            output = self.h.run()
        q = self.h.status()["questions"][0]
        self.assertEqual(q["status"], "установлен", output)
        ledger = q["active"]
        self.assertEqual(ledger["branch"]["sha"], sha)
        self.assertEqual(ledger["branch"]["line"], 2)
        self.assertEqual(ledger["alive"], ["observed_branch"])
        (run,) = ledger["trials"]
        self.assertEqual(run["boundary"]["created"], "10:00")
        self.assertEqual(run["actual"], "skipped")
        self.assertTrue(run["search"]["complete"])

    def test_unrelated_consumer_attempt_does_not_prove_incident(self):
        h = self.h
        self.peer.write_text("op=E42 attempt=A70 state=skipped\n")
        h.run()
        q = h.status()["questions"][0]
        self.assertIsNone(q["decision"])
        self.assertEqual(q["status"], "частичный")
        self.assertEqual(q["active"]["mechanisms"], ["creation"])
        self.assertEqual(q["active"]["alive"], ["creation", "processing"])
        self.assertIn("Состояние подписки у потребителя", q["missing"])
        self.assertEqual(len(q["active"]["trials"]), 1)
        self.assertEqual(len(q["active"]["probes"]), 1)

    def test_singleton_domain_does_not_turn_into_observation(self):
        self.audit.write_text(self.original)
        self.peer.write_text("op=E42 attempt=A7 state=skipped\n")
        self.h.run()
        q = self.h.status()["questions"][0]
        self.assertIsNone(q["decision"])
        self.assertEqual(q["active"]["unknown"], ["start"])
        self.assertEqual(q["active"]["predictions"], {"creation": None, "processing": None})
        self.assertEqual(q["active"]["alive"], ["creation", "processing"])
        self.assertIn("active_from", q["missing"])
        report = (self.h.case / "report.md").read_text()
        self.assertIn("Возможная причина (creation)", report)
        self.assertIn("Возможная причина (processing)", report)
        self.assertNotIn("Открыта: фильтр отклонил событие", report)
        self.assertNotIn("обработки..", report)
        self.assertIn("контроль applied, проверяемый вход skipped", report)

    def test_new_source_discovered_without_model_naming_it(self):
        cfg = self.cfg
        cfg["sources"]["consumer"] = cfg["sources"].pop("peer")
        self.h.cfg.write_text(json.dumps(cfg))
        self.peer.write_text("op=E42 attempt=A7 state=skipped\n")
        self.h.run()
        q = self.h.status()["questions"][0]
        self.assertEqual(q["status"], "установлен", q["notes"])
        self.assertEqual(q["active"]["probes"][0]["source"], "consumer")

    def test_historical_revision_and_actual_json_events(self):
        repo = self.base / "original"
        fixture = repo / "fixture.py"
        fixture.write_text(
            "from subscription import handle\nimport json,sys\nf=json.load(sys.stdin)\n"
            'out={"events":[]}\n'
            'for key in ("normal","boundary"):\n'
            '    out[key]=handle(f[key],f["active_from"])\n'
            '    out["events"].append({"input":key,"result":out[key]})\n'
            "print(json.dumps(out))\n"
        )

        def commit():
            git(repo, "add", ".")
            git(
                repo,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-qm",
                "fixture",
            )
            return git(repo, "rev-parse", "HEAD")

        historical = commit()
        self.audit.write_text(self.audit.read_text().replace(self.h.sha, historical))
        self.peer.write_text("op=E42 attempt=A7 state=skipped\n")
        handler = repo / "subscription.py"
        handler.write_text(handler.read_text().replace("created", "processed"))
        self.assertNotEqual(historical, commit())
        with patch.dict(os.environ, JSON_HARNESS="true"):
            self.h.run()
        q = self.h.status()["questions"][0]
        self.assertEqual(q["status"], "установлен", q["notes"])
        (run,) = q["active"]["trials"]
        self.assertEqual(run["sha"], historical)
        self.assertEqual(
            run["events"],
            [{"input": "normal", "result": "applied"}, {"input": "boundary", "result": "skipped"}],
        )

    def test_independent_record_disagrees_with_harness(self):
        self.peer.write_text("op=E42 attempt=A7 state=applied\n")
        self.h.run()
        q = self.h.status()["questions"][0]
        self.assertIsNone(q["decision"])
        self.assertTrue(q["active"]["conflict"])
        self.assertIn("веткой", q["missing"])
