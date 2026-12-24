"""Repository navigation with local files and simulated read-only Bitbucket responses."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import discovery, routing, sources, stand
from investigator.engine import Coordinator


def schema(*keys):
    return {"schema": {"properties": {k: {"type": "string"} for k in keys}, "required": list(keys)}}


def server(**tools):
    return {"kind": "mcp", "server": "bitbucket", "tools": tools}


def event(raw, text="", **extra):
    return dict(
        source=raw["source"],
        owner="Q1",
        id="E1",
        code=0,
        out=text,
        action={k: v for k, v in raw.items() if k not in {"source", "artifact"}},
        **extra,
    )


def step(catalog, quote, trail=(), **options):
    return routing.next_step(
        catalog,
        catalog,
        trail,
        {"id": "Q1", "quote": quote, "code_required": True},
        "операции",
        fallback=False,
        **options,
    )


def receipt(raw, result):
    return event(
        raw,
        "truncated text",
        repositories=list(discovery.repositories(result, "bitbucket", raw["tool"])),
        scm_index=discovery.scm_index([result], "bitbucket", raw["tool"]),
    )


class RepositoryPriority(unittest.TestCase):
    def test_project_directory_then_listing_then_details_then_checkout_read(self):
        catalog = {
            "bb": server(
                list_projects=schema(),
                list_project_repositories=schema("projectKey"),
                get_repository_details=schema("projectKey", "repositorySlug"),
            )
        }
        quote = "сервис debit. Проверь списание"
        trail = []

        def valid(name, job):
            source = catalog[name]
            return stand.permitted(source, job, source.get("tools", {}).get(job.get("tool")))

        def advance():
            return step(catalog, quote, trail, permitted=valid)

        first = advance()
        self.assertEqual(first["tool"], "list_projects")
        trail.append(receipt(first, {"values": [{"key": "PAY", "name": "Debit"}]}))
        # Direct metadata can fail when the service name differs from the slug.
        probe = advance()
        self.assertEqual(probe["arguments"], {"projectKey": "PAY", "repositorySlug": "debit"})
        trail.append(dict(event(probe), code=1))
        second = advance()
        self.assertEqual(second["tool"], "list_project_repositories")
        self.assertEqual(second["arguments"], {"projectKey": "PAY"})
        rows = [{"slug": f"unrelated-{i}"} for i in range(250)] + [{"slug": "debit-service"}]
        trail.append(receipt(second, {"data": {"values": rows}}))
        third = advance()
        self.assertEqual(
            third["arguments"], {"projectKey": "PAY", "repositorySlug": "debit-service"}
        )
        url = "ssh://git@scm.example.invalid:8222/PAY/debit-service.git"
        result = {
            "repository": {
                "slug": "debit-service",
                "links": {
                    "clone": {
                        "ssh": {"href": url},
                        "http": {"href": "https://scm.example.invalid/scm/PAY/debit-service.git"},
                    }
                },
            }
        }
        remotes = discovery.repositories(result, "bitbucket", third["tool"])
        co = Coordinator.__new__(Coordinator)
        co.catalog, co.sources, co.cfg = {}, {}, {}
        co.sources["bb"] = catalog["bb"]
        co.observe("bb", dict(code=0, id="E2", repositories=remotes))
        name = next(iter(remotes))
        self.assertEqual(co.sources[name]["url"], url)
        catalog[name] = {**co.catalog[name], **co.sources[name]}
        trail.append(receipt(third, result))
        search = advance()
        self.assertEqual((search["source"], search["action"]), (name, "search"))
        self.assertIn("debit", search["query"])
        trail.append(event(search, "src/Debit.kt:64: fun debit(", git=True))
        read = advance()
        self.assertEqual((read["action"], read["path"], read["line"]), ("read", "src/Debit.kt", 60))

    def test_russian_only_search_rotates_and_reads_actual_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = {}
            for name in ("first", "second"):
                (root / name).mkdir()
                catalog[name] = {"kind": "git", "url": str(root / name)}
            (root / "first" / "test.py").write_text("def price(): pass")
            (root / "second" / "handler.py").write_text("def charge_payment(): pass")
            catalog["g"] = {"kind": "mcp", "tools": {"code_graph_search": schema("query")}}
            trail = []
            for expected in ("first", "second", "second"):
                raw = step(catalog, "Почему по операции 123456789 платёж списали дважды?", trail)
                self.assertEqual(raw["source"], expected)
                self.assertNotIn("123456789", str(raw))
                result = sources.file_action(root / expected, raw, "b" * 40, 3)
                trail.append(event(raw, result["out"], git=True))
            self.assertEqual(raw["action"], "read")
            self.assertIn("charge_payment", result["out"])

    def test_pasted_web_links_are_search_keys_only(self):
        catalog = {"scm": server(getRepository=schema("projectKey", "repoSlug"))}
        for suffix in (
            "/scm/PAY/debit.git",
            "/projects/PAY/repos/debit/browse/src/Charge.kt?at=untrusted#92",
        ):
            quote = "https://untrusted.invalid" + suffix
            raw = step(catalog, quote)
            self.assertEqual(raw["arguments"], {"projectKey": "PAY", "repoSlug": "debit"})
            self.assertNotIn("untrusted", str(raw))
            self.assertIsNone(step({}, quote))
        self.assertEqual(routing._targets(quote)[3], [("src/Charge.kt", 92)])
        self.assertFalse(routing._targets("https://bad:pass@scm/scm/A/foo.git")[1])
        self.assertFalse(routing._targets("https://scm/projects/A/repos/foo/browse/../a.kt")[3])
        self.assertFalse(routing._targets("ssh://git@scm/PAY/debit.git")[1])

    def test_repository_path_pairs_continue_after_first_read(self):
        catalog = {
            k: {"kind": "git", "url": "git@internal:PAY/" + k + ".git"} for k in ("debit", "card")
        }
        quote = "repo=PAY/debit src/Debit.kt:29 и repo=PAY/card src/Card.kt:60"
        trail = []
        for _ in range(2):
            raw = step(catalog, quote, trail)
            self.assertEqual(raw["action"], "read")
            trail.append(event(raw, "source", git=True))
        self.assertEqual(
            {(e["source"], e["action"]["path"]) for e in trail},
            {("debit", "src/Debit.kt"), ("card", "src/Card.kt")},
        )
        self.assertIsNone(step(catalog, quote, trail))

    def test_second_file_can_be_found_by_basename_after_first_read(self):
        catalog = {"a": {"kind": "git", "url": "/fixture/local"}}
        quote = "Проверь Debit.kt и Card.kt"
        trail = []
        for name in ("Debit.kt", "Card.kt"):
            raw = step(catalog, quote, trail)
            self.assertEqual(raw["query"], name)
            trail.append(event(raw, f"src/{name}:5: fun charge()", git=True))
            read = step(catalog, quote, trail)
            self.assertEqual(read["path"], "src/" + name)
            trail.append(event(read, "source", git=True))

    def test_failed_non_ssh_graph_metadata_does_not_hide_bitbucket(self):
        catalog = {
            "scm": server(getRepository=schema("projectKey", "repoSlug")),
            "legacy": {"kind": "git", "evidence": "E1", "url": "https://scm.invalid/PAY/debit.git"},
        }
        quote = "repo=PAY/debit"
        self.assertEqual(step(catalog, quote)["tool"], "getRepository")
        self.assertEqual(
            step(catalog, quote, ssh_base="ssh://git@scm.invalid:7222")["source"], "legacy"
        )

    def test_graph_project_and_repo_without_urls(self):
        result = {
            "service": {
                "type": "Service",
                "service_id": "billing",
                "metadata": {"repository": {"project": {"key": "PAY"}, "slug": "charge"}},
            }
        }
        hits = routing.graph_hits([result], "code_graph_service")
        self.assertEqual(hits[0]["repository"], "PAY/charge")
        trail = [
            event(dict(source="graph", action="call", tool="code_graph_service"), graph_hits=hits)
        ]
        catalog = {"bb": server(list_repositories=schema("project_key"))}
        raw = step(catalog, "двойной платёж", trail)
        self.assertEqual(raw["arguments"], {"project_key": "PAY"})

    def test_no_clone_from_untyped_untrusted_or_disallowed_reads(self):
        remote = {"slug": "debit", "cloneUrl": "ssh://git@scm.invalid/PAY/debit.git"}
        for tool in (
            "search_code",
            "list_projects",
            "delete_repository",
            "get_file",
            "list_issues",
        ):
            self.assertFalse(discovery.repositories(remote, "bitbucket", tool))
        self.assertFalse(
            discovery.repositories({"text": str(remote)}, "bitbucket", "get_repository")
        )
        self.assertFalse(
            discovery.repositories(dict(remote, status="rejected"), "bitbucket", "get_repository")
        )
        catalog = {
            "local": {"kind": "git", "url": "/x", "auto_reads": False},
            "bb": dict(
                server(listProjects=schema(), getRepository=schema("projectKey", "repoSlug")),
                auto_reads=False,
            ),
        }
        self.assertIsNone(step(catalog, "repo=debit"))
        catalog["bb"]["auto_reads"] = True
        self.assertIsNone(step(catalog, "repo=debit", permitted=lambda source, job: False))
        self.assertFalse(
            stand.tool_allowed(server(), "list_project_repositories", schema("accountId"))
        )
        self.assertFalse(
            stand.tool_allowed(server(), "list_project_repositories_and_update", schema("project"))
        )

    def test_project_keys_are_isolated_and_ambiguous_lists_do_not_trigger_guesses(self):
        catalog = {"bb": server(listProjects=schema(), listRepositories=schema("projectKey"))}
        first = step(catalog, "repo=debit")
        trail = [receipt(first, {"values": [{"key": "WEB"}, {"key": "CORE"}]})]
        self.assertIsNone(step(catalog, "repo=debit", trail))
        self.assertEqual(
            step({"other": catalog["bb"]}, "repo=debit", trail)["tool"], "listProjects"
        )

    def test_index_passes_through_the_source_adapter(self):
        payload = '{"text":"long","scm_index":{"project":{"PAY":"Payments"}},"repositories":{}}'
        with patch.object(sources, "proc", return_value=(0, payload, "")):
            result = sources.mcp_request(server(), {"action": "call", "tool": "list_projects"}, 3)
        self.assertEqual(result["scm_index"], {"project": {"PAY": "Payments"}})

    def test_workspace_hit_cannot_discharge_a_bitbucket_read(self):
        for quote in (
            "Bitbucket PAY/debit src/Debit.kt:29",
            "Проверь в Bitbucket репозиторий debit src/Debit.kt:29",
            "https://other.invalid/projects/PAY/repos/debit/browse/src/Debit.kt#29",
        ):
            with self.subTest(quote=quote):
                catalog = {
                    "workspace": {"kind": "git", "url": "/tmp/PAY/debit"},
                    "scm": server(find_repositories=schema("keyword")),
                }
                q = {"id": "Q1", "quote": quote}
                # Even a same-named file in the harness cannot prove which remote it came from.
                search = dict(source="workspace", action="search", query="debit")
                trail = [
                    event(search, "src/Debit.kt:29: fun debit()", git=True),
                    event(
                        dict(source="workspace", action="read", path="src/Debit.kt", line=25),
                        "src/Debit.kt:29: fun debit()",
                        git=True,
                    ),
                ]
                self.assertTrue(routing.pending_targets(catalog, catalog, trail, q))
                lookup = step(catalog, quote, trail)
                self.assertEqual(lookup["arguments"], {"keyword": "debit"})
                result = {
                    "values": [
                        {"slug": "debit", "sshCloneUrl": "ssh://git@scm.invalid/PAY/debit.git"}
                    ]
                }
                trail.append(receipt(lookup, result))
                self.assertTrue(routing.pending_targets(catalog, catalog, trail, q))
                name = trail[-1]["repositories"][0]
                catalog[name] = {
                    "kind": "git",
                    "url": result["values"][0]["sshCloneUrl"],
                    "evidence": "E1",
                }
                read = step(catalog, quote, trail)
                self.assertEqual(
                    (read["action"], read["source"], read["path"]), ("read", name, "src/Debit.kt")
                )
                trail.append(event(read, "src/Debit.kt:29: fun debit()", git=True))
                self.assertEqual(routing.pending_targets(catalog, catalog, trail, q), [])

    def test_only_the_missing_repo_and_its_path_stay_pending(self):
        catalog = {
            k: {"kind": "git", "url": "git@internal:PAY/" + k + ".git"} for k in ("debit", "card")
        }
        quote = "repo=PAY/debit src/Debit.kt:29 и repo=PAY/card src/Card.kt:60"
        q = {"id": "Q1", "quote": quote}
        raw = dict(source="debit", action="read", path="src/Debit.kt", line=25)
        trail = [
            event(raw, "src/Debit.kt:29: fun post()", git=True),
            event(dict(raw, path="src/Card.kt", line=60), "same path in wrong repo", git=True),
        ]
        self.assertEqual(
            routing.pending_targets(catalog, catalog, trail, q),
            ["PAY/card", "PAY/card · src/Card.kt:60"],
        )
        read = step(catalog, quote, trail)
        self.assertEqual((read["source"], read["path"]), ("card", "src/Card.kt"))
        trail.append(event(read, "src/Card.kt:60: fun credit()", git=True))
        self.assertFalse(routing.pending_targets(catalog, catalog, trail, q))

    def test_explicit_checkout_requires_own_receipt(self):
        catalog = {
            "workspace": {"kind": "git", "url": "/tmp/local"},
            "remote": {"kind": "git", "url": "ssh://git@scm.invalid/PAY/debit.git"},
        }
        q = {
            "id": "Q1",
            "quote": "repo=PAY/debit Двойное списание",
            "code_required": True,
            "requested_checkout": "workspace",
        }
        read = dict(source="remote", action="read", path="src/Debit.kt", line=1)
        trail = [event(read, "src/Debit.kt:1: fun post()", git=True)]
        self.assertEqual(routing.pending_targets(catalog, catalog, trail, q), ["workspace"])
        raw = routing.next_step(catalog, catalog, trail, q, "списание", fallback=False)
        self.assertEqual((raw["source"], raw["action"]), ("workspace", "search"))
        trail.append(event(raw, "src/Local.kt:20: fun debit()", git=True))
        second = routing.next_step(catalog, catalog, trail, q, "списание", fallback=False)
        self.assertEqual(second["path"], "src/Local.kt")
        trail.append(event(second, "src/Local.kt:20: fun debit()", git=True))
        self.assertFalse(routing.pending_targets(catalog, catalog, trail, q))

    def test_untrusted_links_cannot_replace_the_scm_transport(self):
        for address in (
            "git@-host:PAY/debit.git",
            "ssh://git@scm.invalid/PAY/../debit.git",
            "ssh://git@scm.invalid/PAY/%2e%2e/debit.git",
            "https://bad@scm.invalid/pay.git",
        ):
            self.assertFalse(
                discovery.repositories(
                    {"slug": "debit", "cloneUrl": address}, "bitbucket", "get_repository"
                )
            )

    def test_memory_hint_cannot_require_a_foreign_repository_or_file(self):
        q = {"id": "Q1", "quote": "две проводки", "hints": ["repo=OTHER/ledger src/Unrelated.kt:2"]}
        self.assertEqual(routing.pending_targets({}, {}, [], q), [])

    def test_identical_transports_do_not_make_a_unique_checkout_ambiguous(self):
        catalog = {
            "graph": {
                "kind": "git",
                "url": "https://scm.invalid/scm/PAY/debit.git",
                "evidence": "E1",
            },
            "bb": {
                "kind": "git",
                "url": "ssh://git@scm.invalid:7999/PAY/debit.git",
                "evidence": "E2",
            },
        }
        self.assertEqual(step(catalog, "repo=PAY/debit")["source"], "bb")
        catalog["other"] = {
            "kind": "git",
            "url": "ssh://git@second.invalid:7999/PAY/debit.git",
            "evidence": "E3",
        }
        self.assertIsNone(step(catalog, "repo=PAY/debit"))

    def test_unseen_line_and_different_project_do_not_count(self):
        q = {"id": "Q1", "quote": "repo=PAY/debit src/Debit.kt:35"}
        catalog = {"repo": {"kind": "git", "url": "git@internal:PAY/debit.git"}}
        read = dict(source="repo", action="read", path="src/Debit.kt", line=31)
        trail = [event(read, "src/Debit.kt:31: line 31", git=True)]
        self.assertEqual(routing.pending_targets(catalog, catalog, trail, q), ["src/Debit.kt:35"])
        ref = {"path": "src/Debit.kt", "repository": "debit", "revision": "a" * 40}
        call = dict(source="scm", action="call", tool="get_file", arguments={"projectKey": "OTHER"})
        trail.append(event(call, "src/Debit.kt:35: line 35", code_ref=ref))
        self.assertEqual(routing.pending_targets(catalog, catalog, trail, q), ["src/Debit.kt:35"])
        trail[-1]["action"]["arguments"]["projectKey"] = "PAY"
        self.assertFalse(routing.pending_targets(catalog, catalog, trail, q))

    def test_python_fixture_leads_to_actual_handler_before_first_read(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "fixture.py").write_text("from subscription import handle\nhandle({})\n")
            (root / "subscription.py").write_text("def handle(event):\n    return event\n")
            catalog = {"code": {"kind": "git", "url": temp}}
            quote = "Почему не сработала подписка?"
            first = step(catalog, quote)
            self.assertEqual(first["query"], "subscription")
            found = sources.file_action(root, first, "a" * 40, 1)["out"]
            self.assertIn("fixture.py", found)
            trail = [event(first, found, git=True)]
            second = step(catalog, quote, trail)
            if second["action"] == "search":
                self.assertEqual(second["query"], "subscription.py#handle")
                trail.append(
                    event(second, sources.file_action(root, second, "a" * 40, 1)["out"], git=True)
                )
                second = step(catalog, quote, trail)
            self.assertEqual((second["action"], second["path"]), ("read", "subscription.py"))
            self.assertIn("def handle", sources.file_action(root, second, "a" * 40, 1)["out"])

    def test_test_helpers_are_not_the_default_read_even_on_the_first_hit(self):
        catalog = {"code": {"kind": "git", "url": "/tmp/example"}}
        search = {"source": "code", "action": "search", "query": "Charge"}
        rows = "\n".join(
            f"{p}:4: class Charge"
            for p in (
                "tests/Charge.java",
                "fixture.py",
                "ChargeTest.java",
                "stubs/Charge.kt",
                "mock_charge.py",
                "StubCharge.java",
                "src/Charge.java",
            )
        )
        trail = [event(search, rows, git=True)]
        self.assertEqual(step(catalog, "платёж", trail)["path"], "src/Charge.java")
        self.assertEqual(
            step(catalog, "проверь tests/Charge.java", trail)["path"], "tests/Charge.java"
        )
