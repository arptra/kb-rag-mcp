import json
import os
import re
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from test_acceptance import ROOT, Harness, call

sys.path.insert(0, str(ROOT / "app"))
from investigator.access import WAITING
from investigator.office import demo, frame, launch_web
from investigator.pixel_agents import PixelAgents


class Hooks(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != "/api/health":
            self.send_error(404)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"pid": os.getpid()}).encode())

    def do_POST(self):
        if (
            self.path != "/api/hooks/claude"
            or self.headers.get("Authorization") != "Bearer test-token"
        ):
            self.send_error(403)
            return
        self.server.events.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(200)
        self.end_headers()


class Office(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "pixel"
        self.folder.mkdir()
        config = patch.dict(
            os.environ, INVESTIGATE_PIXEL_AGENTS="1", INVESTIGATE_PIXEL_AGENTS_DIR=str(self.folder)
        )
        config.start()
        self.addCleanup(config.stop)

    def listen(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Hooks)
        server.events = []
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.shutdown)
        self.record = dict(protocol=1, port=server.server_port, pid=os.getpid(), token="test-token")
        (self.folder / "servers").mkdir()
        (self.folder / "servers/office.json").write_text(json.dumps(self.record))
        return server.events

    def test_installed_end_to_end(self):
        events = self.listen()
        h = Harness(self.root)
        h.run()
        view = call([*h.base_cmd, "office", "--once"])
        self.assertEqual(view.returncode, 0, view.stderr)
        self.assertIn("готово", view.stdout)
        self.assertIn("report.md", view.stdout)
        self.assertNotIn("\033", view.stdout)
        start = [e for e in events if e["hook_event_name"] == "PreToolUse"]
        self.assertEqual({e["tool_use_id"] for e in start}, {row["id"] for row, _ in h.journal()})
        self.assertIn("Клонирую репозиторий", json.dumps(start, ensure_ascii=False))
        seats = {e["session_id"] for e in start}
        self.assertGreaterEqual(len(seats), 2)
        self.assertLessEqual(len(seats), 3)
        for sid in seats:
            names = [e["hook_event_name"] for e in events if e["session_id"] == sid]
            self.assertEqual(names[0], "SessionStart")
            self.assertEqual(names[-1], "SessionEnd")
            self.assertEqual(names.count("Stop"), names.count("PreToolUse"))

    def test_sanitized_labels_and_failures(self):
        events = self.listen()
        bridge = PixelAgents("private-ticket")
        bridge.start(
            "E1", "Q1", "call", {"action": {"tool": "db_query", "arguments": "private-SQL"}}
        )
        bridge.start("E2", "Q2", "read", {"action": {"path": "/private-key"}})
        bridge.finish("E2", True)
        bridge.finish("E1", False)
        bridge.emit(0, "PermissionRequest")
        bridge.close()
        payload = json.dumps(events, ensure_ascii=False)
        self.assertNotIn("private-", payload)
        self.assertIn("Q1 · db_query", payload)
        self.assertIn("PostToolUseFailure", payload)
        self.assertIn("PermissionRequest", payload)
        self.assertEqual(len({e["session_id"] for e in events}), 3)

    def test_no_delivery_on_pid_mismatch_or_opt_out(self):
        events = self.listen()
        path = self.folder / "servers/office.json"
        path.write_text(json.dumps(dict(self.record, pid=os.getpid() + 1)))
        (path.parent / "bad.json").write_text("{")
        for enabled in ("1", "0"):
            with patch.dict(os.environ, INVESTIGATE_PIXEL_AGENTS=enabled):
                bridge = PixelAgents("case")
                bridge.start("E1", "*", "plan", {})
                bridge.close()
            path.write_text(json.dumps(self.record))
        self.assertFalse(events)

    def test_terminal_animation_and_compact_mode(self):
        bridge = PixelAgents("demo")
        state = demo(bridge, 24)
        bridge.close()
        view = frame(state, 0, 80, 24, True)
        plain = re.sub(r"\033\[[0-9;]+m", "", view)
        for role in ("Граф сервисов", "Аналитик БД", "Логи и аудит"):
            self.assertIn(role, plain)
        self.assertIn("▀", plain)
        self.assertTrue(all(len(line) < 80 for line in plain.splitlines()))
        self.assertNotEqual(view, frame(state, 1, 80, 24, True))
        state.update(state=WAITING, active=[])
        self.assertIn("SSH", frame(state, 5, 50, 12, False))

    @patch("investigator.office.shutil.which", side_effect=[None, "/bin/npx"])
    @patch("investigator.office.os.execv")
    def test_upstream_view_only(self, execute, which):
        launch_web()
        execute.assert_called_once_with(
            "/bin/npx", ["/bin/npx", "--yes", "pixel-agents@1.6.0", "--no-terminal"]
        )
