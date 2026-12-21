import asyncio
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator.engine import Coordinator
from investigator.routing import graph_hits, next_step


class Routing(unittest.TestCase):
    def test_symbol_from_feedback_is_searched_before_unrelated_graph_hits(self):
        tools = {
            "code_graph_search": {
                "schema": {"properties": {"query": {"type": "string"}}, "required": ["query"]}
            }
        }
        call = next_step(
            {"g": {"tools": tools}},
            {"g": {"kind": "mcp"}},
            [],
            {"id": "Q1", "quote": "ORD-1943", "hints": ["Проверь PaymentHandler"]},
            "платёж",
            fallback=False,
        )
        self.assertEqual(call["arguments"], {"query": "PaymentHandler"})
        self.assertEqual(call["tool"], "code_graph_search")

    def test_no_checkout_from_free_text_or_ambiguous_metadata(self):
        self.assertFalse(graph_hits([{"text": "git@host:test/payments.git"}], "code_graph_search"))
        self.assertFalse(
            graph_hits([{"repository": "payments", "file": "../x.java", "line": 5}], "get_file")
        )
        hits = graph_hits(
            [
                {
                    "results": [
                        {
                            "type": "Service",
                            "metadata": {"repository": "payments"},
                            "service_id": "pay",
                        }
                    ]
                }
            ],
            "code_graph_search",
        )
        sources = {
            name: {"kind": "git", "url": f"git@host:{name}/payments.git"} for name in ("one", "two")
        }
        e = dict(
            owner="*",
            action={"action": "call", "tool": "code_graph_search"},
            code=0,
            source="graph",
            graph_hits=hits,
        )
        self.assertIsNone(
            next_step(
                {"graph": {}, **sources},
                sources,
                [e],
                {"id": "Q1", "quote": "fail"},
                "fail",
                fallback=True,
            )
        )

    def test_read_navigation_is_not_a_prediction(self):
        co = Coordinator.__new__(Coordinator)
        co.sources = co.catalog = {"s": {"kind": "git", "version": "a" * 40}}
        self.assertEqual(
            co.normalize({"action": "read", "source": "s", "path": "Src.java"})[2:4], ([], [])
        )
        with self.assertRaises(ValueError):
            co.normalize(
                {"action": "read", "source": "s", "path": "Src.java", "predictions": ["yes", "no"]}
            )


class Specialists(unittest.IsolatedAsyncioTestCase):
    async def test_slow_role_does_not_hold_back_fast_check(self):
        co = Coordinator.__new__(Coordinator)
        co.legacy = False
        co.cfg = {"speculation": False}
        co.context = lambda q: {
            "catalog": {"graph": {"kind": "graph_http"}, "kb": {"kind": "files"}}
        }
        co.pin = lambda q, reply: None
        checked = asyncio.Event()

        async def model(qid, role, tag, payload):
            if role == "graph":
                await asyncio.wait_for(checked.wait(), 1)
            return {"code": 0, "out": json.dumps({"checks": [{"source": "kb"}]})}

        async def checks(q, reply):
            if reply["checks"]:
                checked.set()
                return True
            return False

        co.model = model
        co.checks = checks
        self.assertTrue(await co.specialists({"id": "Q1", "goal": "rule", "round": 0}))
