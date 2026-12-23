"""Attached export reads use the normal worker, quota, receipt and incident binding."""

import hashlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import itinerary, local_history, provenance, resolver, sources
from investigator.engine import Coordinator
from investigator.store import Case


def attachment(path, text):
    content = text.encode()
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(content)
    return dict(
        kind="history_files",
        role="history",
        path=str(path),
        attachment=True,
        version=hashlib.sha256(content).hexdigest(),
        origin="operator-attachments",
    )


def read(source, query):
    job = dict(action="lookup", query=query)
    result = sources.execute(source, None, job, source["version"], 5)
    result["intent"] = {"action": job}
    return result


class Formats(unittest.TestCase):
    def test_explicit_anchor_labels_only(self):
        examples = {
            "По кредиту 123456 списали платёж": {"loannumber": "123456"},
            "RRN 000012345678": {"rrn": "000012345678"},
            "по номеру, номер операции 123": {"operation": "123"},
            '{"operation_id":"E42", "attemptId": "A1"}': {"operation": "E42", "attempt": "A1"},
            "correlation_id=C7, postingId=P7, messageId=M7, eventId=E7": {
                "correlationid": "C7",
                "postingid": "P7",
                "messageid": "M7",
                "eventid": "E7",
            },
            "транзакция T-456": {"transactionid": "T-456"},
            "RRN 123 и rrn 1230": {},
            "Платёж 1000 рублей от 12.02.2026": {},
        }
        for text, expected in examples.items():
            with self.subTest(text=text):
                self.assertEqual(itinerary.anchors({"quote": text}), expected)

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()

    def test_exact_key_only_no_substrings_or_matching_unrelated_columns(self):
        variants = {
            "json": json.dumps(
                {
                    "rows": [
                        {"operationId": "123", "attemptId": 0, "status": "posted"},
                        {"operationId": 1230, "attemptId": "0", "status": "failed"},
                        {"operationId": 321, "attemptId": "0", "traceId": "123"},
                    ]
                },
                indent=4,
            ),
            "jsonl": '{"op":"123","attempt":"0","status":"posted"}\n{"op":1230,"attempt":"0","status":"failed"}',
            "csv": "\ufeffoperation_id;attempt_id;status\r\n123;0;posted\r\n1230;0;failed",
            "txt": "op=123 attempt=0 status=posted\nop=1230 attempt=0 status=failed",
            "log": "[INFO] op=123 attempt=0 status=posted\nop=1230 attempt=0 status=failed",
        }
        for ext, text in variants.items():
            with self.subTest(ext=ext):
                s = attachment(self.root / ("audit." + ext), text)
                row = read(s, "operation=123 attempt=0")
                self.assertEqual(row["code"], 0, row)
                self.assertEqual(row["record_numbers"], [1])
                self.assertEqual(row["version"], s["version"])
                self.assertEqual(list(resolver._events(row))[0][0], ("123", "0"))
                self.assertEqual(list(itinerary._records(row, s))[0]["status"], "posted")
                self.assertNotIn("failed", row["out"])
                self.assertEqual(read(s, "123 0")["out"], row["out"])
                self.assertFalse(read(s, "operation=12")["out"])
                self.assertFalse(read(s, "operation=123 attempt=1")["out"])

    def test_flattening_does_not_invent_provenance(self):
        s = attachment(
            self.root / "x.json",
            json.dumps(
                [
                    {"query": {"operation": "E1"}, "rows": [{"attempt": "A1"}]},
                    {
                        "operation": "E1",
                        "payload": {"attempt": "A1"},
                        "password": "PRIVATE",
                        "token": "PRIVATE",
                    },
                    {"otherId": "E1", "attempt": "A1"},
                    {"traceId": "E1", "attempt": "A1"},
                ]
            ),
        )
        r = read(s, "operation=E1")
        self.assertEqual(json.loads(r["out"]), {"operation": "E1"})
        self.assertFalse(list(resolver._events(r)))
        self.assertFalse(read(s, "operation=E1 attempt=A1")["out"])
        self.assertNotIn("PRIVATE", read(s, "@fields")["out"])
        for bad in ("attempt=A1", "otherId=E1", "sql=E1", "operation=E1 operation=E2"):
            self.assertNotEqual(read(s, bad)["code"], 0)

    def test_changed_snapshot_directory_and_symlink_are_not_read(self):
        s = attachment(self.root / "x.log", "op=E1 attempt=A1")
        Path(s["path"]).write_text("op=E1 attempt=A2")
        link = self.root / "link.log"
        link.symlink_to(s["path"])
        for path in (s["path"], str(link), str(self.root)):
            r = read(dict(s, path=path), "operation=E1")
            self.assertNotEqual(r["code"], 0)
            self.assertFalse(r["out"])

    def test_database_columns_are_read_as_single_attempt_with_its_own_revision(self):
        sha = "a" * 40
        s = attachment(
            self.root / "x.csv",
            "OPERATION_ID,ATTEMPT_ID,SERVICE_NAME,SHA,STATUS\nE42,A1,debit," + sha + ",posted",
        )
        r = read(s, "E42 A1")
        observed = list(resolver._events(r))
        self.assertEqual(observed[0][0], ("E42", "A1"))
        self.assertEqual(observed[0][1]["service"], "debit")
        self.assertEqual(observed[0][1]["sha"], sha)
        self.assertFalse(read(s, "E42 A10")["out"])

    def test_multiline_output_remains_readable_for_resolver_and_itinerary(self):
        s = attachment(
            self.root / "x.md", "op=E42 attempt=A1 status=ok\nop=E42 attempt=A2 status=paid"
        )
        r = read(s, "E42")
        self.assertEqual([pair for pair, _ in resolver._events(r)], [("E42", "A1"), ("E42", "A2")])
        self.assertEqual(len(list(itinerary._records(r, s))), 2)

    def test_invalid_export_and_large_match_cannot_be_partial_proof(self):
        for name, text in (
            ("x.json", '{"op":"E1","op":"E2"}'),
            ("x.jsonl", '{"op":"E1","attempt":"A1"}\n{"op":'),
            ("x.csv", "op,op,status\nE1,E2,posted"),
            ("x.log", "op=E1 attempt=A1 status=ok\n" * 513),
        ):
            with self.subTest(name=name):
                row = read(attachment(self.root / name, text), "operation=E1")
                self.assertNotEqual(row["code"], 0)
                self.assertFalse(row["out"])


