"""The walk consumes normal Git receipts and cannot assert which path ran in production."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import branches, code_walk, solver, sources


class CodeWalk(unittest.TestCase):
    def setUp(self):
        self.q = dict(id="Q1", quote="Почему заявка отклонена?", code_required=True)
        self.sha = "a" * 40
        self.catalog = {"loans": {"kind": "git", "version": self.sha}}
        self.evidence = []

    def record(self, job, out="", **extra):
        row = dict(
            id="E" + str(len(self.evidence) + 1),
            source="loans",
            git=True,
            version=self.sha,
            source_version=self.sha,
            owner="Q1",
            action=job,
            code=0,
            out=out,
        )
        row.update(extra)
        self.evidence.append(row)
        return row

    def step(self, fallback=False):
        return code_walk.next_step(
            self.catalog, self.catalog, self.evidence, self.q, fallback=fallback
        )

    def pending(self):
        return code_walk.pending(self.catalog, self.catalog, self.evidence, self.q)

    def test_live_checkout_homonym_then_caller_and_unqualified_callee(self):
        files = {
            "CreditPreview.java": """package credit;
class CreditPreview {
    // Rate preview. This rule is only for the simulator.
    boolean decideLoan(int amount) {
        if (amount > 5000) return false;
        return true;
    }
}
""",
            "LoanApi.java": """package credit;
class LoanApi {
    private final CreditPolicy policy = new CreditPolicy();
    boolean submitApplication(int amount) {
        return policy.decideLoan(amount);
    }
}
""",
            "CreditPolicy.java": """package credit;
import static credit.LimitRule.thresholdDecision;
class CreditPolicy {
    boolean decideLoan(int amount) {
        return thresholdDecision(amount);
    }
    void unrelated() { archiveReports(); }
    void archiveReports() {}
}
""",
            "LimitRule.java": """package credit;
