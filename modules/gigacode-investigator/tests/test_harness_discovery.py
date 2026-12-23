"""Offline harness profiles and transport retries, without reading user settings."""

import json
import os
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import common, mcp_query, sources


@contextmanager
def working_directory(folder):
    old = Path.cwd()
    try:
        os.chdir(folder)
        yield
    finally:
        os.chdir(old)


class HarnessDiscovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name).resolve()
        self.harness = root / "workspace 1"
        self.harness.mkdir()
        self.cfg = self.put("user/config.json", {})
        env = patch.dict(
            os.environ,
            {"HOME": str(root / "home"), "PATH": os.defpath, "DRIVER": sys.executable},
            clear=True,
        )
        env.start()
        self.addCleanup(env.stop)
        cwd = working_directory(root)
        cwd.__enter__()
        self.addCleanup(cwd.__exit__, None, None, None)

    def put(self, path, obj):
        path = self.root / path
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(
            json.dumps(obj), encoding="utf-8-sig" if path.name == "settings.json" else "utf-8"
        )
        return path

    def test_explicit_relative_profile_and_real_stdio_from_clean_worker(self):
        work = self.harness / "scripts"
        work.mkdir()
        (work / "fixture.py").write_text("""
import json,sys,os,pathlib
assert os.environ["MODE"]=="offline"
assert pathlib.Path.cwd()==pathlib.Path(sys.argv[1])/"scripts"
for line in sys.stdin:
    obj = json.loads(line)
    if "id" not in obj: continue
    if obj["method"]=="initialize":
        result={"protocolVersion":"2025-03-26", "serverInfo":{"name":"fake","version":"1"},"capabilities":{"tools":{}}}
    else:
        assert obj["method"]=="tools/list"
        result={"tools":[{"name":name,"inputSchema":{"type":"object"}} for name in ("search_docs","get_secret","delete_page")]}
    print(json.dumps({"jsonrpc":"2.0","id":obj["id"],"result":result}),flush=True)
""")
        profile = "workspace 1/.qwen/settings.json"
        self.put(
            profile,
            {
                "mcp": {
                    "servers": {
                        "docs": {
                            "command": "${env:DRIVER}",
                            "cwd": "${workspaceFolder}/scripts",
                            "args": ["fixture.py", "${workspaceRoot}"],
                            "env": {"MODE": "$NAME", "NAME": "offline"},
                            "excludeTools": ["get_secret"],
                        }
                    }
                }
            },
        )
        os.environ["INVESTIGATE_MCP_SETTINGS"] = profile
        cfg = common.config(self.cfg)
        source = cfg["sources"]["docs"]
        self.assertEqual(source["harness"], str(self.harness))
        self.assertNotIn("offline", json.dumps(cfg))
        result = sources.mcp_request(source, {"action": "discover"}, 8)
        self.assertEqual(list(result.get("tools", {})), ["search_docs"], result)

    def test_explicit_root_scopes_disabled_and_malformed_servers(self):
        self.put(".mcp.json", {"mcpServers": {"outside": {}}})
        self.put(
            "home/.qwen/settings.json",
            {"mcp": {"allowed": ["ok*", "bad*"]}, "mcpServers": {"ok": {"command": "wrong"}}},
        )
        self.put(
            "workspace 1/.gigacode/settings.json",
            {
                "mcpServers": {
                    "ok": {"command": "./local"},
                    "ok2": {"enabled": False},
                    "bad": None,
                    "bad2": 123,
                    "other": {},
                }
            },
        )
        self.put(self.cfg, {"harness": "../workspace 1", "cli": {"command": "./client"}})
        cfg = common.config(self.cfg)
        self.assertEqual(list(cfg["sources"]), ["ok"])
        self.assertEqual(set(cfg["unmapped"]), {"ok2", "bad", "bad2", "other"})
        self.assertEqual(cfg["cli"]["command"], str(self.cfg.parent / "client"))
        source = cfg["sources"]["ok"]
        self.assertEqual(mcp_query._connection(source)[0]["command"], str(self.harness / "local"))
        self.put("home/.qwen/settings.json", {"mcp": {"excluded": ["ok"]}})
        with self.assertRaisesRegex(ValueError, "excluded"):
            mcp_query._connection(source)

    def test_no_parent_search_or_checkout_profiles(self):
        self.put(".mcp.json", {"mcpServers": {"parent": {}}})
        self.put("checkout/.mcp.json", {"mcpServers": {"clone": {}}})
        with working_directory(self.harness):
            self.assertEqual(
                list(common.config(self.cfg, self.root / "checkout")["sources"]), ["workspace"]
            )

    def test_http_and_source_paths(self):
        self.put(
            "user/profiles/mcp.json",
            {
                "mcpServers": {
                    "docs": {
                        "httpUrl": "https://${SERVER}/mcp",
                        "headers": {"Authorization": "Bearer ${env:VALUE}"},
                        "env": {"SERVER": "example.invalid", "VALUE": "${TOKEN}"},
                    }
                }
            },
        )
        self.put(
            self.cfg,
            {
                "sources": {
                    "custom": {
                        "kind": "mcp",
                        "server": "docs",
                        "settings": "profiles/mcp.json",
                        "harness": "../workspace 1",
                        "python": "./python",
                    }
                }
            },
        )
        os.environ["TOKEN"] = "only-in-process"
        source = common.config(self.cfg)["sources"]["custom"]
        cfg, _, cwd = mcp_query._connection(source)
        self.assertEqual(cwd, str(self.harness))
        self.assertEqual(source["python"], str(self.cfg.parent / "python"))
        self.assertEqual(cfg["httpUrl"], "https://example.invalid/mcp")
        self.assertEqual(cfg["headers"]["Authorization"], "Bearer only-in-process")
        self.assertNotIn("only-in-process", json.dumps(source))
        del os.environ["TOKEN"]
        with self.assertRaisesRegex(ValueError, "TOKEN"):
            mcp_query._connection(source)

    def job(self, action):
        path = self.put("profile.json", {"mcpServers": {"one": {"command": "fake"}}})
        return {
            "source": {"settings": str(path), "server": "one"},
            "action": {"action": action, "tool": "search_docs", "arguments": {}},
            "timeout": 5,
        }

    def test_before_dispatch_retry_is_bounded(self):
        for action, error, count in [
            ("discover", ConnectionError(), 2),
            ("call", ConnectionError(), 2),
            ("probe", ConnectionError(), 1),
            ("discover", HTTPError("https://example.invalid", 403, "Forbidden", {}, None), 1),
            ("discover", ValueError(), 1),
        ]:
            with (
                self.subTest(action=action, error=error),
                patch.dict(sys.modules, {"mcp": None}),
                patch.object(mcp_query, "exchange", side_effect=error) as transport,
            ):
                with self.assertRaises(type(error)):
                    mcp_query.run(self.job(action))
                self.assertEqual(transport.call_count, count)

    def test_sdk_transient_and_mixed_catalogue(self):
        invocations = []

        async def fake(cfg, env, cwd, operation):
            if not invocations:
                invocations.append(1)
                operation([{"name": "search_stale"}])
                raise ConnectionResetError
            operation(
                [
                    None,
                    {},
                    {"name": "get_broken", "inputSchema": None},
                    {"name": "get_foo", "inputSchema": {"properties": {"foo": None}}},
                    {"name": "get_bar", "inputSchema": {"required": [None]}},
                    {"name": "get_bad_ann", "annotations": {"destructiveHint": "true"}},
                    {"name": "search_docs", "description": None},
                    {"name": "delete_page"},
                ]
            )

        with (
            patch.dict(sys.modules, {"mcp": object()}),
            patch.object(mcp_query, "sdk_exchange", fake),
        ):
            self.assertEqual(list(mcp_query.run(self.job("discover"))["tools"]), ["search_docs"])

    def test_read_only_retry_requires_same_catalogue_after_dispatch(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                requests = []

                def fake(cfg, env, cwd, timeout, operation):
                    hints = {"readOnlyHint": True} if not requests or not changed else {}
                    req = operation([{"name": "search_docs", "annotations": hints}])
                    requests.append(req)
                    if len(requests) == 1:
                        raise ConnectionResetError
                    return {"content": [{"type": "text", "text": "ok"}]}

                with (
                    patch.dict(sys.modules, {"mcp": None}),
                    patch.object(mcp_query, "exchange", fake),
                ):
                    if changed:
                        with self.assertRaisesRegex(ValueError, "повторного"):
                            mcp_query.run(self.job("call"))
                        self.assertEqual(len(requests), 1)
                    else:
                        self.assertEqual(mcp_query.run(self.job("call"))["text"], "ok")
                        self.assertEqual(len(requests), 2)
                        self.assertEqual(requests[0], requests[1])

    def test_unknown_outcome_never_replays_unsafe_calls(self):
        read = {"readOnlyHint": True}
        for name, hints, args, automatic, error in [
            ("search_docs", {}, {}, True, ConnectionResetError()),
            ("get_and_delete", read, {}, True, ConnectionResetError()),
            ("search_docs", dict(read, idempotentHint=False), {}, True, ConnectionResetError()),
            ("search_docs", read, {}, False, ConnectionResetError()),
            ("search_docs", read, {"query": "SELECT 1"}, True, ConnectionResetError()),
            ("get_sql", read, {"sql": "SELECT 1"}, True, ConnectionResetError()),
            ("search_docs", read, {"query": 7}, True, ConnectionResetError()),
            (
                "search_docs",
                read,
                {},
                True,
                HTTPError("https://example.invalid", 401, "unauthorized", {}, None),
            ),
            ("search_docs", read, {}, True, ValueError("validation")),
        ]:
            with self.subTest(name=name, hints=hints, args=args, error=error):
                job = self.job("call")
                job["source"]["auto_reads"] = automatic
                job["action"].update(tool=name, arguments=args)
                requests = []

                def fake(cfg, env, cwd, timeout, operation):
                    schema = {"properties": {"query": {"type": "string"}}}
                    requests.append(
                        operation([{"name": name, "annotations": hints, "inputSchema": schema}])
                    )
                    raise error

                with (
                    patch.dict(sys.modules, {"mcp": None}),
                    patch.object(mcp_query, "exchange", fake),
                ):
                    with self.assertRaises(type(error)):
                        mcp_query.run(job)
                    self.assertEqual(len(requests), 1)

    def test_cache_avoids_connection_but_obeys_current_access(self):
        job = self.job("describe")
        cached = {"description": "cached", "schema": {"required": ["query"]}}
        job["source"]["_catalog_tool"] = cached
        with patch.object(mcp_query, "_connection", side_effect=AssertionError):
            self.assertEqual(json.loads(mcp_query.run(job)["text"]), cached)
            self.put("profile.json", {"mcpServers": {"one": {"excludeTools": ["search_docs"]}}})
            with self.assertRaisesRegex(ValueError, "исключён"):
                mcp_query.run(job)

    def test_budget_defaults_and_user_overrides(self):
        defaults = common.config(self.cfg)
        self.assertEqual(
            [defaults[key] for key in ("rounds", "checks_per_question", "case_seconds")],
            [18, 48, 2400],
        )
        opts = {"rounds": 3, "checks_per_question": 4, "case_seconds": 5}
        cfg = common.config(self.put(self.cfg, opts))
        self.assertTrue(opts.items() <= cfg.items())

    def test_tiny_budget_prevents_retry(self):
        job = self.job("call")
        job["timeout"] = 0.05
        with (
            patch.dict(sys.modules, {"mcp": None}),
            patch.object(mcp_query, "exchange", side_effect=ConnectionResetError) as transport,
        ):
            with self.assertRaises(ConnectionResetError):
                mcp_query.run(job)
            self.assertEqual(transport.call_count, 1)

    def test_profile_changed_before_reconnect(self):
        def fake(cfg, env, cwd, timeout, operation):
            self.put("profile.json", {"mcpServers": {"one": {"command": "different"}}})
            raise ConnectionResetError

        with patch.dict(sys.modules, {"mcp": None}), patch.object(mcp_query, "exchange", fake):
            with self.assertRaisesRegex(ValueError, "изменился"):
                mcp_query.run(self.job("discover"))

    def test_live_stdio_reconnects_on_early_eof(self):
        server = self.root / "server.py"
        server.write_text("""
import sys,json,pathlib
counter=pathlib.Path("counter")
counter.write_text((counter.read_text() if counter.exists() else "")+"X")
for row in sys.stdin:
    obj = json.loads(row)
    if "id" not in obj: continue
    if obj["method"] == "initialize":
        result={"protocolVersion":"2025-03-26"}
    else:
        if counter.read_text()=="X": sys.exit(1)
        result={"tools":[{"name":"get_docs","inputSchema":{"type":"object"}}]}
    print(json.dumps({"jsonrpc":"2.0","id":obj["id"],"result":result}),flush=True)
""")
        job = self.job("discover")
        self.put(
            "profile.json",
            {"mcpServers": {"one": {"command": sys.executable, "args": ["server.py"]}}},
        )
        with patch.dict(sys.modules, {"mcp": None}):
            self.assertEqual(list(mcp_query.run(job)["tools"]), ["get_docs"])
        self.assertEqual((self.root / "counter").read_text(), "XX")
