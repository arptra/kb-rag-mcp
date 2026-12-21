import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator.verify_view import LABELS, render


def sample():
    return {
        "id": "verify-001",
        "target": "brief.md",
        "origin": "case-19",
        "checked_at": "2026-12-21 10:03 UTC",
        "sha256": "abcd",
        "warnings": [],
        "claims": [
            {
                "id": "C1",
                "quote": "Обращение получено дважды.",
                "status": "mixed",
                "challenge": "Может ли одно обращение оставить две записи?",
                "reason": "В журнале две записи, но у них один номер.",
                "next_step": "Сопоставить записи с исходными обращениями.",
                "evidence": [
                    {
                        "id": "E123",
                        "source": "history",
                        "action": "lookup",
                        "version": "v1",
                        "quote": "two records",
                        "side": "for",
                    },
                    {
                        "id": "E456",
                        "source": "audit",
                        "action": "search",
                        "version": "",
                        "quote": "one id",
                        "side": "against",
                    },
                ],
            }
        ],
    }


class VerifyView(unittest.TestCase):
    def test_scope_order_and_evidence(self):
        data = sample()
        data["warnings"] = ["Нет ответа от базы."]
        c = data["claims"][0]
        data["claims"] += [
            dict(c, id="C2", status="supported", evidence=c["evidence"][:1]),
            dict(c, id="C3", status="unknown", evidence=[]),
            dict(c, id="C4", status="contradicted", evidence=c["evidence"][1:]),
        ]
        for view in render(data):
            self.assertIn("Подтверждено 1 из 4", view)
            self.assertIn("Ограничения проверки", view)
            self.assertIn("Нет ответа от базы.", view)
            self.assertIn("case-19", view)
            self.assertIn("abcd", view)
            self.assertIn("evidence/E456.json", view)
            self.assertIn("evidence/E123.json", view)
            self.assertIn("В пользу утверждения", view)
            self.assertIn("Против утверждения", view)
            self.assertIn("one id", view)
            self.assertIn(c["challenge"], view)
            self.assertIn(c["reason"], view)
            self.assertIn(c["next_step"], view)
            for label in LABELS.values():
                self.assertIn(label, view)
            order = [view.index(key) for key in ("C4", "C1", "C3", "C2")]
            self.assertEqual(order, sorted(order))
        self.assertEqual(data["claims"][0]["id"], "C1")

    def test_untrusted_text_and_links(self):
        data = sample()
        c = data["claims"][0]
        c["quote"] = "<script>alert(1)</script>\n[x](javascript:bad)"
        c["evidence"][0]["quote"] = '"><img src=x onerror=bad>'
        data["target"] = "</title><script>"
        for view in render(data):
            self.assertNotIn("<script>", view)
            self.assertNotIn("<img", view)
        markdown, html = render(data)
        self.assertNotIn("[x](javascript:", markdown)
        self.assertIn("default-src 'none'", html)
        c["evidence"][0]["id"] = "E/../../foo"
        with self.assertRaises(ValueError):
            render(data)

    def test_missing_claims_and_qualified_success(self):
        data = sample()
        data["claims"][0]["status"] = "supported"
        data["claims"][0]["evidence"].pop()
        for view in render(data):
            self.assertIn("только к выделенным утверждениям", view)
        for view in render(dict(data, claims=[])):
            self.assertIn("Оценить отчёт не удалось", view)
