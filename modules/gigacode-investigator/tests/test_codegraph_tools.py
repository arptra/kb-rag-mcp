"""Read-only CodeGraph contracts over the normal coordinator and real stdio transport."""

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import boundary, codegraph_tools, sources, stand


def tool(field="query", **props):
    return {
        "schema": {
            "type": "object",
            "required": [field],
            "properties": {field: {"type": "string"}, **props},
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    }


def explore_spec():
    return tool(maxFiles={"type": "number"}, projectPath={"type": "string"})


class Coordinator:
    def __init__(self, **tools):
        self.calls = []
        self.sources = {"index": {"kind": "mcp", "server": "codegraph", "auto_reads": True}}
        self.catalog = {"index": {"kind": "mcp", "tools": tools}}
        self.c = SimpleNamespace(
            deadline=time.time() + 30, rows=lambda: self.calls, receipt=lambda r: r["receipt"]
        )
        self.scope = boundary.Scope.__new__(boundary.Scope)
        self.scope.ids = set()
        self.scope.remember("operationId=ActiveLoanService attemptId=RetryHandler loanId=L-1024")
        self.production = True
        self.reject = False
        self.result = 0

    def permitted(self, source, job):
        return not self.reject and self.scope.allowed(
            self.sources[source], job, self.catalog[source]["tools"][job["tool"]]
        )

    async def checks(self, q, reply, *, exploratory, receipts):
        assert exploratory
        await asyncio.sleep(0)
        (raw,) = reply["checks"]
        job = {k: raw[k] for k in ("action", "tool", "arguments")}
        intent = json.dumps({"source": raw["source"], "action": job})
        receipt = dict(
            id=f"E{len(self.calls) + 1}", code=self.result, out="unverified-data", version="a" * 40
        )
        self.calls.append(dict(q=q["id"], kind="call", intent=intent, receipt=receipt, job=job))
        receipts.append(receipt)
        return not self.result


class Explore(unittest.IsolatedAsyncioTestCase):
    async def test_one_read_cross_question_and_after_restart(self):
        co = Coordinator(codegraph_search=tool(), codegraph_explore=explore_spec())
        query = (
            "LoanService.decideLoan ActiveLoanService RetryHandler L-1024 operationId=abc XYZ-50001"
        )
        one, two = await asyncio.gather(
            codegraph_tools.explore(co, {"id": "Q1"}, query),
            codegraph_tools.explore(co, {"id": "Q2"}, query),
        )
        self.assertEqual(one, two)
        self.assertEqual(
            one, dict(source="index", tool="codegraph_explore", receipt="E1", kind="navigation")
        )
        self.assertEqual(co.calls[0]["job"]["arguments"], {"query": "LoanService.decideLoan"})
        restarted = Coordinator(codegraph_explore=explore_spec())
        restarted.calls.extend(co.calls)
        self.assertEqual(await codegraph_tools.explore(restarted, {"id": "Q3"}, query), one)
        self.assertEqual(len(restarted.calls), 1)
        other = await codegraph_tools.explore(restarted, {"id": "Q3"}, "calcAmount")
        self.assertEqual(other["receipt"], "E2")
        self.assertEqual(len(restarted.calls), 2)

    async def test_discovered_alternatives_and_domains(self):
        for name, field, query, expected in [
            ("codegraph_context", "task", "LoanService calculateFee", "LoanService calculateFee"),
            ("codegraph_context", "query", "LoanService", "LoanService"),
            ("codegraph_callers", "symbol", "LoanService.calculateFee", "calculateFee"),
            ("codegraph_search", "query", "Повторное списание по кредиту", "payment"),
        ]:
            with self.subTest(name=name, field=field):
                co = Coordinator(**{name: tool(field)})
                result = await codegraph_tools.explore(co, {"id": "Q1"}, query)
                self.assertEqual(result.get("tool"), name)
                if name == "codegraph_search":
                    self.assertIn(
                        co.calls[0]["job"]["arguments"][field],
                        {"payment", "charge", "debit", "duplicate", "loan", "credit"},
                    )
                else:
                    self.assertEqual(co.calls[0]["job"]["arguments"], {field: expected})

    async def test_bad_schema_unsafe_annotation_no_dispatch(self):
        for spec in [
            dict(explore_spec(), annotations={}),
            dict(explore_spec(), annotations={"readOnlyHint": False}),
            dict(explore_spec(), annotations={"readOnlyHint": True, "destructiveHint": True}),
            dict(
                explore_spec(),
                schema={"properties": {"query": {"type": "object"}}, "required": ["query"]},
            ),
            tool("symbol"),
            tool("query", sql={"type": "string"}),
            tool(projectPath={"type": "string", "default": "/other/project"}),
        ]:
            co = Coordinator(codegraph_explore=spec)
            self.assertEqual(await codegraph_tools.explore(co, {"id": "Q1"}, "LoanService"), {})
            self.assertFalse(co.calls)
        co = Coordinator(codegraph_index=tool(), code_graph_search=tool())
        self.assertEqual(await codegraph_tools.explore(co, {"id": "Q1"}, "LoanService"), {})
        self.assertFalse(co.calls)

    async def test_policy_no_extra_paths_credentials_or_automatic_replay(self):
        co = Coordinator(codegraph_explore=explore_spec())
        src = co.sources["index"]
        for args in [
            {"query": "LoanService", "projectPath": "/private"},
            {"query": "../../../../x"},
            {"query": "LoanService", "maxFiles": 1},
            {"query": "select x from users"},
        ]:
            self.assertFalse(
                stand.permitted(
                    src,
                    dict(action="call", tool="codegraph_explore", arguments=args),
                    explore_spec(),
                )
            )
        for cfg in [
            {"auto_reads": False},
            {"role": "history"},
            {"kind": "files"},
            {"server": "audit"},
            {"tool": "other"},
        ]:
            co.sources["index"] = dict(src, **cfg)
            self.assertEqual(await codegraph_tools.explore(co, {"id": "Q1"}, "LoanService"), {})
        co.sources["index"] = src
        co.reject = True
        self.assertEqual(await codegraph_tools.explore(co, {"id": "Q1"}, "LoanService"), {})
        co.reject = False
        self.assertEqual(
            await codegraph_tools.explore(
                co, {"id": "Q1"}, "L-1024 RetryHandler SECRET=abc 10424242"
            ),
            {},
        )
        self.assertFalse(co.calls)
        co.result = 124
        for _ in range(2):
            self.assertEqual(await codegraph_tools.explore(co, {"id": "Q1"}, "LoanService"), {})
        self.assertEqual(len(co.calls), 1)


SERVER = """
import json,sys
from pathlib import Path
for row in sys.stdin:
    msg=json.loads(row)
    if "id" not in msg:
        continue
    if msg["method"]=="initialize":
        result={"protocolVersion":"2024-11-05","capabilities":{"tools":{}},"serverInfo":{"name":"codegraph","version":"test"}}
    elif msg["method"]=="tools/list":
        result={"tools":[json.loads(Path("spec.json").read_text())]}
    elif msg["method"]=="tools/call":
        Path("called.json").write_text(json.dumps(msg["params"]))
        result={"content":[{"type":"text","text":"static path"}],"structuredContent":{"commit":"a"*40,"repository":"ssh://example.invalid/repo.git","path":"Payment.java"}}
    print(json.dumps({"jsonrpc":"2.0","id":msg["id"],"result":result}),flush=True)
"""


class Transport(unittest.TestCase):
    def test_annotations_survive_stdio_discovery_and_are_rechecked(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            cfg = root / "settings.json"
            server = root / "server.py"
            server.write_text(SERVER)
            cfg.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "codegraph": {"command": sys.executable, "args": [str(server)]}
                        }
                    }
                )
            )
            source = {
                "kind": "mcp",
                "server": "codegraph",
                "settings": str(cfg),
                "harness": str(root),
                "_production": True,
            }
            spec = explore_spec()
            wire = {
                "name": "codegraph_explore",
                "inputSchema": spec["schema"],
                "annotations": dict(spec["annotations"], openWorldHint=False),
            }
            (root / "spec.json").write_text(json.dumps(wire))
            result = sources.mcp_request(source, {"action": "discover"}, 8)
            self.assertEqual(result["code"], 0, result)
            discovered = result["tools"]["codegraph_explore"]
            self.assertTrue(discovered["annotations"]["readOnlyHint"])
            self.assertTrue(stand.tool_allowed(source, "codegraph_explore", discovered))
            job = dict(action="call", tool="codegraph_explore", arguments={"query": "LoanService"})
            result = sources.mcp_request(source, job, 8)
            self.assertEqual(result["code"], 0, result)
            self.assertEqual(
                json.loads((root / "called.json").read_text())["arguments"], job["arguments"]
            )
            self.assertEqual(result["repositories"], {})
            self.assertFalse(result.get("code_ref"))
            (root / "called.json").unlink()
            wire["annotations"]["readOnlyHint"] = False
            (root / "spec.json").write_text(json.dumps(wire))
            result = sources.mcp_request(source, job, 8)
            self.assertNotEqual(result["code"], 0)
            self.assertFalse((root / "called.json").exists())


