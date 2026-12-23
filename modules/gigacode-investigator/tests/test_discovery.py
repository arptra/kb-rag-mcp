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

    def test_background_key_handoff_and_resume(self):
        with tempfile.TemporaryDirectory() as work:
            self.exercise(Path(work).resolve(), pause=True)

    def test_interactive_retry_with_a_different_key(self):
        with tempfile.TemporaryDirectory() as work:
            self.exercise(Path(work).resolve(), retry=True)

    def test_stalled_model_gets_real_source_and_finishes_from_trace(self):
        with tempfile.TemporaryDirectory() as work:
            self.exercise(Path(work).resolve(), passive="trace")

    def test_without_history_reports_mechanism_separately(self):
        with tempfile.TemporaryDirectory() as work:
            self.exercise(Path(work).resolve(), passive="no_history")

    def exercise(self, folder, pause=False, retry=False, passive=""):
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
        (folder / "stand.json").write_text(
            json.dumps({"slug": slug, "order": order, "sha": sha, "passive": passive})
        )
        profile = folder / ".gigacode"
        profile.mkdir()
        servers = {
            role: {
                "command": sys.executable,
                "args": [str(ROOT / "tests/discovery_mcp.py"), role, str(folder)],
            }
            for role in ["lineage", "scm-tools", "docs", "ops", "mcp-db"]
        }
        (profile / "settings.json").write_text(json.dumps({"mcpServers": servers}))
        if passive == "no_history":
            servers.pop("ops")
            servers.pop("mcp-db")
            (profile / "settings.json").write_text(json.dumps({"mcpServers": servers}))
        cli = folder / "gigacode"
        shutil.copyfile(ROOT / "tests/discovery_cli.py", cli)
        cli.chmod(0o755)
        (folder / "no-investigator-config").write_text(json.dumps({"data_mode": "test"}))
        env = dict(
            os.environ,
            PATH=str(folder) + os.pathsep + os.environ["PATH"],
            HOME=str(folder / "user"),
            QWEN_HOME=str(folder / "user/.qwen"),
            GIGACODE_HOME=str(folder / "user/.gigacode"),
            INVESTIGATE_HOME=str(folder / "cases"),
            INVESTIGATE_CONFIG=str(folder / "no-investigator-config"),
            PASSIVE_MODEL=passive,
            GIT_CONFIG_COUNT="0",
            GIT_SSH_VARIANT="ssh",
        )
        for key in ["INVESTIGATE_MCP_SETTINGS", "INVESTIGATE_CLI", "KB_GIGACODE_COMMAND"]:
            env.pop(key, None)
        env.pop("INVESTIGATE_SSH_KEY", None)
        key_path = folder / "scoped key ' with spaces"
        key_path.write_text("opaque key fixture")
        ssh = folder / "ssh"
        ssh.write_text(
            "#!" + sys.executable + "\nimport os,sys,json,pathlib\n"
            "root = pathlib.Path(__file__).parent\n"
            "assert 'git@bitbucket.example.invalid' in sys.argv and '8123' in sys.argv\n"
            "assert 'events-ledger-v2.git' in sys.argv[-1]\n"
            "assert 'IdentitiesOnly=yes' in sys.argv and 'BatchMode=yes' in sys.argv\n"
            "key_path = pathlib.Path(sys.argv[sys.argv.index('-i')+1])\n"
            "if key_path.read_text() == 'bad': sys.exit('Permission denied (publickey) ' + str(key_path))\n"
            "assert key_path.read_text() == 'opaque key fixture'\n"
            "os.execlp('git','git','upload-pack',str(root / 'origin'))\n"
        )
        ssh.chmod(0o755)
        subprocess.run(
            [sys.executable, str(ROOT / "install.py"), "--bin-dir", str(folder / "bin")],
            check=True,
            capture_output=True,
            env=env,
        )
        binary = folder / "bin/investigate"

        def invoke(*args):
            return subprocess.run(
                [str(binary), *args],
                cwd=folder,
                env=env,
                text=True,
                capture_output=True,
                timeout=100,
                stdin=subprocess.DEVNULL,
            )

        flags = ["--background"] if pause else ["--ssh-key", str(key_path)]
        complaint = "По заказу " + order + " пропущена подписка."
        if retry:
            wrong_key = folder / "wrong-private-key"
            wrong_key.write_text("bad")
            master, tty = os.openpty()
            try:
                os.write(master, (str(key_path) + "\n").encode())
                run = subprocess.run(
                    [str(binary), "run", "--complaint", complaint, "--ssh-key", str(wrong_key)],
                    cwd=folder,
                    env=env,
                    text=True,
                    capture_output=True,
                    timeout=100,
                    stdin=tty,
                )
            finally:
                os.close(tty)
                os.close(master)
            self.assertIn("Путь к приватному SSH-ключу", run.stdout)
            self.assertNotIn(wrong_key.name, run.stdout)
        else:
            run = invoke("run", "--complaint", complaint, *flags)
        if pause:
            state = invoke("status", "--watch")
            self.assertIn("нужен SSH-ключ", state.stdout)
            self.assertIn("--ssh-key", state.stdout)
            paused = json.loads(invoke("status", "--json").stdout)
            self.assertIsNone(paused["report"])
            self.assertTrue(paused["ssh_request"])
            resumed = invoke("resume", paused["case"], "--background", "--ssh-key", str(key_path))
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            run = invoke("status", "--watch")
            self.assertIn("Отчёт:", run.stdout)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        case = next((folder / "cases").iterdir())
        log = (case / "progress.log").read_text()
        self.assertIn("Вызываю инструмент MCP", log)
        self.assertIn("bitbucket_find_repositories", log)
        for f in [
            case / "state.sqlite",
            case / "report.md",
            case / "progress.log",
            *case.glob("evidence/*.json"),
        ]:
            self.assertNotIn(key_path.name.encode(), f.read_bytes())
            self.assertNotIn(b"opaque key fixture", f.read_bytes())
        with sqlite3.connect(case / "state.sqlite") as db:
            q = json.loads(db.execute("select data from questions").fetchone()[0])
            if passive:
                events = list(db.execute("select kind, result from attempts order by started"))
                calls = [
                    json.loads(line)[1]
                    for line in (folder / "invocations.jsonl").read_text().splitlines()
                ]
                for name in (
                    "code_graph_search",
                    "code_graph_service",
                    "code_graph_evidence",
                    "bitbucket_find_repositories",
                ):
                    self.assertEqual(calls.count(name), 1, calls)
                kinds = [e[0] for e in events]
                self.assertEqual(kinds.count("clone"), 1)
                self.assertEqual(kinds.count("read"), 1)
                self.assertLess(kinds.index("read"), kinds.index("plan"))
                read = json.loads((case / events[kinds.index("read")][1]).read_text())
                self.assertEqual(read["version"], sha)
                self.assertIn('event["created"]', read["out"])
                self.assertEqual(read["intent"]["predictions"], [])
                report = (case / "report.md").read_text()
                self.assertIn("subscription.py", report)
                self.assertIn(sha, report)
                if passive == "no_history":
                    self.assertEqual(q["status"], "частичный")
                    self.assertIsNone(q["decision"])
                    self.assertTrue(q["implementation"], q)
                    self.assertIn("Механизм по коду", report)
                    self.assertIn("`subscription.py:2`", report)
                    self.assertIn("Связь причины с исходной операцией не установлена", report)
                    self.assertIn("Нет записи с SHA попытки", report)
                else:
                    self.assertEqual(q["status"], "установлен", q)
                    self.assertEqual(q["decision"]["kind"], "trace")
                return
            self.assertEqual(q["status"], "установлен", str(q) + run.stdout)
            self.assertEqual((q["operation"], q["attempt"]), ("E42", "A7"))
            roles = {row[0] for row in db.execute("select distinct kind from attempts")}
            self.assertTrue(
                {
                    "memory",
                    "graph",
                    "data",
                    "knowledge",
                    "logs",
                    "speculator",
                    "devil",
                    "code",
                    "test_engineer",
                    "writer",
                }
                <= roles,
                roles,
            )
            clones = list(db.execute("select result from attempts where kind='clone'"))
        self.assertEqual(len(clones), 2 if retry else 1)
        clone = json.loads((case / clones[-1][0]).read_text())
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
        self.assertEqual(calls.count("code_graph_service"), 1)
        self.assertEqual(calls.count("execute_sql"), 1)
        self.assertLess(calls.index("list_tables"), calls.index("execute_sql"))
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