class LimitRule {
    static boolean thresholdDecision(int amount) {
        if (amount >= 1000) return false;
        return true;
    }
}
""",
            "LoanApiTest.java": "class LoanApiTest { boolean decideLoan(int amount) { return false; } }",
            "Notes.java": '// suggest decideLoan(amount)\nclass Notes { String text = "thresholdDecision(amount)"; }',
        }
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(os.environ, INVESTIGATE_JAVA_INDEX="0"),
        ):
            root = Path(folder)

            def git(*args):
                return subprocess.check_output(
                    [
                        "git",
                        "-c",
                        "user.name=Tester",
                        "-c",
                        "user.email=tester@example.invalid",
                        *args,
                    ],
                    cwd=root,
                    text=True,
                    env={
                        "PATH": os.environ["PATH"],
                        "HOME": folder,
                        "GIT_CONFIG_NOSYSTEM": "1",
                        "GIT_CONFIG_GLOBAL": os.devnull,
                    },
                ).strip()

            git("init", "-q")
            for path, body in files.items():
                (root / path).write_text(body, encoding="utf-8")
            git("add", ".")
            git("commit", "-qm", "credit")
            self.sha = git("rev-parse", "HEAD")
            self.catalog["loans"]["version"] = self.sha

            def run(**job):
                self.assertEqual(job.pop("source", "loans"), "loans")
                artifact = job.pop("artifact", "")
                result = sources.execute(self.catalog["loans"], root, job, self.sha, 5)
                self.assertEqual(result["code"], 0, result)
                result["out"] = result["out"][: 6000 if job["action"] == "read" else 1800]
                return self.record(job, artifact=artifact, **result)

            first = run(action="search", query="CreditPreview.java#decideLoan")
            self.assertTrue(first["out"].startswith("CreditPreview.java:4:"))
            run(action="read", path="CreditPreview.java", line=1)
            self.assertEqual(self.step()["query"], "decideLoan")
            run(**self.step())
            self.assertIn("decideLoan", self.pending())
            while job := self.step():
                self.assertIn(job["action"], ("read", "search"))
                self.assertIn("E", job["artifact"])
                run(**job)
            actions = [event["action"] for event in self.evidence]
            reads = [a["path"] for a in actions if a["action"] == "read"]
            self.assertCountEqual(
                reads, ["CreditPreview.java", "CreditPolicy.java", "LoanApi.java", "LimitRule.java"]
            )
            self.assertFalse(any("archiveReports" in str(a) for a in actions))
            self.assertEqual(self.pending(), "")
            self.assertIsNone(self.step(fallback=True))
            self.assertEqual(git("status", "--porcelain"), "")
            guards = branches.mine(self.evidence, "Q1")
            self.assertEqual({g["path"] for g in guards}, {"CreditPreview.java", "LimitRule.java"})
            rule = next(g for g in guards if g["path"] == "LimitRule.java")
            self.assertEqual((rule["line"], rule["sha"]), (4, self.sha))
            spec = {"branch": {"id": rule["id"], "then": "reject", "else": "approve"}}
            branches.apply(spec, guards)
            self.assertEqual(solver.solve(spec, backend="python")["boundary"], {"amount": 1000})

    def test_broad_search_comment_does_not_gate_out_the_real_declaration(self):
        search = dict(action="search", query="loan credit limit")
        self.record(
            search,
            "Preview.java:1: // loan credit limit\n"
            "Catalog.java:1: // annual credit limit\n"
            "Credit.java:7: public class Credit {\n"
            "Limits.java:12: boolean loanLimitExceeded(int amount) {",
        )
        self.record(
            dict(action="read", path="Preview.java", line=1), "Preview.java:1: // loan credit limit"
        )
        self.assertEqual((self.step()["path"], self.step()["line"]), ("Limits.java", 8))
        self.assertIn("loanLimitExceeded", self.pending())
        self.record(
            dict(action="read", path="Limits.java", line=8),
            "Limits.java:12: boolean loanLimitExceeded(int amount) {",
        )
        self.assertEqual(self.pending(), "")
        self.assertEqual(self.step()["query"], "loanLimitExceeded")

    def test_directed_bare_symbol_outranks_previous_entry_and_ignores_operation_id(self):
        self.q.update(
            code_directions=[
                "Сравни OldRoute.callNow",
                "Посмотри ещё checkLoan и check_fee для operationId",
            ],
            quote="Обращение по кредиту",
        )
        self.assertEqual(code_walk.entries(self.q), ["checkLoan", "check_fee", "OldRoute.callNow"])
        self.record(
            dict(action="read", path="Prev.java", line=1), "Prev.java:1: return uncheckedCall();"
        )
        self.assertEqual(self.step()["query"], "checkLoan")

    def test_multiple_named_entries_require_reads_not_search_hits(self):
        self.q["quote"] = "Сравни LoanApi.decideLoan() и OnlinePolicy#reviewLoan"
        self.q["code_hints"] = "Также проверь правила в NightBatch.java:82"
        self.assertCountEqual(
            code_walk.entries(self.q),
            ["LoanApi.decideLoan", "OnlinePolicy.reviewLoan", "NightBatch.java:82"],
        )
        self.record(
            dict(action="read", path="LoanApi.java", line=1),
            "LoanApi.java:2: boolean decideLoan(int amount) {",
        )
        self.record(
            dict(action="search", query="OnlinePolicy.reviewLoan"),
            "Other.java:1: public boolean reviewLoan(int amount) {\nOnlinePolicy.java:31: boolean reviewLoan(int n) {",
        )
        self.assertEqual(self.step()["path"], "OnlinePolicy.java")
        self.assertIn("OnlinePolicy", self.pending())
        self.record(
            dict(action="read", path="OnlinePolicy.java", line=27),
            "OnlinePolicy.java:31: boolean reviewLoan(int n) {",
        )
        self.assertEqual(self.step()["query"], "NightBatch.java")
        self.record(
            dict(action="search", query="NightBatch.java"), "bank/NightBatch.java:1: package bank;"
        )
        self.assertEqual((self.step()["path"], self.step()["line"]), ("bank/NightBatch.java", 78))
        self.record(
            dict(action="read", path="bank/NightBatch.java", line=78),
            "bank/NightBatch.java:82: if (balance >= 200) {",
        )
        self.assertEqual(self.pending(), "")

    def test_typed_path_precedes_homonyms_and_only_actual_read_lines_are_seen(self):
        job = dict(action="read", path="Loan.java", line=1)
        entry = dict(
            kind="CALLS", path="Loan.java", line=34, at=1, signature="Loan#actualRule(int)"
        )
        self.record(job, "Loan.java:1: return actualRule(loan);", java_links=[entry])
        self.record(
            dict(action="search", query="actualRule"), "Fake.java:19: boolean actualRule(int n) {"
        )
        self.assertEqual((self.step()["path"], self.step()["line"]), ("Loan.java", 30))
        self.assertIn("javac", self.pending())
        self.record(
            dict(action="read", path="Loan.java", line=30), "Loan.java:34: if (amount > 10) {"
        )
        self.assertIsNone(self.step())
        self.assertEqual(self.pending(), "")

    def test_closed_checks_and_scope_prevent_false_edges(self):
        self.record(
            dict(action="read", path="policy.py", line=1),
            "policy.py:1:     return check_limit(amount) # callOther()\n"
            'policy.py:2:     note = "runExternal()"\n'
            "foreign.py:4:     forgedCall()",
        )
        search = dict(action="search", query="check_limit")
        for kwargs in (
            {"owner": "Q2"},
            {"git": False},
            {"code": 124},
            {"version": "b" * 40},
            {"source_version": "c" * 40},
        ):
            self.record(dict(search, query="other"), "bad.py:1: def check_limit(x):", **kwargs)
        self.assertEqual(self.step()["query"], "check_limit")
        self.record(
            search,
            "tests/test_limit.py:2: def check_limit(x):\n"
            "../outside.py:3: def check_limit(x):\n"
            "other.py:10: # def check_limit(x):\n"
            "other.py:20: def check_limits(x):",
        )
        self.assertIsNone(self.step())
        self.assertEqual(self.pending(), "")
        self.evidence.pop()
        self.catalog["loans"]["auto_reads"] = False
        self.assertIsNone(self.step())
        self.catalog["loans"]["auto_reads"] = True
        self.catalog["loans"]["version"] = "b" * 40
        self.assertIsNone(self.step())

    def test_new_instruction_precedes_old_candidates_after_many_checks(self):
        self.record(
            dict(action="read", path="main.kt", line=1), "main.kt:2: return validateLoan(loan)"
        )
        self.record(
            dict(action="search", query="validateLoan"),
            "Rules.kt:33: fun validateLoan(x: Loan): Boolean {",
        )
        for i in range(10):
            self.record(dict(action="search", query=f"old{i}"), artifact="Обход кода · E1")
        self.assertEqual(self.step()["line"], 29)
        self.assertIn("Rules.kt:33", self.pending())
        self.q["code_directions"] = ["Проверь метод NewPolicy.checkLimit"]
        self.assertEqual(self.step()["query"], "NewPolicy.checkLimit")
        self.assertIn("NewPolicy", self.pending())
        filtered = code_walk.next_step(
            self.catalog,
            self.catalog,
            self.evidence,
            self.q,
            permitted=lambda source, job: job["action"] == "read",
        )
        self.assertEqual(filtered["line"], 29)
        self.record(
            dict(action="search", query="NewPolicy.checkLimit"),
            "NewPolicy.kt:11: fun checkLimit(x: Loan): Boolean {",
        )
        self.assertEqual(self.step()["path"], "NewPolicy.kt")
        self.record(
            dict(action="read", path="NewPolicy.kt", line=7),
            "NewPolicy.kt:11: fun checkLimit(x: Loan): Boolean {",
        )
        self.assertEqual(self.step()["line"], 29)
        self.record(dict(action="search", query="checkLimit"))
        self.assertEqual(self.step(fallback=True)["line"], 29)
        self.record(dict(action="read", path="Rules.kt", line=29), code=124, version="")
        self.assertIsNone(self.step(fallback=True))
        self.assertIn("Rules.kt:33", self.pending())
