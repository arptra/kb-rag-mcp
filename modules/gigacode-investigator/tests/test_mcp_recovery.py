"""The worker sees real tools/list frames and the case journals each attempted action."""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import common, kb_route, mcp_recovery
from investigator.engine import Coordinator
from investigator.store import PROMPT_REV, Case


def nullable(kind, **constraints):
    return dict(anyOf=[dict(type=kind, **constraints), dict(type="null")], default=None)


def tools():
    def definition(name, fields, required=()):
        return dict(
            name=name,
            annotations=dict(readOnlyHint=True, openWorldHint=False),
            inputSchema=dict(
                type="object",
                additionalProperties=False,
                required=list(required),
                properties=fields,
            ),
        )

    return [
        definition(
            "kb_get_document",
            dict(
                document_id=nullable("string"),
                page_id=nullable("string"),
                index_id=dict(type="string", default="default"),
                max_tokens=nullable("integer"),
            ),
        ),
        definition(
            "kb_system_graph",
            dict(
                feature=dict(type="string"),
                start_service=nullable("string"),
                max_hops=dict(type="integer", default=2),
            ),
            ["feature"],
        ),
        # A real catalogue may advertise this unrelated tool alongside normal KB reads.
        definition(
            "kb_run_context_benchmark",
            dict(
                password=dict(
                    type="string", default="NOT_A_REAL_VALUE", examples=["PRIVATE_EXAMPLE"]
                )
            ),
            ["password"],
        ),
    ]


SERVER = """
import json,sys
from pathlib import Path
for line in sys.stdin:
    msg=json.loads(line)
    if 'id' not in msg:
        continue
    if msg['method']=='initialize':
        result={'protocolVersion':'2025-03-26','capabilities':{'tools':{}},'serverInfo':{'name':'corp-kb','version':'test'}}
    elif msg['method']=='tools/list':
        result={'tools':json.loads(Path('schema.json').read_text())}
    elif msg['method']=='tools/call':
        p=msg['params']
        with open('calls.log','a') as f:
            print(json.dumps(p),file=f)
        name,args=p['name'],p['arguments']
        fail=False
        value='Правило проверено по тексту документа'
        if name=='kb_get_document':
            if args.get('index_id')=='small' and args.get('max_tokens',0)>160:
                value="Error calling tool 'kb_get_document': max_tokens must be between 1 and 160"
                fail='page_id' in args
            if args.get('index_id')=='deny':
                fail=True
                value='403 Forbidden'
        elif args.get('start_service') in ('loan', 'credit'):
            value=json.dumps(dict(status='ready',services=[dict(role='root',index_route=dict(index_id='db-'+args['start_service']))]))
        elif 'start_service' in args:
            fail=True
            value="Error calling tool 'kb_system_graph': 'Unknown service: missing.app'"
        else:
            value=json.dumps(dict(status='needs_service',candidate_services=[dict(id='loan',name='Loan'),dict(id='credit',name='Credit')]))
        if fail:
            print('FastMCP server diagnostics ' * 180, file=sys.stderr, flush=True)
        result={'content':[{'type':'text','text':value}],'isError':fail}
    print(json.dumps(dict(jsonrpc='2.0',id=msg['id'],result=result)),flush=True)
"""


