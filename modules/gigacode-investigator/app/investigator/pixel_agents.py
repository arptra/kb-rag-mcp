"""Pixel Agents hook adapter. Send local workspace and task labels, never the tool arguments."""

import contextlib
import http.client
import json
import os
import queue
import re
import threading
import time
import uuid
from pathlib import Path

from .progress import activity
from .roles import MODEL_ROLES


def targets(folder):
    """Current registry and the legacy single-server fallback used by Pixel Agents."""
    try:
        files = list((folder / "servers").glob("*.json"))
    except OSError:
        files = []
    result = {}
    for path in [*files, folder / "server.json"]:
        if path.name == "server.json" and path.parent == folder and result:
            break
        try:
            server = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(server, dict) or server.get("protocol", 1) != 1:
                continue
            port, token, pid = server["port"], server["token"], server["pid"]
            if type(port) is not int or not 0 < port < 65536 or type(pid) is not int or pid <= 0:
                continue
            if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,1024}", token):
                continue
            result[port] = (pid, token)
        except (OSError, ValueError, KeyError, OverflowError):
            continue
    return result


def live(port, pid):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.4)
    try:
        connection.request("GET", "/api/health")
        response = connection.getresponse()
        data = json.loads(response.read(2048))
        return response.status == 200 and isinstance(data, dict) and data.get("pid") == pid
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def post(port, token, event):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.4)
    try:
        connection.request(
            "POST",
            "/api/hooks/claude",
            json.dumps(event).encode(),
            {
                "Content-Type": "application/json",
                "Authorization": "Bearer " + token,
            },
        )
        response = connection.getresponse()
        return 200 <= response.status < 300
    finally:
        connection.close()


class PixelAgents:
    """Assign each simultaneous worker a seat and preserve ordering off the critical path."""

    def __init__(self, case, folder=None):
        self.folder = (
            folder
            or Path(
                os.environ.get("INVESTIGATE_PIXEL_AGENTS_DIR", Path.home() / ".pixel-agents")
            ).expanduser()
        )
        self.enabled = os.environ.get("INVESTIGATE_PIXEL_AGENTS", "1") != "0"
        self.namespace = uuid.uuid5(uuid.NAMESPACE_URL, str(case))
        self.cwd = str(Path.cwd())
        self.reserved = {}
        self.events = queue.Queue(maxsize=256)
        self.thread = None
        self.closed = threading.Event()
        self.retry_after = 0.0

    def emit(self, seat, name, **fields):
        if not self.enabled or self.closed.is_set():
            return
        if self.thread is None:
            if time.monotonic() < self.retry_after:
                return
            self.retry_after = time.monotonic() + 2
            servers = targets(self.folder)
            if not servers:
                return
            thread = threading.Thread(target=self.deliver, args=(servers,), daemon=True)
            try:
                thread.start()
            except RuntimeError:
                # A process/thread limit must not stop the investigation.
                return
            self.thread = thread
        session_id = str(uuid.uuid5(self.namespace, str(seat)))
        with contextlib.suppress(queue.Full):
            self.events.put_nowait(dict(session_id=session_id, hook_event_name=name, **fields))

    def deliver(self, registry):
        servers = {}
        sessions = {}
        refresh = time.monotonic() + 2
        while not self.closed.is_set() or not self.events.empty():
            try:
                event = self.events.get(timeout=0.1)
            except queue.Empty:
                continue
            if time.monotonic() >= refresh:
                registry = targets(self.folder)
                refresh = time.monotonic() + 2
            if registry is not None:
                for port, (pid, token) in registry.items():
                    if servers.get(port) != token and live(port, pid):
                        servers[port] = token
                        sessions[port] = set()
                registry = None
            sid = event["session_id"]
            for port, token in list(servers.items()):
                try:
                    if sid not in sessions[port]:
                        if event["hook_event_name"] not in {"PreToolUse", "PermissionRequest"}:
                            continue
                        if not post(
                            port,
                            token,
                            dict(
                                session_id=sid,
                                hook_event_name="SessionStart",
                                source="startup",
                                cwd=self.cwd,
                            ),
                        ):
                            del servers[port]
                            continue
                        sessions[port].add(sid)
                    if not post(port, token, event):
                        del servers[port]
                except (OSError, ValueError, http.client.HTTPException):
                    del servers[port]
        for port, token in servers.items():
            for sid in sessions[port]:
                with contextlib.suppress(OSError, ValueError, http.client.HTTPException):
                    post(
                        port,
                        token,
                        dict(session_id=sid, hook_event_name="SessionEnd", reason="exit"),
                    )

    def start(self, aid, q, kind, intent):
        seat = 1
        while seat in self.reserved.values():
            seat += 1
        self.reserved[aid] = seat
        label = "GigaCode · " + activity(q, kind, intent)
        if kind in {
            "read",
            "search",
            "lookup",
            "discover",
            "describe",
            "call",
            "knowledge",
            "graph",
            "data",
            "logs",
        }:
            tool, info = "Read", {"file_path": label}
        elif kind in MODEL_ROLES:
            tool, info = "Write", {"file_path": label}
        else:
            tool, info = "Bash", {"command": label}
        self.emit(seat, "PreToolUse", tool_name=tool, tool_input=info, tool_use_id=aid)

    def finish(self, aid, failed):
        seat = self.reserved.pop(aid)
        self.emit(seat, "PostToolUseFailure" if failed else "PostToolUse", tool_use_id=aid)
        self.emit(seat, "Stop")

    def close(self):
        self.closed.set()
        if self.thread is not None:
            self.thread.join(timeout=1.2)
