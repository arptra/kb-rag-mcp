import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_acceptance import ROOT, git

sys.path.insert(0, str(ROOT / "app"))
from investigator.discovery import repositories, visible_tool


class Discovery(unittest.TestCase):
    def test_complaint_to_repository_via_project_profile(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work).resolve()
            self.exercise(folder)

    def exercise(self, folder):
        slug = "events-ledger-v2"
        order = "ORD-1943"
        repo = folder / "origin"
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "subscription.py").write_text(
            'def handle(event):\n    return "applied" if event["created"] >= "10:00" else "skipped"\n'
        )
        (repo / "tests").mkdir()
        (repo / "tests/test_clock.py").write_text(
            'import unittest\nfrom subscription import handle\nclass Clock(unittest.TestCase):\n    def test_real_handler(self):\n        for k,t in [("normal","10:02"),("boundary","09:59")]:\n            print(k+"="+handle({"created":t,"processed":"10:01"}))\n'
        )
        git(repo, "add", ".")
        git(
            repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "handler",
        )
        sha = git(repo, "rev-parse", "HEAD")
        (folder / "stand.json").write_text(json.dumps({"slug": slug, "order": order, "sha": sha}))
        profile = folder / ".gigacode"
        profile.mkdir()
        servers = {
            role: {
                "command": sys.executable,
                "args": [str(ROOT / "tests/discovery_mcp.py"), role, str(folder)],
            }
            for role in ["lineage", "scm-tools", "docs", "ops"]
        }
        (profile / "settings.json").write_text(json.dumps({"mcpServers": servers}))
        cli = folder / "gigacode"
        shutil.copyfile(ROOT / "tests/discovery_cli.py", cli)
        cli.chmod(0o755)
        env = dict(
            os.environ,
            PATH=str(folder) + os.pathsep + os.environ["PATH"],
            HOME=str(folder / "user"),
            QWEN_HOME=str(folder / "user/.qwen"),
            GIGACODE_HOME=str(folder / "user/.gigacode"),
            INVESTIGATE_HOME=str(folder / "cases"),
            INVESTIGATE_CONFIG=str(folder / "no-investigator-config"),
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="url." + repo.as_uri() + ".insteadOf",
            GIT_CONFIG_VALUE_0="https://bitbucket.example.invalid/scm/pay/" + slug + ".git",
        )
        for key in ["INVESTIGATE_MCP_SETTINGS", "INVESTIGATE_CLI", "KB_GIGACODE_COMMAND"]:
            env.pop(key, None)
        subprocess.run(
            [sys.executable, str(ROOT / "install.py"), "--bin-dir", str(folder / "bin")],
            check=True,
            capture_output=True,
            env=env,
        )
        binary = folder / "bin/investigate"
        run = subprocess.run(
            [str(binary), "run", "--complaint", "По заказу " + order + " пропущена подписка."],
            cwd=folder,
            env=env,
            text=True,
            capture_output=True,
            timeout=100,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("Вызываю инструмент MCP", run.stdout)
        self.assertIn("bitbucket_find_repositories", run.stdout)
        case = next((folder / "cases").iterdir())
        with sqlite3.connect(case / "state.sqlite") as db:
            q = json.loads(db.execute("select data from questions").fetchone()[0])
            self.assertEqual(q["status"], "установлен", str(q) + run.stdout)
            self.assertEqual((q["operation"], q["attempt"]), ("E42", "A7"))
            clones = list(db.execute("select result from attempts where kind='clone'"))
        self.assertEqual(len(clones), 1)
        clone = json.loads((case / clones[0][0]).read_text())
        self.assertEqual(clone["version"], sha)
        self.assertIn(slug + ".git", " ".join(clone["command"]))
        calls = [
            json.loads(line)[1] for line in (folder / "invocations.jsonl").read_text().splitlines()
        ]
        self.assertLess(calls.index("code_graph_search"), calls.index("code_graph_service"))
        self.assertLess(
            calls.index("code_graph_service"), calls.index("bitbucket_find_repositories")
        )
        self.assertIn("lookup_audit", calls)
        self.assertIn("boundary=skipped", (case / "report.md").read_text())

    def test_repository_urls_and_mcp_scopes(self):
        tool = {"name": "get_repository"}
        self.assertFalse(visible_tool(tool, {"excludeTools": ["get_repository"]}))
        self.assertFalse(visible_tool(dict(tool, annotations={"readOnlyHint": False}), {}))
        self.assertFalse(visible_tool({"name": "delete_repository"}, {}))
        for url in ["file:///tmp/other", "ext::helper", "https://u:pw@example.net/repo.git"]:
            self.assertFalse(
                repositories({"slug": "payments", "clone_url": url}, "bb", "get_repository")
            )
        self.assertFalse(
            repositories({"text": "https://git.example.net/something.git"}, "kb", "kb_get_document")
        )
        row = {
            "type": "Service",
            "label": "payments",
            "metadata": {"source": "ssh://git@scm.example.net:7999/core/payments.git"},
        }
        self.assertEqual(len(repositories({"service": row}, "any", "code_graph_service")), 1)
