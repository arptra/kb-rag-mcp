"""Exercise the shell actions in the rendered commands, without a model or external network."""

import os
import re
import shlex
import sys
import tempfile
import time
import unittest
from pathlib import Path

from test_acceptance import ROOT, Harness, call

SERVER = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer

root = Path(os.environ["INVESTIGATE_PIXEL_AGENTS_DIR"])
root.mkdir(exist_ok=True)
assert "--no-terminal" in sys.argv
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"pid":os.getpid()}).encode())

    def do_POST(self):
        event=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        with (root / "events").open("a") as f:
            print(event["hook_event_name"], file=f)
        self.send_response(200)
        self.end_headers()

server=HTTPServer(("127.0.0.1",0), Handler)
port=server.server_port
(root / "server.json").write_text(json.dumps({"port":port,"pid":os.getpid(),"token":"only-local-token"}))
print(f"  Pixel Agents server running at http://127.0.0.1:{port}/?token=only-local-token",flush=True)
server.serve_forever()
"""


class Slash(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "new user's profile"
        self.home.mkdir()
        self.commands = self.home / "giga/commands"
        self.app = self.home / ".local/bin/investigate"
        self.registry = self.home / "pixel"
        self.env = dict(
            os.environ,
            HOME=str(self.home),
            PYTHON=sys.executable,
            GIGACODE_HOME=str(self.commands.parent),
            INVESTIGATE_PIXEL_AGENTS="1",
            INVESTIGATE_PIXEL_AGENTS_DIR=str(self.registry),
            INVESTIGATE_HOME=str(self.home / "cases"),
            INVESTIGATE_CONFIG=str(self.home / "config.json"),
            PATH=str(self.home) + os.pathsep + os.environ["PATH"],
        )
        for key in (
            "INVESTIGATE_CLI",
            "INVESTIGATE_COMMANDS_DIR",
            "KB_GIGACODE_COMMAND",
            "QWEN_HOME",
            "INVESTIGATE_MCP_SETTINGS",
            "INVESTIGATE_SSH_KEY",
        ):
            self.env.pop(key, None)
        self.execute([str(ROOT / "install.sh")])

    def execute(self, argv, code=0):
        r = call(argv, env=self.env, cwd=self.home)
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def slash(self, name, args="", code=0):
        text = (self.commands / (name + ".md")).read_text()
        self.assertIn("<!-- gigacode-investigator -->", text)
        (line,) = re.findall(r"^!(?:\{)(.*)\}$", text, re.M)
        argv = shlex.split(line.replace("{{args}}", shlex.quote(args)))
        self.assertEqual(argv[0], str(self.app))
        return self.execute(argv, code)

    def test_generated_commands_work_with_literal_arguments(self):
        self.assertEqual(
            {p.stem for p in self.commands.glob("*.md")},
            {
                "investigate",
                "office",
                "office-demo",
                "investigate-status",
                "investigate-memory",
                "investigate-feedback",
                "investigate-report",
                "investigate-verify",
                "investigate-update",
            },
        )
        self.assertIn("нет сохранённых стратегий", self.slash("investigate-memory"))
        self.assertIn("нет сохранённых стратегий", self.slash("investigate-memory", "rebuild"))
        self.assertIn("совпадает", self.slash("investigate-update", "check"))
        self.assertIn("ещё нет дел", self.slash("investigate-report", code=2))
        self.slash("investigate-report", "Q1; touch injected", 2)
        self.assertIn("ещё нет дел", self.slash("investigate-verify", code=2))
        self.slash("investigate-verify", "Q1; touch injected", 2)
        self.slash("investigate-verify", "--help", 2)
        self.assertIn("ещё нет дел", self.slash("investigate-status", code=2))
        self.assertIn("не найдено", self.slash("investigate-status", "old-case", 2))
        self.slash("investigate-status", "Q1; touch injected", 2)
        self.slash("investigate-memory", "--help", 2)
        self.assertFalse((self.home / "injected").exists())

    def test_status_and_memory_read_the_harness(self):
        work = self.home / "harness"
        work.mkdir()
        h = Harness(work)
        self.env.update(INVESTIGATE_CONFIG=str(h.cfg), INVESTIGATE_HOME=str(h.home))
        self.execute([str(self.app), "run", "--ticket", str(h.ticket)])
        status = self.slash("investigate-status")
        self.assertIn(h.case.name, status)
        self.assertIn("готово", status)
        self.assertIn("report.md", self.slash("investigate-status", h.case.name))
        self.assertIn("подтверждено", self.slash("investigate-memory"))
        self.slash("investigate-feedback", "latest Q5 пример", 2)
        self.slash("investigate-feedback", "latest Q1 token=private", 2)
        self.slash("investigate-feedback", "latest Q1 запись ORD-1943", 2)
        tip = "Проверь PaymentHandler через граф"
        self.assertIn(h.case.name, self.slash("investigate-feedback", "latest Q2 " + tip))
        self.assertIn(tip, self.slash("investigate-memory", "rebuild"))
        self.assertIn("удалена", self.slash("investigate-feedback", h.case.name + " Q2 forget"))
        self.assertNotIn(tip, self.slash("investigate-memory", "rebuild"))

    def test_add_missing_commands_and_refuse_foreign_names(self):
        for file in self.commands.glob("*.md"):
            if file.stem != "investigate":
                file.unlink()
        office = self.commands / "office.md"
        office.write_text("custom office")
        self.execute([str(ROOT / "update.sh")], 2)
        self.assertEqual(office.read_text(), "custom office")
        self.assertEqual(len(list(self.commands.iterdir())), 2)
        office.unlink()
        self.assertIn("/office-demo", self.execute([str(ROOT / "update.sh"), "--check"], 1))
        self.assertFalse(office.exists())
        cli = self.home / "cli"
        cli.write_bytes((ROOT / "tests/scenario_cli.py").read_bytes())
        cli.chmod(0o755)
        self.env["INVESTIGATE_CLI"] = str(cli)
        self.assertIn("Команды:", self.execute([str(ROOT / "update.sh")]))
        self.assertIn("Smoke: OK", self.slash("investigate-update", str(ROOT)))
        self.assertTrue(office.is_file())

    def test_background_demo_reuses_server_and_stops(self):
        fake = self.home / "pixel-agents"
        fake.write_text(SERVER)
        fake.chmod(0o755)
        self.addCleanup(self.slash, "office", "stop")
        output = self.slash("office-demo")
        self.assertNotIn("only-local-token", output)
        url = re.search(r"http://127.0.0.1:\d+/", output).group()
        self.assertIn(url, self.slash("office"))
        events = self.registry / "events"
        for _ in range(60):
            if events.exists() and "PreToolUse" in events.read_text():
                break
            time.sleep(0.1)
        self.assertIn("PreToolUse", events.read_text())
        self.slash("office-demo", "stop")
        self.assertIn(url, self.slash("office"))
        self.assertIn("Офис остановлен", self.slash("office", "stop"))
        self.assertIn("уже остановлен", self.slash("office", "stop"))
        self.assertFalse(list((self.home / "cases").glob("*/state.sqlite")))
        self.assertFalse((self.home / "cases/.office/port").exists())
