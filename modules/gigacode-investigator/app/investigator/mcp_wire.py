"""Small MCP client for minimal offline Python installations (stdio and Streamable HTTP)."""

import contextlib
import json
import subprocess
import urllib.error
import urllib.request

MAX_FRAME = 4 * 1024 * 1024


@contextlib.contextmanager
def connection(profile, env, cwd, timeout):
    if profile.get("command"):
        child = subprocess.Popen(
            [profile["command"], *profile.get("args", [])],
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

        def send(message, expect):
            child.stdin.write(json.dumps(message).encode() + b"\n")
            child.stdin.flush()
            if expect:
                while True:
                    line = child.stdout.readline(MAX_FRAME + 1)
                    if not line:
                        raise ConnectionError("MCP закрыл канал")
                    if len(line) > MAX_FRAME:
                        raise ValueError("Превышен размер сообщения MCP")
                    if not line.strip():
                        continue
                    obj = json.loads(line)
                    if obj.get("id") == message["id"] and "method" not in obj:
                        return obj
                    if "id" in obj and "method" in obj:
                        child.stdin.write(
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "id": obj["id"],
                                    "error": {
                                        "code": -32601,
                                        "message": "Unsupported client method",
                                    },
                                }
                            ).encode()
                            + b"\n"
                        )
                        child.stdin.flush()

        try:
            yield send, {}
        finally:
            with contextlib.suppress(BrokenPipeError):
                child.stdin.close()
            child.stdout.close()
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    child.kill()
            child.wait()
    else:

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        opener = urllib.request.build_opener(NoRedirect())
        url = profile.get("httpUrl") or profile["url"]
        headers = {
            **profile.get("headers", {}),
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }

        def send(message, expect):
            req = urllib.request.Request(url, json.dumps(message).encode(), headers=headers)
            with opener.open(req, timeout=timeout) as result:
                if result.headers.get("Mcp-Session-Id"):
                    headers["Mcp-Session-Id"] = result.headers["Mcp-Session-Id"]
                if not expect:
                    return
                if result.headers.get_content_type() == "text/event-stream":
                    data = []
                    size = 0
                    while True:
                        raw = result.readline(MAX_FRAME + 1)
                        if not raw:
                            break
                        size += len(raw)
                        if size > MAX_FRAME:
                            raise ValueError("Слишком большой ответ MCP")
                        line = raw.decode().rstrip("\r\n")
                        if line.startswith("data:"):
                            data.append(line[5:].lstrip(" "))
                        if not line and data:
                            obj = json.loads("\n".join(data))
                            if obj.get("id") == message["id"] and "method" not in obj:
                                return obj
                            data = []
                    raise ConnectionError("Поток MCP закончился без ответа")
                raw = result.read(MAX_FRAME + 1)
                if len(raw) > MAX_FRAME:
                    raise ValueError("Слишком большой ответ MCP")
                return json.loads(raw)

        try:
            yield send, headers
        finally:
            if "Mcp-Session-Id" in headers:
                with contextlib.suppress(OSError):
                    opener.open(
                        urllib.request.Request(url, method="DELETE", headers=headers),
                        timeout=timeout,
                    ).close()


def exchange(cfg, env, cwd, timeout, operation):
    with connection(cfg, env, cwd, timeout) as (send, headers):
        counter = 0

        def call(method, params):
            nonlocal counter
            counter += 1
            r = send({"jsonrpc": "2.0", "id": counter, "method": method, "params": params}, True)
            error = r.get("error")
            if (
                method == "tools/call"
                and r.get("id") == counter
                and isinstance(error, dict)
                and error.get("code") == -32602
            ):
                from .mcp_recovery import validation

                if message := validation(params.get("name"), error.get("message")):
                    raise ValueError("Ошибка инструмента MCP: " + message)
            if r.get("id") != counter or "error" in r or "result" not in r:
                raise ValueError("Ошибка MCP при " + method)
            return r["result"]

        init = call(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "gigacode-investigator", "version": "1"},
            },
        )
        headers["MCP-Protocol-Version"] = init["protocolVersion"]
        send({"jsonrpc": "2.0", "method": "notifications/initialized"}, False)
        tools = []
        params = {}
        seen = set()
        while True:
            page = call("tools/list", params)
            tools.extend(page["tools"])
            cursor = page.get("nextCursor")
            if not cursor:
                break
            if cursor in seen:
                raise ValueError("MCP повторил курсор каталога")
            seen.add(cursor)
            params = {"cursor": cursor}
        request = operation(tools)
        return call("tools/call", request) if request is not None else None
