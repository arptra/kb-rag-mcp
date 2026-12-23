"""Real GraphTools payload shapes and javac analysis of disposable Java checkouts."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipapp
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import branches, mcp_query, routing, solver, sources

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40


def tools(*names):
    return {
        "graph": {
            "kind": "mcp",
            "tools": {
                name: {
                    "schema": {
                        "properties": {
                            "service": {},
                            "evidence_ids": {},
                            "query": {},
                            "limit": {"maximum": 200},
                        }
                    }
                }
                for name in names
            },
        },
        "code": {"kind": "git", "version": SHA, "url": "ssh://bitbucket/credit/pay.git"},
    }


def dossier():
    return {
        "service": {"type": "Service", "service_id": "pay", "label": "Payments"},
        "business": {
            "operations": [{"type": "BusinessOperation", "id": "op", "label": "chargeLoan"}],
            "related_nodes": [
                {"type": "CodeSymbol", "id": "web", "label": "Web#handle"},
                {"type": "CodeSymbol", "id": "job", "label": "Job#handle"},
                {"type": "CodeSymbol", "id": "ledger", "label": "Ledger#post"},
                {"type": "Table", "id": "sql", "label": "loanPosting"},
                {"type": "Event", "id": "event", "label": "PaymentApplied"},
            ],
            "edges": [
                {
                    "type": "HANDLED_BY",
                    "source": "op",
                    "target": "web",
                    "confidence": "HIGH",
                    "evidence_ids": ["E1"],
                },
                {
                    "type": "CALLS",
                    "source": "web",
                    "target": "ledger",
                    "confidence": "HIGH",
                    "evidence_ids": ["E2"],
                },
                {
                    "type": "WRITES",
                    "source": "ledger",
                    "target": "sql",
                    "confidence": "HIGH",
                    "evidence_ids": ["E3"],
                },
                {
                    "type": "READS",
                    "source": "job",
                    "target": "sql",
                    "confidence": "LOW",
                    "evidence_ids": ["E4"],
                },
                {
                    "type": "PUBLISHES",
                    "source": "web",
                    "target": "event",
                    "confidence": "HIGH",
                    "evidence_ids": ["E5"],
                },
                {
                    "type": "CONSUMES",
                    "source": "job",
                    "target": "event",
                    "confidence": "HIGH",
                    "evidence_ids": ["E6"],
                },
                {
                    "type": "GUARDED_BY",
                    "source": "op",
                    "target": "job",
                    "status": "rejected",
                    "evidence_ids": ["E7"],
                },
            ],
            "evidence": [
                {
                    "id": f"E{i}",
                    "file": f"Part{i}.java",
                    "repository": "credit/pay",
                    "line": i * 10,
                    "snippet": "DO_NOT_COPY",
                    "commit": SHA,
                }
                for i in range(1, 8)
            ],
        },
    }


def graph_receipt(payload, question):
    return dict(
        id="E10",
        source="graph",
        owner="Q1",
        code=0,
        action=dict(action="call", tool="code_graph_service", arguments={"service": "pay"}),
        graph_hits=routing.graph_hits([payload], "code_graph_service", question),
    )


def route(catalog, receipts, query, **extra):
    return routing.next_step(
        catalog, catalog, receipts, dict(id="Q1", quote=query, **extra), "", fallback=False
    )


class TypedGraph(unittest.TestCase):
    def test_graph_changes_when_only_the_handler_or_commit_changes(self):
        obj = dossier()
        before = graph_receipt(obj, "chargeLoan")["graph_hits"]
        obj["business"]["edges"][0]["target"] = "job"
        obj["business"]["evidence"][0]["commit"] = "b" * 40
        after = graph_receipt(obj, "chargeLoan")["graph_hits"]
        self.assertNotEqual(before, after)
        linked = {h["link"]["type"]: h for h in after if "link" in h}
        self.assertEqual(
            set(linked), {"CALLS", "WRITES", "READS", "HANDLED_BY", "PUBLISHES", "CONSUMES"}
        )
        self.assertEqual(linked["HANDLED_BY"]["link"]["to"], "Job#handle")
        self.assertEqual(linked["HANDLED_BY"]["commit"], "b" * 40)
        self.assertEqual(linked["WRITES"]["link"]["target"], "sql")
        self.assertNotIn("DO_NOT_COPY", str(after))
        self.assertNotIn("Part7.java", str(after))

    def test_question_reranks_edges_and_links_to_concrete_read(self):
        obj = dossier()
        for question, file, kind in [
            ("chargeLoan", "Part1.java", "HANDLED_BY"),
            ("loanPosting", "Part3.java", "WRITES"),
        ]:
            raw = route(tools(), [graph_receipt(obj, question)], question)
            self.assertEqual((raw["action"], raw["source"], raw["path"]), ("read", "code", file))
            self.assertIn(kind, raw["artifact"])
            self.assertIn(SHA[:12], raw["artifact"])
            self.assertNotIn("revision", raw)

    def test_unverified_revision_cannot_select_an_arbitrary_historical_checkout(self):
        obj = dossier()
        historical = "b" * 40
        for item in obj["business"]["evidence"]:
            item["commit"] = historical
        evidence = [graph_receipt(obj, "chargeLoan")]
        self.assertNotIn("revision", route(tools(), evidence, "chargeLoan"))
        raw = route(tools(), evidence, "chargeLoan", active={"deployed": historical})
        self.assertEqual(raw["revision"], historical)
        raw = route(
            tools(),
            evidence,
            "chargeLoan",
            active={"deployed": historical, "disputed_fields": ["sha"]},
        )
        self.assertNotIn("revision", raw)

    def test_missing_edge_evidence_requests_explicit_resolution(self):
        obj = dossier()
        location = obj["business"].pop("evidence")[2]
        history = [graph_receipt(obj, "loanPosting")]
        catalog = tools("code_graph_evidence")
        raw = route(catalog, history, "loanPosting")
        self.assertEqual(raw["arguments"], {"evidence_ids": ["E3"]})
        self.assertIn("WRITES", raw["artifact"])
        evidence = routing.graph_hits([{"items": [location]}], "code_graph_evidence")
        history.append(
            dict(
                owner="Q1",
                source="graph",
                code=0,
                id="E11",
                action={k: raw[k] for k in ("action", "tool", "arguments")},
                graph_hits=evidence,
            )
        )
        read = route(catalog, history, "loanPosting")
        self.assertIn("WRITES", read["artifact"])
        self.assertEqual(read["path"], "Part3.java")
        history[-1]["source"] = "other"
        self.assertNotIn("link", list(routing._linked_graph(history, {"loanposting"}))[-1][1])

    def test_graph_context_stays_local_and_output_schema_survives_discovery(self):
        output = {"properties": {"attemptId": {"type": "string"}}}
        tool = {
            "name": "code_graph_service",
            "annotations": {"readOnlyHint": True},
            "inputSchema": {"properties": {"service": {}}},
            "outputSchema": output,
        }
        seen = []

        def fake(cfg, env, cwd, timeout, operation):
            request = operation([tool])
            if request is not None:
                seen.append(request)
                return {"structuredContent": dossier()}

        with (
            tempfile.TemporaryDirectory() as work,
            patch.dict(sys.modules, {"mcp": None}),
            patch.object(mcp_query, "exchange", fake),
        ):
            settings = Path(work) / "profile.json"
            settings.write_text(json.dumps({"mcpServers": {"graph": {}}}))
            source = dict(settings=str(settings), server="graph", _graph_query="loanPosting")
            catalog = mcp_query.run(dict(source=source, action={"action": "discover"}, timeout=2))
            self.assertEqual(catalog["tools"][tool["name"]]["outputSchema"], output)
            job = dict(action="call", tool=tool["name"], arguments={"service": "pay"})
            result = mcp_query.run(dict(source=source, action=job, timeout=2))
            self.assertEqual(seen, [dict(name=tool["name"], arguments={"service": "pay"})])
            self.assertEqual(result["graph_hits"][0]["link"]["type"], "WRITES")

    def test_search_asks_for_larger_page_only_when_advertised(self):
        raw = route(tools("code_graph_search"), [], "chargeLoan")
        self.assertEqual(raw["arguments"], {"query": "chargeLoan", "limit": 200})


def has_jdk():
    if not shutil.which("javac") or not shutil.which("java"):
        return False
    output = subprocess.run(["javac", "-version"], capture_output=True, text=True, timeout=10)
    version = re.search(r"javac (\d+)", output.stdout + output.stderr)
    return bool(version and int(version[1]) >= 17)


class Java(unittest.TestCase):
    def setUp(self):
        index = patch.dict(os.environ, INVESTIGATE_JAVA_INDEX="1")
        index.start()
        self.addCleanup(index.stop)
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.base = Path(work.name)
        self.handler = self.base / "Handler.java"
        self.handler.write_text("""package bank;
