import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scenario_cli import INCIDENT_Q
from test_acceptance import ROOT, Harness, call

sys.path.insert(0, str(ROOT / "app"))
from investigator import brief, experiments
from investigator.brief_view import render


def setup_report(h):
    folder = h.base
    (folder / "stand.json").write_text("{}")
    profile = folder / "mcp.json"
    profile.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "corp-kb": {
                        "command": sys.executable,
                        "args": [str(ROOT / "tests/discovery_mcp.py"), "corp-kb", str(folder)],
                    }
                }
            }
        )
    )
    cli = folder / "report-cli"
    shutil.copyfile(ROOT / "tests/brief_cli.py", cli)
    cli.chmod(0o755)
    cfg = json.loads(h.cfg.read_text())
    cfg["mcp_settings"] = str(profile)
    cfg["cli"]["command"] = str(cli)
    h.cfg.write_text(json.dumps(cfg))


class Brief(unittest.TestCase):
    def test_stall_to_verified_test_then_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp))
            h.ticket.write_text(INCIDENT_Q)
            with patch.dict(os.environ, STALL_UNTIL_EXPERIMENT="yes"):
                out = h.run()
            self.assertIn("Сравнение версий", out)
            q = h.status()["questions"][0]
            self.assertEqual(q["decision"]["kind"], "incident")
            self.assertEqual(q["experiment_count"], 1)
            self.assertEqual(sum(row["kind"] == "test" for row, _ in h.journal()), 1)
            test = next(r for row, r in h.journal() if row["kind"] == "test")
            inputs = test["intent"]["action"]["input"]
            self.assertEqual(inputs["normal"]["processed"], inputs["boundary"]["processed"])
            self.assertNotEqual(inputs["normal"]["created"], inputs["boundary"]["created"])
            original = {p: (h.case / p).read_bytes() for p in ("report.md", "experience.json")}
            self.assertEqual(call([*h.base_cmd, "report"]).returncode, 2)
            setup_report(h)
            run = call([*h.base_cmd, "slash", "investigate-report", "--", h.case.name])
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            text = (h.case / "brief.md").read_text()
            html = (h.case / "brief.html").read_text()
            self.assertIn("Как это проверили", text)
            self.assertIn("Причина подтверждена", html)
            self.assertIn(q["decision"]["evidence"], html)
            self.assertIn("D-27", text)
            self.assertIn("Что предлагаем", text)
            request = json.loads((h.base / "invocations.jsonl").read_text().splitlines()[0])
            self.assertEqual(request[:2], ["corp-kb", "kb_search"])
            self.assertNotIn("E42", request[2]["query"])
            for key in ("BAD_TERM", "REFUSE_BRIEF"):
                result = call([*h.base_cmd, "report"], env=dict(os.environ, **{key: "yes"}))
                self.assertEqual(result.returncode, 2)
                self.assertIn("не прошёл проверку", result.stderr)
                self.assertEqual((h.case / "brief.html").read_text(), html)
                self.assertEqual((h.case / "brief.md").read_text(), text)
            for p, data in original.items():
                self.assertEqual(data, (h.case / p).read_bytes())
            self.assertEqual(h.status()["questions"][0], q)

    def test_citations_and_nonconfirmation(self):
        ctx = {
            "facts": [{"id": "E1", "output": "пропуск"}],
            "verdict": {"kind": "partial"},
            "kb": {
                "K1": {
                    "title": "Подписка",
                    "excerpt": "<script>alert(1)</script>",
                    "index": "",
                    "document": "D1",
                }
            },
        }
        draft = dict(
            title="Подписка",
            finding="Получена жалоба.",
            proposal="Нужна проверка.",
            conclusion="Недостаточно данных.",
            terms=[dict(name="Подписка", source="K1")],
            steps=[
                dict(
                    id="E1",
                    why="Чтобы уточнить.",
                    action="Сверили.",
                    inference="Нужна проверка.",
                    quote="пропуск",
                )
            ],
        )
        valid = brief.validate(draft, ctx)
        section = dict(
            valid, question="Q1", level=brief.LEVELS["partial"], confirmed=False, kb=ctx["kb"]
        )
        md, html = render("case-0", [section])
        self.assertIn("Причину установить не удалось", md)
        self.assertNotIn("<script>", html)
        for change in (
            dict(quote="фальшивка"),
            dict(id="E2"),
            dict(action="Списали 500 рублей."),
            dict(why="Из-за XYZ."),
        ):
            with self.assertRaises(ValueError):
                brief.validate(dict(draft, steps=[dict(draft["steps"][0], **change)]), ctx)
        self.assertEqual(brief.documents([{"query": "Подписка", "results": []}]), [])
        ctx["facts"][0]["output"] += " 09:59 10:01"
        with self.assertRaises(ValueError):
            brief.validate(dict(draft, finding="Подписка действует с 10:59."), ctx)
        brief.validate(dict(draft, finding="Подписка действует с 10:01."), ctx)

    def test_audit_requests_one_revision(self):
        def reply(v):
            return dict(code=0, out=json.dumps(v))

        responses = [
            reply({"revision": 1}),
            reply({"accept": False, "reason": "Уточнить время"}),
            reply({"revision": 2}),
            reply({"accept": True, "reason": "Проверено"}),
        ]
        with (
            patch.object(brief, "model", side_effect=responses) as model,
            patch.object(brief, "validate", side_effect=lambda draft, ctx: draft),
        ):
            self.assertEqual(brief.compose({}, 1, {}), {"revision": 2})
            self.assertEqual(model.call_args_list[2].args[2]["corrections"], "Уточнить время")

    def test_model_override_preserves_cli_restrictions(self):
        cli = {"args": ["--max-tool-calls", "0", "-m", "first", "--model=second"]}
        with patch.dict(os.environ, INVESTIGATE_REPORT_MODEL="deepseek-test"):
            self.assertEqual(
                brief.report_cli({"cli": cli})["args"],
                ["--max-tool-calls", "0", "--model", "deepseek-test"],
            )
        self.assertNotIn("deepseek-test", cli["args"])

    def test_passes_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(Path(tmp))
            h.ticket.write_text(INCIDENT_Q)
            cfg = json.loads(h.cfg.read_text())
            h.cfg.write_text(json.dumps(dict(cfg, experiment_passes=0)))
            with patch.dict(os.environ, STALL_UNTIL_EXPERIMENT="yes"):
                h.run()
            self.assertEqual(h.status()["questions"][0]["status"], "частичный")
            self.assertFalse(any(r["kind"] == "experiment" for r, _ in h.journal()))

    def test_proposals_must_distinguish_and_diversify(self):
        a = dict(
            source="A",
            artifact="boundary",
            hypotheses=["first", "second"],
            predictions=["pass", "skip"],
        )
        b = dict(a, source="B")
        self.assertEqual(
            experiments.proposals({"checks": [dict(a, predictions=["x", "xx"]), a, a, b]}),
            [a, b, a],
        )
        self.assertFalse(experiments.meaningful({"code": 0, "out": '{"query":"foo","results":[]}'}))
        self.assertTrue(experiments.meaningful({"code": 0, "out": "0"}))
