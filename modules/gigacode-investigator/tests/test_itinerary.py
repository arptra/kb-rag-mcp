import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import itinerary


def facts(rows, quote="платёж № P-001"):
    data = [
        {
            "q": "Q1",
            "kind": "call",
            "result": True,
            "id": "E" + str(i),
            "intent": json.dumps(
                {"source": "ledger", "action": {"action": "call", "arguments": params}}
            ),
            "out": json.dumps(vals),
            "code": 0,
        }
        for i, (params, vals) in enumerate(rows)
    ]
    co = SimpleNamespace(
        c=SimpleNamespace(rows=lambda q: data, receipt=lambda row: row),
        history=lambda src, job: True,
        sources={"ledger": {}},
    )
    q = {"id": "Q1", "quote": quote, "operation": "", "attempt": ""}
    return itinerary.facts(co, q)


class Itinerary(unittest.TestCase):
    def test_numeric_amounts_dates_and_ambiguous_values(self):
        for case in (
            "Платёж 1000 рублей списан дважды",
            "платеж 10.01.2026 не пришел",
            "платёж на 1000",
            "платёж 1000.50 RUB",
            "платёж 10 000",
            "платёж № P-01, платеж P-02",
            "платёж 2026-01-02.",
        ):
            with self.subTest(case=case):
                self.assertNotIn("paymentid", itinerary.anchors({"quote": case}))
        self.assertEqual(itinerary.anchors({"quote": "договор № 00012"})["contractnumber"], "00012")
        self.assertEqual(itinerary.anchors({"quote": "paymentId=P1"})["paymentid"], "P1")

    def test_reject_request_echo_and_errors(self):
        record = {"paymentId": "P-001", "operationId": "WRONG-500"}
        for row in (
            {"request": "echo", **record},
            {"arguments": record},
            {"error": True, **record},
            {"rows": [], **record},
            {"row_count": 0, **record},
        ):
            self.assertFalse(facts([({}, row)])[4], row)
        self.assertFalse(facts([({"paymentId": "P-001"}, {"operationId": "WRONG-500"})])[4])

    def test_no_fan_out_through_contract_or_attempt(self):
        for extra in ({"contractId": "D-200"}, {"attemptId": "A7"}):
            result = facts(
                [({}, {"paymentId": "P-001", **extra}), ({}, {"operationId": "OTHER-345", **extra})]
            )
            self.assertFalse(result[4].get("operation"))
            self.assertNotIn("OTHER-345", str(result[0]))

    def test_bind_in_either_order_and_retract_on_ambiguity(self):
        rows = [
            ({}, {"traceId": "T-200", "operationId": "OP-345"}),
            ({}, {"paymentId": "P-001", "traceId": "T-200"}),
        ]
        for order in (rows, rows[::-1]):
            link = facts(order)[4]
            self.assertEqual(link["operation"], "OP-345")
            self.assertEqual(link["values"], ["P-001", "T-200", "OP-345"])
        rows.append(({}, {"traceId": "T-200", "operationId": "OP-346"}))
        self.assertEqual(facts(rows)[4], {"ambiguous": True})

    def test_contract_with_sibling_payment_is_not_unique(self):
        query = "По договору D-200 не пришёл платёж"
        rows = [
            ({}, {"contractNumber": "D-200", "paymentId": "P-001"}),
            ({}, {"paymentId": "P-001", "operationId": "A-101"}),
        ]
        self.assertEqual(facts(rows, query)[4]["operation"], "A-101")
        rows.append(({}, {"contractNumber": "D-200", "paymentId": "P-002"}))
        self.assertEqual(facts(rows, query)[4], {"ambiguous": True})
        self.assertEqual(facts(rows, query + " № P-001")[4]["operation"], "A-101")

    def test_local_schema_refs_and_cycles(self):
        schema = {
            "$defs": {
                "Row": {
                    "properties": {
                        "attemptId": {},
                        "operationId": {},
                        "rows": {"$ref": "#/$defs/Row"},
                    }
                }
            },
            "properties": {
                "data": {"anyOf": [{"type": "null"}, {"items": {"$ref": "#/$defs/Row"}}]}
            },
        }
        self.assertEqual(set(itinerary._properties(schema)), {"operation", "attempt"})

    def test_and_dependencies_and_cycles(self):
        def edge(name, inputs, out):
            return itinerary.Edge(
                "audit", name, tuple((i, "string") for i in inputs.split()), frozenset({out})
            )

        first = edge("get_payment", "orderid", "paymentid")
        second = edge("get_request", "orderid", "requestid")
        history = edge("get_audit", "paymentid requestid", "operation")
        cycle = edge("get_order", "operation", "orderid")
        tools = [first, second, history, cycle]
        paths, cut = itinerary.routes(tools, {"orderid"}, {"operation"})
        self.assertFalse(cut)
        self.assertTrue(paths)
        self.assertEqual(set(paths[0][2]), {first, second, history})
        self.assertEqual(paths[0][2][-1], history)
        self.assertFalse(itinerary.routes(tools, set(), {"operation"})[0])
        self.assertTrue(itinerary.routes(tools, {"orderid"}, {"operation"}, budget=1)[1])
        direct = edge("get_by_order", "orderid", "operation")
        paths.append((1, "operation", (direct,)))
        self.assertEqual(itinerary.mcts(paths, 256), itinerary.mcts(paths, 256))
        self.assertEqual(itinerary.mcts(paths, 256)[2][0], direct)

    def test_mcts_avoids_a_repeatedly_empty_source(self):
        bad = itinerary.Edge(
            "logs", "lookup_a", (("paymentId", "string"),), frozenset({"operation"})
        )
        good = itinerary.Edge("db", "lookup_b", bad.inputs, bad.outputs)
        paths = [(1, "operation", (tool,)) for tool in (bad, good)]
        records = [dict(source="logs", tool="lookup_a", yielded=False)] * 5
        self.assertEqual(itinerary.mcts(paths, 256, records)[2], (good,))

    def test_and_join_needs_a_unique_explicit_parent(self):
        rows = [
            ({}, {"orderId": "O-101", "paymentId": "P-01"}),
            ({}, {"orderId": "O-101", "requestId": "R-01"}),
        ]
        joined = {"orderid": "O-101", "paymentid": "P-01", "requestid": "R-01"}
        self.assertIn(joined, facts(rows, "Заказ O-101")[0])
        rows.append(({}, {"orderId": "O-101", "paymentId": "P-02"}))
        self.assertFalse(
            any("paymentid" in s and "requestid" in s for s in facts(rows, "Заказ O-101")[0])
        )