import java.math.BigDecimal;
class Handler {
 void charge(boolean enabled, BigDecimal amount, BigDecimal limit, Ledger ledger, int attempt) {
    if (enabled &&
        (amount.compareTo(limit) > 0 || attempt >= 3)) {
      ledger.post(amount);
    }
    if (unsupported() && attempt > 2) throw new Error();
    // if (attempt > 45) {
 }
 boolean unsupported() { return false; }
}
""")
        (self.base / "Ledger.java").write_text("""package bank;
interface Ledger {
 void post(long v);
 void post(java.math.BigDecimal v);
}""")
        (self.base / "Service.java").write_text("""package bank;
class Service implements Ledger {
 public void post(long v) {}
 public void post(java.math.BigDecimal v) {}
}""")
        self.job = dict(action="read", path="Handler.java", line=1, revision=SHA)

    def read(self):
        return dict(
            sources.file_action(self.base, self.job, SHA, 10),
            source="code",
            git=True,
            id="R1",
            owner="Q1",
            action=self.job,
        )

    @unittest.skipUnless(has_jdk(), "optional JDK 17+")
    def test_overload_and_mutation_keep_the_other_clauses(self):
        row = self.read()
        self.assertTrue(row["java_status"].startswith("javac: ok"), row)
        links = row["java_links"]
        self.assertTrue(
            any(x["signature"] == "bank.Service#post(java.math.BigDecimal)" for x in links)
        )
        self.assertNotIn("post(long)", str(links))
        target = route(tools(), [row], "ledger.post")
        self.assertEqual(
            (target["path"], target["line"], target["revision"]), ("Service.java", 1, SHA)
        )
        self.assertIn("OVERRIDES", target["artifact"])
        (guard,) = branches.mine([row], "Q1")
        self.assertEqual(guard["line"], 5)
        self.assertEqual(guard["boundaries"], 2)
        spec = {
            "domains": {"sum": [99, 100, 101], "limit": [100]},
            "branch": {"id": guard["id"], "then": "deny", "else": "ok", "bind": {"amount": "sum"}},
        }
        branches.apply(spec, [guard])
        solver.validate(spec)
        values = {"sum": 100, "limit": 100, "attempt": 2, "enabled": True}
        self.assertEqual(
            solver.predictions(spec, values),
            {"observed_branch": "ok", "rival_branch": "deny", "rival_branch_2": "ok"},
        )
        self.assertEqual(
            set(solver.predictions(spec, dict(values, enabled=False)).values()), {"ok"}
        )
        self.assertIsNotNone(solver.solve(spec))
        # A truncated second line cannot authorize this branch.
        self.assertEqual(branches.mine([dict(row, out="Handler.java:5: if (enabled &&")], "Q1"), [])

    @unittest.skipUnless(has_jdk(), "optional JDK 17+")
    def test_incomplete_classpath_does_not_invent_an_overload(self):
        self.handler.write_text(
            self.handler.read_text().replace("ledger.post(amount)", "ledger.post(missing)")
        )
        row = self.read()
        self.assertIn("partial", row["java_status"])
        self.assertFalse(any("#post(" in x["signature"] for x in row["java_links"]))

    def test_opt_out_preserves_lexical_navigation(self):
        with patch.dict(os.environ, INVESTIGATE_JAVA_INDEX="0"):
            row = self.read()
        self.assertIn("fallback", row["java_status"])
        target = route(tools(), [row], "ledger.post")
        self.assertEqual(target["action"], "search")
        self.assertEqual(target["query"], "ledger.post")

    @unittest.skipUnless(has_jdk(), "optional JDK 17+")
    def test_analyzer_is_a_zipapp_resource(self):
        app = self.base / "offline.pyz"
        zipapp.create_archive(ROOT / "app", app, filter=lambda p: "__pycache__" not in p.parts)
        code = (
            "import sys, json; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
            "from investigator.sources import file_action; "
            "print(json.dumps(file_action(Path.cwd(),json.loads(sys.argv[2]),'a'*40,10)))"
        )
        result = subprocess.run(
            [sys.executable, "-I", "-c", code, str(app), json.dumps(self.job)],
            cwd=self.base,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        self.assertIn("javac: ok", json.loads(result.stdout)["java_status"])
