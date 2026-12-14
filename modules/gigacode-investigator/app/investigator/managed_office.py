"""One local, view-only Pixel Agents process per Investigator home, managed from chat."""

import contextlib
import fcntl
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from .office import demo, web_command
from .pixel_agents import PixelAgents, live, targets
from .store import MODULE

WORKER = (
    "import sys;sys.path.insert(0,sys.argv[1]);"
    "from investigator.managed_office import serve;"
    "serve(sys.argv[2],int(sys.argv[3]))"
)


def take_lock(lock):
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def read_port(stream, directory):
    # Upstream prints a privileged URL. Keep only the loopback port, never log the token.
    for line in stream:
        match = re.search(rb"server running at http://127\.0\.0\.1:(\d+)/", line)
        if match:
            (directory / "port").write_text(match[1].decode("ascii"))


def supervise(server, directory):
    reader = threading.Thread(target=read_port, args=(server.stdout, directory), daemon=True)
    reader.start()
    bridge = None
    try:
        while server.poll() is None and not (directory / "stop").exists():
            if (directory / "demo").exists():
                (directory / "demo").unlink(missing_ok=True)
                if bridge:
                    bridge.close()
                bridge = PixelAgents(f"demo-{os.getpid()}-{time.time_ns()}")
                tick = 0
            if bridge:
                if tick >= 240 or (directory / "end-demo").exists():
                    bridge.close()
                    bridge = None
                else:
                    demo(bridge, tick)
                    tick += 1
            time.sleep(0.25)
    finally:
        if bridge:
            bridge.close()


def serve(folder, fd):
    """The child holds the inherited lock. Only this process can signal its own server."""
    directory = Path(folder)
    with os.fdopen(fd, "a+"):
        try:
            server = subprocess.Popen(
                web_command(),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                supervise(server, directory)
            finally:
                if server.poll() is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(server.pid, signal.SIGTERM)
                    try:
                        server.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(server.pid, signal.SIGKILL)
                        server.wait()
        finally:
            (directory / "port").unlink(missing_ok=True)


def ready(directory):
    path = directory / "port"
    try:
        port = int(path.read_text())
    except (FileNotFoundError, ValueError):
        return None
    # Match the PID declared by the Pixel Agents registry with the live health endpoint.
    folder = Path(os.environ.get("INVESTIGATE_PIXEL_AGENTS_DIR") or Path.home() / ".pixel-agents")
    record = targets(folder.expanduser()).get(port)
    if record and live(port, record[0]):
        return port, record[1]
    return None


def start(directory, lock):
    web_command()  # Check availability before detaching.
    for flag in ("stop", "demo", "end-demo", "port"):
        (directory / flag).unlink(missing_ok=True)
    subprocess.Popen(
        [sys.executable, "-c", WORKER, MODULE, str(directory), str(lock.fileno())],
        pass_fds=(lock.fileno(),),
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def control(home, name, action):
    demonstration = name == "office-demo"
    if action not in (("", "stop") if demonstration else ("", "settings", "stop")):
        raise ValueError(
            "Используйте /office, /office settings, /office stop, /office-demo или /office-demo stop"
        )
    if action != "stop" and os.environ.get("INVESTIGATE_PIXEL_AGENTS") == "0":
        raise ValueError("Передача в Pixel Agents отключена через INVESTIGATE_PIXEL_AGENTS=0")
    directory = home / ".office"
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (directory / "manager.lock").open("a+") as lock:
        free = take_lock(lock)
        if action == "stop":
            if free:
                print("Офис из GigaCode уже остановлен.")
            elif demonstration:
                (directory / "demo").unlink(missing_ok=True)
                (directory / "end-demo").touch()
                print("Демо остановлено. Офис остаётся открытым.")
            else:
                (directory / "stop").touch()
                for _ in range(60):
                    if take_lock(lock):
                        print("Офис остановлен. Расследования продолжаются независимо.")
                        return 0
                    time.sleep(0.1)
                print("Идёт остановка офиса.")
            return 0
        if free:
            start(directory, lock)
    with (directory / "manager.lock").open("a+") as probe:
        for _ in range(100):
            if take_lock(probe):
                raise ValueError(
                    "Pixel Agents не запустился. Проверьте Node.js 20+, npx и доступ к пакету pixel-agents@1.6.0."
                )
            endpoint = ready(directory)
            if endpoint:
                break
            time.sleep(0.1)
        else:
            print(
                f"Офис ещё запускается. Повторите /{name} через несколько секунд. Для отмены /office stop."
            )
            return 0
    port, token = endpoint
    url = f"http://127.0.0.1:{port}/"
    print("Pixel Agents", url)
    if action == "settings":
        from urllib.parse import quote

        # A browser helper might echo its arguments. Keep these out of chat and logs.
        browser = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys,webbrowser; sys.exit(not webbrowser.open(sys.stdin.read()))",
            ],
            input=url + "?token=" + quote(token, safe=""),
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if browser.returncode:
            raise ValueError("Локальный браузер недоступен. Откройте офис в графическом окружении.")
    if demonstration:
        (directory / "end-demo").unlink(missing_ok=True)
        (directory / "demo").touch()
        print("Демо на 60 секунд. Остановить только демо можно через /office-demo stop.")
    print(
        "Для внешних сессий включите Settings → Watch All Sessions через /office settings. Закрыть офис можно через /office stop."
    )
    return 0
