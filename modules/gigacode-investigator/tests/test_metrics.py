import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator.metrics import display, summary
from investigator.store import Case


def question(quote="личное", *, partial=False, trials=(), goal="incident"):
    return {
        "goal": goal,
        "quote": quote,
        "status": "частичный" if partial else "установлен",
        "missing": "запись операции" if partial else "",
        "active": {
            "pending": {"input": "private"},
            "trials": [{"id": f"E{i}", "status": status} for i, status in enumerate(trials)],
        },
    }


class Metrics(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name) / "cases #1"

    def case(self, name, created, *questions, active=None, ticket="секрет", passes=2, **meta):
        case = Case(self.home / name, create=True)
        try:
            cfg = {"experiment_passes": passes}
            if active is not None:
                cfg["active_experiments"] = active
            for k, v in dict(
                {"created": created, "config": cfg, "status": "готово"}, **meta
            ).items():
                case.put(k, v)
            for i, q in enumerate(questions):
                case.save(dict(q, id=f"Q{i}"))
            if ticket:
                (case.path / "ticket.md").write_text(ticket)
        finally:
            case.db.close()

    def test_no_cases_and_broken_journal(self):
        self.assertEqual(summary(self.home)["active"]["questions"], 0)
        self.assertFalse(self.home.exists())
        broken = self.home / "broken" / "state.sqlite"
        broken.parent.mkdir(parents=True)
        broken.write_text("not sqlite")
        self.assertEqual(summary(self.home)["skipped"], 1)
        self.assertEqual(broken.read_text(), "not sqlite")

    def test_no_files_created_and_live_wal_visible(self):
        self.case("complete", 1, question())
        before = set(self.home.rglob("*"))
        self.assertEqual(summary(self.home)["baseline"]["cases"], 1)
        self.assertEqual(set(self.home.rglob("*")), before)
        journal = Case(self.home / "complete")
        try:
            journal.put("ssh_prompts", 2)
            self.assertEqual(summary(self.home)["baseline"]["ssh_prompts"], 2)
            journal.put("status", "работает")
            self.assertEqual(summary(self.home)["baseline"]["cases"], 0)
        finally:
            journal.db.close()

    def test_latest_pair_only_totals_include_all_incident_runs(self):
        old = question(partial=True)
        closed = question(trials=["matched"])
        self.case("zzz", 1, question())
        self.case("aaa", 2, old, question("второй", partial=True), question("третий"))
        self.case("active-old", 3, old, active=True, ssh_prompts=1)
        new = question("второй", trials=["inconclusive", "error"], partial=True)
        new["active"]["trials"].extend(
            [{"id": "E0", "status": "inconclusive"}, {"status": "error"}]
        )
        self.case(
            "active-new",
            4,
            closed,
            new,
            question("третий", trials=["matched"]),
            active=True,
            ssh_prompts=2,
        )
        result = summary(self.home)
        self.assertEqual(
            result["paired"],
            dict(questions=3, baseline_needs_data=2, now_with_trial=2, now_closed_with_trial=1),
        )
        self.assertEqual(result["baseline"]["questions"], 4)
        self.assertEqual(result["baseline"]["ssh_untracked_cases"], 2)
        self.assertEqual(
            result["active"],
            dict(
                cases=2,
                questions=4,
                partial=2,
                needs_data=2,
                trials=4,
                with_trial=3,
                matched=2,
                inconclusive=1,
                error=1,
                ssh_prompts=3,
                ssh_untracked_cases=0,
            ),
        )

    def test_require_exact_ticket_and_quote_and_exclude_verify_unfinished_and_rule(self):
        prefix = "A" * 1800
        self.case("one", 1, question(partial=True), ticket=prefix + "1", active=True, passes=0)
        self.case("two", 2, question(), ticket=prefix + "2", active=True)
        self.case("three", 3, question("другой"), ticket=prefix + "1", active=True)
        self.case("four", 4, question(), verification={"origin": "secret"})
        self.case(".verifications/verify-123", 5, question())
        self.case("incomplete", 6, question(), status="работает")
        self.case("rule", 7, question(goal="rule"))
        self.case("missing-ticket", 8, question(), ticket=None, ticket_context=prefix, active=True)
        result = summary(self.home)
        self.assertEqual(result["baseline"]["cases"], 1)
        self.assertEqual(result["active"]["cases"], 3)
        self.assertEqual(result["paired"]["questions"], 0)
        self.assertEqual(result["skipped"], 0)

    def test_no_matched_trial_no_claim_of_closure_and_no_identifiers(self):
        self.case("private-old", 1, question(partial=True))
        self.case("private-new", 2, question(trials=["error"]), active=True)
        for as_json in (False, True):
            out = io.StringIO()
            with redirect_stdout(out):
                display(self.home, as_json=as_json)
            text = out.getvalue()
            for sensitive in (
                "личное",
                "секрет",
                "private",
                str(self.home),
                "запись операции",
                "E0",
            ):
                self.assertNotIn(sensitive, text)
            if as_json:
                stats = json.loads(text)
                self.assertEqual(stats["paired"]["now_with_trial"], 1)
                self.assertEqual(stats["paired"]["now_closed_with_trial"], 0)
            else:
                self.assertIn("Обращения к человеку", text)
                self.assertIn("ошибок 1", text)
