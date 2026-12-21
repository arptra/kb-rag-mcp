"""Causal claims need matching revisions. Verification is isolated from ordinary investigations."""

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

from test_acceptance import INCIDENT_Q, ROOT, Harness, call
from verify_cli import EXCEPTION, FALSE, TRUE

sys.path.insert(0, str(ROOT / "app"))
from investigator.verify import assess, parse_claims


class Assessment(unittest.TestCase):
    def test_causal_claim_requires_exact_attempt_and_revision(self):
        sha = "b" * 40
        h = "operation=E42 attempt=A7 revision=" + sha
        statement = "return event.created"
        c = dict(
            quote="Oперацию обработали по дате создания.",
            kind="cause",
            operation="E42",
            attempt="A7",
        )
        facts = [
            dict(id="E1", kind="code", output=statement, version=sha, source="git", action="read"),
            dict(id="E2", kind="history", output=h, version="", source="audit", action="lookup"),
        ]
        refs = [dict(id=f["id"], quote=f["output"], side="for") for f in facts]
        draft = dict(
            status="supported", reason="Совпало.", next_step="Сверить исключения.", evidence=refs
        )
        self.assertEqual(assess(c, draft, facts)["status"], "supported")
        for changed, citations, evidence in (
            (dict(c, attempt="A"), refs, facts),
            (dict(c, operation="E4"), refs, facts),
            (dict(c, attempt=""), refs, facts),
            (c, refs[:1], facts),
            (c, refs, [dict(facts[0], version="a" * 40), facts[1]]),
            (c, [dict(refs[0], side="against"), refs[1]], facts),
            (dict(c, quote="Деньги списали в 10:59."), refs, facts),
        ):
            with self.assertRaises(ValueError):
                assess(changed, dict(draft, evidence=citations), evidence)

    def test_two_sources_can_conflict(self):
        claim = dict(quote="Всегда применяется правило.", kind="rule")
        facts = [
            dict(
                id="E1",
                kind="kb",
                output="Перенос разрешён",
                version="",
                source="kb",
                action="read",
            ),
            dict(
                id="E2",
                kind="kb",
                output="Перенос запрещён",
                version="",
                source="specs",
                action="read",
            ),
        ]
        refs = [
            dict(id=f["id"], quote=f["output"], side=side)
            for f, side in zip(facts, ("for", "against"))
        ]
        draft = dict(
            status="mixed",
            reason="Два документа расходятся.",
            next_step="Проверить даты.",
            evidence=refs,
        )
        self.assertEqual(assess(claim, draft, facts)["status"], "mixed")
        with self.assertRaises(ValueError):
            assess(claim, dict(draft, status="contradicted"), facts)

    def test_no_generated_claims_or_identifiers(self):
        item = dict(
            quote=FALSE,
            query="погашение",
            challenge="Сверить исключения",
            kind="event",
            operation="A444",
            attempt="B8",
        )
        with self.assertRaises(ValueError):
            parse_claims(dict(claims=[item]), TRUE, [])
        claim = parse_claims(dict(claims=[item]), FALSE, [])[0]
        self.assertEqual((claim["operation"], claim["attempt"]), ("", ""))

    def test_background_verification_checks_current_file_and_preserves_latest(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            h = Harness(base)
            h.ticket.write_text(INCIDENT_Q)
            h.run()
            path = h.case
            brief = path / "brief.md"
            brief.write_text(FALSE + "\n" + TRUE)
            before = {
                name: (path / name).read_bytes()
                for name in ("brief.md", "experience.json", "report.md")
            }
            (base / "kb/exception.md").write_text(EXCEPTION)
            cfg = json.loads(h.cfg.read_text())
            cfg["verify_claims"] = 1
            cfg["cli"] = dict(command=sys.executable, args=[str(ROOT / "tests/verify_cli.py")])
            h.cfg.write_text(json.dumps(cfg))
            started = call(
                [*h.base_cmd, "slash", "investigate-verify", "--"],
                env=dict(os.environ, INVESTIGATE_PIXEL_AGENTS="0"),
            )
            self.assertEqual(started.returncode, 0, started.stderr)
            ident = re.search(r"verify-[0-9a-f]{12}", started.stdout)[0]
            folder = h.home / ".verifications" / ident
            result = call([*h.base_cmd, "status", ident, "--watch"])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("verify.md", result.stdout)
            self.assertIn("verify.html", result.stdout)
            summary = call([*h.base_cmd, "status", ident])
            self.assertIn("C1 · Опровергнуто", summary.stdout)
            self.assertIn("Проверка завершена", summary.stdout)
            data = json.loads((folder / "verify.json").read_text())
            self.assertEqual(data["origin"], path.name)
            self.assertEqual(data["target"], "brief.md")
            self.assertIn("verify_claims", str(data["warnings"]))
            self.assertEqual(data["claims"][0]["status"], "contradicted")
            for name, content in before.items():
                self.assertEqual((path / name).read_bytes(), content)
            latest = json.loads(call([*h.base_cmd, "status", "--json"]).stdout)
            self.assertEqual(latest["case"], path.name)
            self.assertIn(ident, call([*h.base_cmd, "office", ident, "--once"]).stdout)
            self.assertEqual(
                call([*h.base_cmd, "amend", ident, "--ticket", str(h.ticket)]).returncode, 2
            )