class Collect(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.case = Case(Path(work.name).resolve() / "case", create=True)
        self.addCleanup(self.case.db.close)
        self.case.deadline = time.time() + 40
        self.case.put("epoch", 1)
        self.q = dict(
            id="Q1",
            round=0,
            quote="По заказу ORD-71 пропущен платёж",
            goal="incident",
            operation="",
            attempt="",
            notes=[],
            hypotheses=[],
        )

    async def configure(self, *items):
        sources = {
            f"attachment-{i}": attachment(
                self.case.path / "attachments" / f"attachment-{i}.{ext}", text
            )
            for i, (ext, text) in enumerate(items, 1)
        }
        self.case.put(
            "config",
            dict(sources=sources, timeout=8, checks_per_question=12, data_mode="production"),
        )
        self.co = Coordinator(self.case)
        for name in sources:
            await self.co.source(name, "")
        self.case.save(self.q)

    async def test_real_worker_chain_pins_lookup_and_resolves_only_the_matching_order(self):
        await self.configure(
            ("csv", "orderId,paymentId\nORD-710,P-8\nORD-71,P-7"),
            (
                "jsonl",
                '{"paymentId":"P-7","op":"OP-11","attempt":"A1","status":"posted"}\n'
                '{"paymentId":"P-8","op":"OP-22","attempt":"A2","status":"declined"}',
            ),
        )
        self.assertTrue(await local_history.collect(self.co, self.q), self.q["notes"])
        self.assertTrue(await local_history.collect(self.co, self.q), self.q["notes"])
        _, events, _, cut, binding = itinerary.facts(self.co, self.q)
        self.assertFalse(cut)
        self.assertEqual(binding["operation"], "OP-11")
        self.assertEqual(len(binding["ids"]), 2)
        self.assertTrue(set(binding["ids"]) <= set(self.q["pin"]))
        self.assertNotIn("OP-22", str(events))
        self.assertFalse(
            provenance.independent(*[item for s in self.co.sources.values() for item in (s, {})])
        )
        self.assertTrue(all(r["kind"] == "lookup" for r in self.case.rows("Q1")))

    async def test_overview_has_no_ids_when_there_is_no_key(self):
        self.q.update(quote="Не пришли деньги, сумма 123 руб.")
        await self.configure(("log", "op=OP-901 attempt=A7 status=debited"))
        self.assertTrue(await local_history.collect(self.co, self.q))
        row = self.co.evidence(self.q)[0]
        self.assertEqual(row["action"]["query"], "@fields")
        self.assertNotIn("OP-901", row["out"])
        self.assertNotIn("debited", row["out"])
        self.assertIn("status", row["out"])
        self.assertFalse(itinerary.facts(self.co, self.q)[1])
        self.assertFalse(await local_history.collect(self.co, self.q))

    async def test_operator_hint_starts_a_lookup_without_binding_the_ticket(self):
        self.q.update(quote="Списали дважды", code_hints="Посмотри заказ ORD-71")
        await self.configure(("txt", "orderId=ORD-71 op=E42 attempt=A1"))
        self.assertTrue(await local_history.collect(self.co, self.q))
        _, events, _, _, binding = itinerary.facts(self.co, self.q)
        self.assertEqual(events[0]["operation"], "E42")
        self.assertFalse(binding)
        self.assertFalse(self.q["operation"])

    async def test_multiple_operations_do_not_trigger_a_guess(self):
        await self.configure(
            ("log", "orderId=ORD-71 op=E42 attempt=A1\norderId=ORD-71 op=E43 attempt=A1")
        )
        self.assertTrue(await local_history.collect(self.co, self.q))
        self.assertTrue(itinerary.facts(self.co, self.q)[4]["ambiguous"])
        self.assertFalse(await local_history.collect(self.co, self.q))
        self.assertFalse(self.q["operation"])

    async def test_another_export_can_disprove_the_initial_mapping(self):
        await self.configure(
            ("log", "orderId=ORD-71 op=E42 attempt=A1"),
            ("log", "orderId=ORD-72 op=E44 attempt=A2"),
            ("log", "orderId=ORD-73 op=E45 attempt=A2"),
            ("log", "orderId=ORD-71 op=E43 attempt=A1"),
        )
        self.assertTrue(await local_history.collect(self.co, self.q))
        self.assertEqual(itinerary.facts(self.co, self.q)[4], {"ambiguous": True})
        self.assertFalse(await local_history.collect(self.co, self.q))

    async def test_no_access_to_other_history_sources_or_test_mode(self):
        await self.configure(("log", "orderId=ORD-71 op=E42 attempt=A1"))
        self.co.cfg["data_mode"] = "test"
        self.assertFalse(await local_history.collect(self.co, self.q))
        self.co.cfg["data_mode"] = "production"
        source = self.co.sources["attachment-1"]
        source["attachment"] = False
        self.assertFalse(await local_history.collect(self.co, self.q))
        source["attachment"] = True
        source["path"] = str(self.case.path / "other.log")
        self.assertFalse(await local_history.collect(self.co, self.q))
        self.assertFalse(self.co.evidence(self.q))

    async def test_quoted_identifier_beats_conflicting_hint_and_respects_budget(self):
        self.q.update(quote="Операция № 123 попытка A1", code_hints="operation=1230")
        await self.configure(
            (
                "txt",
                "op=123 attempt=A1 status=ok\nop=1230 attempt=A1 status=error\nop=123 attempt=A2 status=failed",
            ),
            ("txt", "op=123 attempt=A1 status=ok"),
        )
        self.co.cfg["checks_per_question"] = 1
        self.assertTrue(await local_history.collect(self.co, self.q))
        rows = self.co.evidence(self.q)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"]["query"], "operation=123 attempt=A1")
        self.assertEqual(json.loads(rows[0]["out"])["status"], "ok")
        self.assertFalse(await local_history.collect(self.co, self.q))