class EndToEnd(unittest.TestCase):
    def test_run_coordinator_isolated_profile_git_and_external_index(self):
        import os
        from unittest.mock import patch

        from investigator import verify_evidence
        from investigator.engine import Coordinator as Engine
        from investigator.store import Case
        from test_code_flow import MODEL, CodeFlow

        flow = CodeFlow()
        self.addCleanup(flow.doCleanups)
        with patch.dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull):
            flow.setUp()
        root = flow.root
        profile = root / "settings.json"
        server = root / "server.py"
        server.write_text(SERVER)
        profile.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "codegraph": {
                            "command": sys.executable,
                            "args": [str(server)],
                            "cwd": str(root),
                        }
                    }
                }
            )
        )
        spec = explore_spec()
        (root / "spec.json").write_text(
            json.dumps(
                {
                    "name": "codegraph_explore",
                    "inputSchema": spec["schema"],
                    "annotations": dict(spec["annotations"], openWorldHint=False),
                }
            )
        )
        flow.model.write_text(MODEL)
        flow.model.chmod(0o700)
        q = flow.run_cli(
            "run",
            "--complaint",
            "Обязательно посмотри код. Проверь метод decideLoan в CreditPreview.java. Почему отклонён кредит? operationId=ActiveLoanService attemptId=TX-829011",
        )
        calls = [
            (i, r)
            for _, kind, i, r in flow.rows
            if kind == "call" and i["action"].get("tool") == "codegraph_explore"
        ]
        self.assertEqual(len(calls), 1, (q.get("notes"), [k for _, k, _, _ in flow.rows]))
        intent, receipt = calls[0]
        self.assertEqual(receipt["code"], 0, receipt)
        self.assertEqual(q["external_graph"]["receipt"], receipt["id"])
        self.assertEqual(q["external_graph"]["kind"], "navigation")
        self.assertFalse(receipt.get("code_ref"))
        args = json.loads((root / "called.json").read_text())["arguments"]
        self.assertEqual(set(args), {"query"})
        self.assertIn("decideLoan", args["query"])
        self.assertNotRegex(str(args), "ActiveLoanService|TX|829011|operationId|attemptId")
        self.assertIn("CreditPreview.java", flow.paths)
        case = Case(flow.case)
        self.addCleanup(case.db.close)
        co = Engine(case)
        co.catalog = case.get("catalog")
        self.assertFalse(co.history(intent["source"], intent["action"]))
        # The same provider may also be named "kb" or offer history commands.
        # That must not give its index the authority of a regulation or an event.
        co.sources[intent["source"]]["server"] = "kb"
        facts = verify_evidence.evidence(co, q)
        graph = next(row for row in facts if row["id"] == receipt["id"])
        self.assertEqual(graph["kind"], "graph")
        with self.assertRaisesRegex(ValueError, "CodeGraph"):
            verify_evidence.validate_citations(
                [dict(id=receipt["id"], quote="static path", side="for")], facts
            )
        co.sources[intent["source"]]["server"] = "codegraph"
        case.deadline = time.time() + 5
        self.assertEqual(
            asyncio.run(codegraph_tools.explore(co, q, args["query"])), q["external_graph"]
        )