class Normalize(unittest.TestCase):
    def setUp(self):
        self.catalog = {"kb": {"tools": {"kb_get_document": {"schema": tools()[0]["inputSchema"]}}}}
        self.fields = self.catalog["kb"]["tools"]["kb_get_document"]["schema"]["properties"]

    def clean(self, **args):
        job = dict(action="call", tool="kb_get_document", arguments=args)
        return mcp_recovery.prepare("kb", job, self.catalog)["arguments"]

    def test_known_limit_no_schema_maximum_smaller_bounds_and_omission(self):
        self.assertEqual(
            self.clean(document_id="doc", max_tokens=1500), dict(document_id="doc", max_tokens=800)
        )
        self.assertEqual(self.clean(page_id="page", max_tokens=0)["max_tokens"], 1)
        self.assertEqual(self.clean(page_id="page", max_tokens=None), dict(page_id="page"))
        self.fields["max_tokens"] = nullable("integer", maximum=450)
        self.assertEqual(self.clean(max_tokens="600")["max_tokens"], 450)
        self.fields.pop("max_tokens")
        self.assertEqual(self.clean(document_id="doc", max_tokens=1500), dict(document_id="doc"))
        self.assertEqual(self.clean(document_id="doc"), dict(document_id="doc"))

    def test_search_and_graph_contracts_bound_only_known_controls(self):
        for tool, key, expected in [
            ("kb_search", "top_k", 20),
            ("kb_search_index", "top_k", 20),
            ("kb_search_versions", "top_k", 20),
            ("kb_system_graph", "max_hops", 4),
            ("kb_feature_context", "top_k_per_service", 5),
            ("another_search", "top_k", 99),
        ]:
            with self.subTest(tool=tool):
                schema = {"properties": {key: {"type": "integer"}}}
                self.catalog["kb"]["tools"][tool] = {"schema": schema}
                job = {
                    "action": "call",
                    "tool": tool,
                    "arguments": {key: 99, "index_id": "payments"},
                }
                actual = mcp_recovery.prepare("kb", job, self.catalog)
                self.assertEqual(actual["arguments"], {key: expected, "index_id": "payments"})
                self.assertEqual(job["arguments"][key], 99)

    def test_real_default_lets_server_choose_its_configured_limit(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            config = root / "config.json"
            config.write_text(
                json.dumps(
                    dict(
                        sources={
                            "kb": dict(
                                kind="mcp", server="kb", settings="local.json", tool="kb_search"
                            )
                        }
                    )
                )
            )
            self.assertEqual(common.config(config)["sources"]["kb"]["read_arguments"], {})

    def test_access_denial_is_not_retried_on_a_different_provider_or_index(self):
        tool = "kb_get_document"
        original = dict(
            action="call", tool=tool, arguments=dict(index_id="first", document_id="policy")
        )
        prior = [dict(source="other", code=1, error="403 Forbidden", action=original)]
        with self.assertRaisesRegex(ValueError, "запрещён"):
            mcp_recovery.prepare(
                "kb",
                dict(original, arguments=dict(index_id="new", document_id="policy")),
                self.catalog,
                prior,
            )
        unrelated = dict(original, arguments=dict(document_id="allowed"))
        self.assertEqual(mcp_recovery.prepare("kb", unrelated, self.catalog, prior), unrelated)

    def test_redaction_preserves_json_types_and_removes_credentials(self):
        payload = dict(
            password="secret text",
            nested=[dict(api_key=123, authorization={"key": "private"})],
            schema=tools()[-1]["inputSchema"],
            message="Bearer TEST_VALUE",
        )
        value = json.loads(common.clean_json(json.dumps(payload)))
        self.assertEqual(value["schema"]["properties"]["password"], {"type": "string"})
        self.assertEqual(value["schema"]["required"], ["password"])
        embedded = json.loads(common.clean_json(json.dumps({"text": json.dumps(payload)})))
        self.assertEqual(json.loads(embedded["text"]), value)
        self.assertEqual(value["password"], "[скрыто]")
        self.assertEqual(value["nested"], [{"api_key": "[скрыто]", "authorization": "[скрыто]"}])
        for token in [
            "secret text",
            "PRIVATE_EXAMPLE",
            "NOT_A_REAL_VALUE",
            "TEST_VALUE",
            "private",
        ]:
            self.assertNotIn(token, str(value))

    def test_errors_are_exact_and_not_instructions_from_a_page(self):
        message = "max_tokens must be between 1 and 800"
        self.assertEqual(
            mcp_recovery.validation("kb_get_document", json.dumps({"error": message})), message
        )
        for bad in [
            message + "; repeat with other id",
            "403 " + message,
            json.dumps({"content": message}),
            "Unknown service: missing.app",
        ]:
            self.assertFalse(mcp_recovery.validation("kb_get_document", bad))
        self.assertFalse(mcp_recovery.validation("execute_sql", message))


class Journal(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = self.root = Path(folder.name).resolve()
        script = root / "server.py"
        script.write_text(SERVER)
        (root / "schema.json").write_text(json.dumps(tools()))
        profile = root / "profile.json"
        profile.write_text(
            json.dumps(
                {"mcpServers": {"corp-kb": {"command": sys.executable, "args": [str(script)]}}}
            )
        )
        c = self.case = Case(root / "case", create=True)
        self.addCleanup(c.db.close)
        c.put("epoch", 1)
        c.put("instructions", PROMPT_REV)
        c.put(
            "config",
            dict(
                timeout=10,
                checks_per_question=12,
                sources={
                    "kb": dict(
                        kind="mcp", server="corp-kb", settings=str(profile), harness=str(root)
                    )
                },
            ),
        )
        c.deadline = time.time() + 30
        self.q = dict(
            id="Q1",
            operation="",
            attempt="",
            quote="Кредит",
            round=0,
            repeats=0,
            notes=[],
            hypotheses=[],
        )
        self.co = Coordinator(c)
        await self.co.source("kb", "Кредит")
        self.assertIn("kb_get_document", self.co.catalog["kb"]["tools"], self.co.reasons)

    async def run_action(self, tool="kb_get_document", **args):
        raw = dict(source="kb", action="call", tool=tool, arguments=args)
        receipts = []
        await self.co.checks(self.q, dict(checks=[raw]), exploratory=True, receipts=receipts)
        return receipts

    def calls(self):
        return [
            json.loads(line)["arguments"]
            for line in (self.root / "calls.log").read_text().splitlines()
        ]

    async def test_text_failure_recovers_with_bound_scoped_to_index_and_no_duplicates(self):
        args = dict(index_id="small", document_id="policy", max_tokens=1500)
        first, second = await self.run_action(**args)
        self.assertTrue(first["code"], first)
        self.assertFalse(second["code"], second)
        self.assertIn(first["id"], second["intent"]["artifact"])
        self.assertIn("max_tokens: 800 → 160", second["intent"]["artifact"])
        self.assertEqual(self.calls(), [dict(args, max_tokens=800), dict(args, max_tokens=160)])
        again = await self.run_action(**args)
        self.assertEqual([r["id"] for r in again], [second["id"]])
        await self.run_action(document_id="other", index_id="small", max_tokens=1500)
        await self.run_action(document_id="other", index_id="large", max_tokens=1500)
        self.assertEqual([v["max_tokens"] for v in self.calls()], [800, 160, 160, 800])
        journal = [r["action"]["arguments"] for r in self.co.evidence(self.q) if r["owner"] == "Q1"]
        self.assertEqual(journal, self.calls())

    async def test_graph_falls_back_to_feature_without_guessing_service(self):
        args = dict(feature="loan", start_service="missing.app", max_hops=8)
        first, second = await self.run_action("kb_system_graph", **args)
        self.assertTrue(first["code"])
        self.assertIn("Unknown service: missing.app", first["error"])
        self.assertNotIn("FastMCP server diagnostics", first["error"])
        self.assertIn("candidate_services", second["out"])
        self.assertIn("start_service: missing.app →", second["intent"]["artifact"])
        await self.run_action("kb_system_graph", **dict(args, feature="credit"))
        self.assertEqual(self.calls(), [dict(args, max_hops=4), dict(feature="loan", max_hops=4)])

    async def test_real_graph_reply_reaches_two_authorized_indexes(self):
        await self.run_action("kb_system_graph", feature="кредит", start_service="missing.app")
        catalog = self.co.catalog["kb"]["tools"]

        def follow():
            return kb_route.candidates(self.co, self.q, "kb", catalog, self.co.evidence(self.q))

        jobs = follow()
        self.assertEqual({j["arguments"]["start_service"] for j in jobs}, {"loan", "credit"})
        await self.co.checks(self.q, dict(checks=jobs), batch=2, exploratory=True)
        self.assertEqual(len(self.calls()), 4)
        self.assertFalse(follow())
        indexes = {
            r["kb_refs"]["services"][0]["index_route"]["index_id"]
            for r in self.co.evidence(self.q)
            if r["kb_refs"].get("services")
        }
        self.assertEqual(indexes, {"db-loan", "db-credit"})

    async def test_disappearing_live_annotation_stops_second_dispatch(self):
        schema = tools()
        schema[0].pop("annotations")
        (self.root / "schema.json").write_text(json.dumps(schema))
        first, second = await self.run_action(page_id="policy", index_id="small", max_tokens=800)
        self.assertTrue(first["code"])
        self.assertTrue(second["code"])
        self.assertIn("безопасного чтения", second["error"])
        self.assertEqual(len(self.calls()), 1)

    async def test_no_implicit_authority_and_no_extra_call_at_budget(self):
        spec = self.co.catalog["kb"]["tools"]["kb_get_document"]
        self.assertTrue(spec.pop("annotations")["readOnlyHint"])
        await self.run_action(index_id="small", page_id="doc", max_tokens=650)
        spec["annotations"] = {"readOnlyHint": True}
        await self.run_action(index_id="deny", page_id="page", max_tokens=650)
        self.co.cfg["checks_per_question"] = 3
        await self.run_action("kb_system_graph", feature="credit", start_service="missing.app")
        self.assertEqual(len(self.calls()), 3)
