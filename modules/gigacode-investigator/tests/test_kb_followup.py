"""Navigation candidates cannot substitute for complete, version-consistent sources."""

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import kb_route


def spec(required, *optional):
    return {
        "schema": {
            "required": required,
            "properties": {k: {"type": "string"} for k in [*required, *optional]},
        },
        "annotations": {"readOnlyHint": True},
    }


class Followup(unittest.TestCase):
    def setUp(self):
        self.rows = []
        self.tools = {
            "kb_system_graph": spec(["feature"], "start_service"),
            "kb_search_index": spec(["query", "index_id"]),
            "kb_get_document": spec([], "document_id", "page_id", "index_id"),
            "kb_get_chunk": spec(["chunk_id"], "index_id"),
        }
        self.co = SimpleNamespace(
            sources={"kb": {"kind": "mcp", "server": "corp-kb"}},
            catalog={"kb": {"tools": self.tools}},
            production=False,
            c=SimpleNamespace(questions=lambda: [1]),
            evidence=lambda q: self.rows,
            permitted=lambda name, job: True,
        )
        self.q = {
            "id": "Q1",
            "quote": "Как формируется сумма погашения кредита?",
            "plsql_only": True,
        }

    def add(self, tool, payload, code=0, **args):
        if tool != "kb_system_graph":
            args.setdefault("index_id", "lending")
        row = dict(
            id=f"E{len(self.rows) + 1}",
            owner="Q1",
            source="kb",
            action=dict(action="call", tool=tool, arguments=args),
            code=code,
            error=payload if code else "",
            out=json.dumps(payload),
            kb_refs=kb_route.references(tool, [payload]),
        )
        self.rows.append(row)

    def candidates(self):
        return [
            (r["tool"], r["arguments"])
            for r in kb_route.candidates(self.co, self.q, "kb", self.tools, self.rows)
        ]

    def test_follow_two_ranked_graph_candidates_without_trusting_catalogue_as_routes(self):
        self.add(
            "kb_system_graph",
            "Unknown service: lns.app",
            code=1,
            feature="погашение",
            start_service="lns.app",
        )
        self.add(
            "kb_system_graph",
            dict(
                status="needs_service",
                candidate_services=[
                    {"id": "inventory"},
                    {"id": "credit-origination", "name": "Loan"},
                    {
                        "id": "loan-repayment",
                        "name": "Погашение кредита",
                        "index_route": {"index_id": "fake"},
                    },
                ],
            ),
            feature="погашение",
        )
        jobs = self.candidates()
        self.assertEqual(
            [params["start_service"] for _, params in jobs],
            ["loan-repayment", "credit-origination"],
        )
        self.assertTrue(
            all(t == "kb_system_graph" and a["feature"] == "погашение" for t, a in jobs)
        )
        self.add(
            "kb_system_graph",
            dict(status="ready", services=[dict(role="root", index_route={"index_id": "real"})]),
            **jobs[0][1],
        )
        self.assertIn("real", str(self.candidates()))
        self.assertNotIn("fake", str(self.candidates()))
        kb_route.collect_symbols(self.co, self.q)
        self.assertIn("loan-repayment", str(self.q["graph_candidates"]))

    def test_acl_and_opaque_candidates_are_not_crossed(self):
        self.add(
            "kb_system_graph",
            dict(status="needs_service", candidate_services=[{"id": "loan"}, {"id": "credit"}]),
            feature="погашение",
        )
        self.add(
            "kb_system_graph", "403 Forbidden", code=1, feature="погашение", start_service="loan"
        )
        self.assertEqual(self.candidates(), [])

    def document(self, **extra):
        self.add(
            "kb_get_document",
            dict(
                document_id="rule",
                source_version="r2",
                truncated=True,
                content="Сумму рассчитывает обработчик DISTR_DEBT_DOG.",
                **extra,
            ),
            document_id="rule",
        )

    def test_exception_requires_second_chunk_and_matching_revision(self):
        self.document(chunk_ids=["intro", "exceptions"], chunk_count=2)
        self.assertEqual(
            {a["chunk_id"] for t, a in self.candidates() if t == "kb_get_chunk"},
            {"intro", "exceptions"},
        )
        kb_route.collect_symbols(self.co, self.q)
        self.assertTrue(self.q.get("document_gaps"))
        self.add(
            "kb_get_chunk",
            dict(
                document_id="rule",
                chunk_id="intro",
                text="Условия",
                truncated=False,
                source_version="r2",
            ),
            chunk_id="intro",
        )
        self.add(
            "kb_get_chunk",
            dict(
                document_id="rule",
                chunk_id="exceptions",
                text="Исключение. Сумму возвращает LIB_DEBT.Calc_Debets.",
                truncated=False,
                source_version="r2",
            ),
            chunk_id="exceptions",
        )
        kb_route.collect_symbols(self.co, self.q)
        self.assertCountEqual(
            self.q.get("required_symbols", []), ["DISTR_DEBT_DOG", "LIB_DEBT.Calc_Debets"]
        )
        self.assertFalse(kb_route.gap(self.q))
        self.assertIn("r2", "\n".join(kb_route.narrative(self.q)))
        self.rows[-1]["out"] = self.rows[-1]["out"].replace("r2", "r1")
        kb_route.collect_symbols(self.co, self.q)
        self.assertTrue(kb_route.gap(self.q))

    def test_unknown_chunk_inventory_targeted_search_same_index(self):
        self.document()
        jobs = self.candidates()
        self.assertTrue(jobs)
        tool, args = jobs[0]
        self.assertEqual(tool, "kb_search_index")
        self.assertEqual(args["index_id"], "lending")
        self.assertIn("DISTR_DEBT_DOG", args["query"])
        self.add(
            tool,
            dict(
                index_id="lending",
                results=[dict(document_id="rule", chunk_id="tail", heading_path="Исключения")],
            ),
            **args,
        )
        self.assertEqual(
            self.candidates()[0], ("kb_get_chunk", dict(index_id="lending", chunk_id="tail"))
        )
        self.add(
            "kb_get_chunk",
            dict(
                document_id="rule",
                chunk_id="tail",
                text="Другой обработчик LIB_DEBT.Calc_Debets",
                truncated=False,
            ),
            chunk_id="tail",
        )
        kb_route.collect_symbols(self.co, self.q)
        self.assertTrue(kb_route.gap(self.q))
        self.assertFalse(self.candidates())

    def test_only_explicit_typed_links_and_no_wrong_index(self):
        self.document(
            related_documents=[
                {"document_id": "exception"},
                {"document_id": "deny", "index_id": "other"},
            ],
            next_cursor="never",
            url="https://example.invalid/",
        )
        jobs = self.candidates()
        self.assertIn(
            ("kb_get_document", {"document_id": "exception", "index_id": "lending"}), jobs
        )
        self.assertNotRegex(str(jobs), "deny|never|invalid")

    def test_partial_generic_doc_without_code_still_blocks(self):
        self.q.pop("plsql_only")
        self.add(
            "kb_get_document",
            dict(document_id="rule", content="Только начало", truncated=True),
            document_id="rule",
        )
        kb_route.collect_symbols(self.co, self.q)
        self.assertTrue(self.q.get("document_gaps"))

    def test_known_hint_promoted_to_required_only_once(self):
        self.q["source_symbols"] = ["DISTR_DEBT_DOG"]
        self.document()
        self.assertTrue(kb_route.collect_symbols(self.co, self.q))
        self.assertEqual(self.q["required_symbols"], ["DISTR_DEBT_DOG"])
        self.assertFalse(kb_route.collect_symbols(self.co, self.q))

    def test_tool_description_is_not_a_document_or_graph_answer(self):
        for tool in ("kb_system_graph", "kb_get_document"):
            self.rows.append(
                dict(
                    id=tool,
                    owner="Q1",
                    source="kb",
                    action=dict(action="describe", tool=tool),
                    code=0,
                    out="description",
                )
            )
        self.assertFalse(self.candidates())
        kb_route.collect_symbols(self.co, self.q)
        self.assertFalse(kb_route.gap(self.q))

    def test_flags_and_tables_are_hints_only(self):
        self.add(
            "kb_get_document",
            dict(
                document_id="rule",
                content="Сумму хранит таблица AMOUNT_TABLE и флаг IS_PAID. "
                "Альтернатива DISTR_DEBT_DOG.",
                truncated=False,
            ),
            document_id="rule",
        )
        kb_route.collect_symbols(self.co, self.q)
        self.assertEqual(self.q["required_symbols"], ["DISTR_DEBT_DOG"])
        self.assertIn("версия документа не указана", " ".join(kb_route.narrative(self.q)))

    def test_count_without_explicit_complete_and_current_version_is_insufficient(self):
        self.document(chunk_ids=["one"], chunk_count=1)
        self.add(
            "kb_get_chunk",
            dict(document_id="rule", chunk_id="one", text="Условие", source_version="r2"),
            chunk_id="one",
        )
        kb_route.collect_symbols(self.co, self.q)
        self.assertTrue(kb_route.gap(self.q))
