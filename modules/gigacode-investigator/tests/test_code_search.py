"""Rank real source files, trace methods and retain alternatives across graph branches."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator.routing import graph_hits, next_step
from investigator.sources import file_action


def event(action, source="git", text="", owner="Q1", code=0, hits=()):
    return dict(
        owner=owner,
        source=source,
        code=code,
        git=source == "git",
        action=action,
        graph_hits=hits,
        out=text,
        id="E10",
    )


def call(name, **kwargs):
    return dict(action="call", tool="code_graph_" + name, arguments=kwargs)


def tool(*fields):
    return dict(schema=dict(properties=dict.fromkeys(fields, {}), required=list(fields)))


class CodeSearch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sha = "a" * 40
        self.catalog = {"git": {"kind": "git", "url": str(self.root), "version": self.sha}}
        self.owner = "src/main/java/ru/bank/PaymentHandler.java"
        self.ledger = "src/main/java/ru/bank/DebitLedger.java"
        self.write(
            self.owner,
            "package ru.bank;\nclass PaymentHandler {\n"
            "    void applyDebit(Request req) {\n        debitLedger.postDebit(req);\n    }\n}\n",
        )
        self.write(
            self.ledger,
            "package ru.bank;\nclass DebitLedger {\n"
            "    void postDebit(Request req) {\n        verify(req); // двойное списание\n    }\n}\n",
        )
        self.write(
            "src/test/java/PaymentHandlerTest.java",
            "void applyDebit() { paymentHandler.applyDebit(fake); }",
        )
        self.write(
            "other/References.java",
            "// ru.bank.PaymentHandler.applyDebit\n" + "// applyDebit\n" * 1000,
        )
        self.write("secrets.java", "void applyDebit() { }")

    def write(self, path, text):
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def run_job(self, **job):
        return file_action(self.root, job, self.sha, 5)["out"]

    def test_rank_qualified_declaration_and_russian_inflections(self):
        text = self.run_job(action="search", query="ru.bank.PaymentHandler.applyDebit")
        self.assertTrue(text.startswith(self.owner + ":3: "), text)
        self.assertNotIn("secrets.java", text)
        self.assertLessEqual(text.count("References.java:"), 6)
        self.assertIn("двойное списание", self.run_job(action="search", query="двойного списания"))
        callee = self.run_job(action="search", query="debitLedger.postDebit")
        self.assertTrue(callee.startswith(self.ledger + ":3: "), callee)
        self.assertIn("applyDebit", self.run_job(action="search", query="applyDeb"))

    def test_literal_lookup_and_fixed_read_window(self):
        self.write("events.log", "op=E42 attempt=A7 state=sent\nop=E41 attempt=A8 state=sent")
        self.assertEqual(self.run_job(action="lookup", query="E42 A8"), "")
        rows = self.run_job(action="read", path="other/References.java", line=24).splitlines()
        self.assertEqual(len(rows), 40)
        self.assertTrue(rows[0].startswith("other/References.java:24: "))
        with self.assertRaises(ValueError):
            self.run_job(action="read", path="../file.java", line=1)

    def test_follow_callee_then_caller_on_exact_revision_without_cycles(self):
        routes = ((self.owner, self.ledger, False), (self.ledger, self.owner, True))
        for path, expected, fallback in routes:
            with self.subTest(path=path):
                start = dict(action="read", path=path, line=1, revision="c" * 40)
                seen = [event(start, text=self.run_job(**start))]
                q = dict(id="Q1", quote="Debit")

                def step():
                    return next_step(
                        self.catalog, self.catalog, seen, q, "Debit", fallback=fallback
                    )

                for action in ("search", "read"):
                    raw = step()
                    self.assertEqual(raw["action"], action)
                    self.assertEqual(raw["revision"], start["revision"])
                    self.assertIn("E10", raw.pop("artifact"))
                    self.assertEqual(raw.pop("source"), "git")
                    seen.append(event(raw, text=self.run_job(**raw)))
                self.assertEqual(raw["path"], expected)
                if not fallback:
                    self.assertIsNone(step())


class GraphRanking(unittest.TestCase):
    def test_best_relevant_service_beyond_first_page_and_cycle_guard(self):
        query = "DebitReversal"
        many = [dict(type="Service", service_id=f"svc{n}", label="Reports") for n in range(250)]
        many.append(dict(type="BusinessOperation", service_id="debit", label=query))
        hits = graph_hits([{"results": many}], "code_graph_search", query=query)
        self.assertEqual(hits[0]["service"], "debit")
        catalog = {"g": {"tools": {"code_graph_service": tool("service")}}}
        seen = [event(call("search", query=query), "g", hits=hits, owner="*")]

        def step():
            return next_step(catalog, {}, seen, dict(id="Q1", quote=query), query, fallback=False)

        first = step()
        self.assertEqual(first["arguments"], {"service": "debit"})
        seen.append(event(call("service", service="debit"), "g", text="empty"))
        self.assertNotEqual(step()["arguments"], first["arguments"])

    def test_nested_dossier_rejected_link_incoming_path_and_shortest_route(self):
        names = ("root", "via", "target", "rejected", "outside", "upstream")
        nodes = [dict(id=s, service_id=s, type="Service", label=s) for s in names]
        nodes[-2]["type"] = "ExternalSystem"

        def edge(src, dst, confidence="HIGH", status="confirmed"):
            return dict(
                source=src, target=dst, type="DEPENDS_ON", confidence=confidence, status=status
            )

        edges = [
            edge("root", "target", "LOW"),
            edge("root", "via"),
            edge("via", "target"),
            edge("root", "rejected", status="rejected"),
            edge("root", "outside"),
            edge("upstream", "root"),
        ]
        business = dict(
            operations=[dict(type="BusinessOperation", label="DebitReversal", service_id="root")],
            evidence=[
                dict(file="src/DebitReversal.java", repository="debit", line=76, snippet="HIDDEN")
            ],
        )
        dependencies = dict(root=nodes[0], nodes=nodes, edges=edges)
        dossier = dict(service=nodes[0], dependencies=dependencies, business=business)
        hits = graph_hits([dossier], "code_graph_service", query="DebitReversal")
        self.assertNotIn("HIDDEN", str(hits))
        self.assertTrue(any(h.get("file") == "src/DebitReversal.java" for h in hits))
        rows = {h["service"]: h for h in hits}
        self.assertEqual(rows["target"]["cost"], 4)
        self.assertEqual(rows["upstream"]["via"], "incoming")
        self.assertNotIn("rejected", rows)
        self.assertNotIn("outside", rows)

    def test_service_name_or_unrelated_dependency_does_not_authorize_clone(self):
        sources = {"git": {"kind": "git", "url": "ssh://git@host/team/pay.git"}}
        for h in [
            dict(service="pay", repository="", label="pay"),
            dict(service="other", repository="pay", label="pay", cost=3),
        ]:
            seen = [event(call("search", query="pay"), "g", hits=[h], owner="*")]
            q = dict(id="Q1", quote="pay")
            self.assertIsNone(next_step(sources, sources, seen, q, "pay", fallback=False))

    def test_no_traversal_of_untrusted_file_or_edge(self):
        evidence = [
            dict(file="../Consumer.java", line=17, repository="billing", snippet="NO"),
            dict(file="/tmp/Consumer.java", line=17, repository="billing", snippet="NO"),
            dict(file="code/Consumer.java", line=17, repository="billing", snippet="NO"),
        ]
        service = dict(type="Service", service_id="A")
        dossier = dict(service=service, evidence=evidence)
        hits = graph_hits([dossier], "code_graph_service", query="handleRefund")
        self.assertEqual([h["file"] for h in hits if h.get("file")], ["code/Consumer.java"])
        self.assertNotIn("NO", str(hits))

    def test_same_slug_different_project_is_ambiguous(self):
        repos = {
            p: {"kind": "git", "url": f"ssh://git@host/{p}/pay.git"} for p in ("apple", "berry")
        }

        def next_repo(repo):
            hit = dict(
                service="payment", repository=repo, label="pay", file="src/Payment.java", line=17
            )
            seen = [event(call("search", query="pay"), "g", hits=[hit], owner="*")]
            return next_step(repos, repos, seen, dict(id="Q1", quote="pay"), "pay", fallback=False)

        self.assertIsNone(next_repo("pay"))
        self.assertEqual(next_repo("berry/pay")["source"], "berry")
