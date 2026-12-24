"""Synthetic local ledger. A repeated observation is never a second posting."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import boundary, local_history, reconciliation, workbook  # noqa: E402

BASE = dict(
    operation="OP-735",
    attempt="A4",
    loanId="L-12",
    status="POSTED",
    postingId="P-14",
    debtType="проценты",
    amount="101,11",
    leg="DEBIT",
    stage="posting",
    unit="ruble",
    currency="RUB",
    postingDate="2026-10-11",
    workbookSheet=1,
    workbookRow=2,
)
Q = dict(quote="Операция OP-735")


def match(*rows, q=Q, complete=True):
    data = [(f"E{i}", f"file{i}", i, row) for i, row in enumerate(rows, 1)]
    return reconciliation.match(q, data, {x[1] for x in data}, complete=complete)


class Compare(unittest.TestCase):
    def test_notifications_are_not_postings(self):
        notice = dict(BASE, eventType="notification")
        info = match(notice, notice, BASE, BASE)
        self.assertEqual(info["state"], "unambiguous")
        branch = info["branches"][0]
        self.assertEqual(branch["kind"], "single_posting")
        self.assertEqual(branch["notifications"], 2)
        self.assertEqual(branch["posting_ids"], ["P-14"])

    def test_distinct_final_postings_still_need_evidence(self):
        branch = match(BASE, dict(BASE, postingId="P-15"))["branches"][0]
        self.assertEqual(branch["kind"], "multiple_final_postings")
        self.assertEqual(branch["posting_ids"], ["P-14", "P-15"])
        self.assertEqual(branch["status"], "open")
        self.assertEqual(branch["comparisons"], [])
        for x in ("PENDING", "FAILED", "DRAFT"):
            self.assertEqual(
                match(BASE, dict(BASE, postingId="P-15", status=x))["branches"][0]["kind"],
                "single_posting",
            )

    def test_other_credit_or_attempt_is_separate(self):
        for changes in (dict(loanId="L-13"), dict(attempt="A5")):
            info = match(BASE, dict(BASE, **changes))
            self.assertEqual(info["state"], "ambiguous")
            self.assertEqual([x["rows"] for x in info["branches"]], [1, 1])
        self.assertEqual(match(BASE, dict(BASE, operation="OP-7350"))["state"], "candidate")
        credit = match(BASE, dict(BASE, operation="OP-7350"), q={"quote": "loanId=L-12"})
        self.assertEqual(credit["state"], "ambiguous")
        self.assertEqual(match(BASE, BASE, q={"quote": "Сумма 101,11 руб."})["state"], "missing")

    def test_reversed_posting_does_not_reactivate_on_redelivery(self):
        rev = dict(BASE, postingId="P-15", reversalOf="P-14")
        branch = match(BASE, rev, BASE)["branches"][0]
        self.assertEqual(branch["kind"], "reversal")
        self.assertEqual(branch["reversed_ids"], ["P-14"])
        self.assertEqual(branch["posting_ids"], [])
        self.assertEqual(branch["comparisons"], [])

    def test_stage_unit_loan_leg_account_id_and_date_are_not_interchangeable(self):
        for key, value in {
            "loanId": "L-88",
            "stage": "calculation",
            "unit": "kopeck",
            "leg": "CREDIT",
            "currency": "USD",
            "postingDate": "2026-10-12",
            "attempt": "A5",
            "accountNumber": "749102",
            "postingId": "P-16",
            "debtType": "пени",
            "reversed": True,
            "reversalOf": "P-14",
            "status": "REVERSED",
        }.items():
            with self.subTest(key=key):
                rows = [
                    ("E1", "book1", json.dumps(BASE)),
                    ("E2", "book2", json.dumps(dict(BASE, **{key: value}))),
                ]
                self.assertEqual(
                    reconciliation.compare(
                        {"quote": "Операция OP-735 попытка A4"}, rows, {"book1", "book2"}
                    ),
                    [],
                )
        self.assertEqual(match(BASE, dict(BASE, amount=105), complete=False)["state"], "blocked")

    def test_account_is_not_exposed_or_erased(self):
        rows = [
            local_history._normalize(dict(BASE, accountNumber=x))[0]
            for x in ("47421998", "47421999")
        ]
        self.assertNotIn("4742199", str(rows))
        self.assertNotEqual(rows[0]["accountRef"], rows[1]["accountRef"])
        self.assertEqual(match(*rows)["branches"][0]["comparisons"], [])
        self.assertEqual(workbook.amount_text("10 100,38"), "10100.38")
        self.assertFalse(workbook.amount_text("10 10,38"))

    def test_production_variants_cannot_go_to_synthetic_test_or_search(self):
        scope = boundary.Scope.__new__(boundary.Scope)
        scope.ids = set()
        scope.remember(
            "loanId=INT-73510. Телефон +7 (999) 123-45-67. ФИО: Примеров Выдуманный Викторович"
        )
        for value in (
            "int_73510",
            "INT73510",
            "INT%2D73510",
            "79991234567",
            "8(999)1234567",
            "Викторович",
        ):
            with self.subTest(value=value):
                self.assertFalse(
                    scope.allowed({"kind": "git"}, {"action": "test", "input": {"loan": value}})
                )
                self.assertFalse(
                    scope.allowed({"kind": "graph_http"}, {"action": "search", "query": value})
                )
        self.assertTrue(
            scope.allowed({"kind": "git"}, {"action": "test", "input": {"amount": 1000}})
        )
        self.assertTrue(
            scope.allowed({"kind": "graph_http"}, {"action": "search", "query": "loan-service"})
        )
