"""Coordinator-owned SQLite journal. Detached workers can only deliver per-attempt receipts."""

import asyncio
import contextlib
import fcntl
import json
import os
import re
import signal
import sqlite3
import sys
import time
import uuid
from pathlib import Path

from . import boundary, design, diagnosis, experiments, initiative, prompts
from .common import VERSION, digest, dump, read_json, write
from .progress import brief, describe
from .roles import INSTRUCTIONS, PREVIOUS_INSTRUCTIONS
from .sources import response

LEGACY_REV = digest([VERSION, prompts.COMMON, prompts.SPLIT, prompts.PLAN, prompts.REVIEW])[:16]
PREVIOUS_REV = digest([VERSION, prompts.COMMON, PREVIOUS_INSTRUCTIONS])[:16]
ROUTING_REV = digest([VERSION, prompts.COMMON, INSTRUCTIONS])[:16]
EXPERIMENT_REV = digest([VERSION, prompts.COMMON, INSTRUCTIONS, experiments.INSTRUCTION])[:16]
ACTIVE_REV = digest([EXPERIMENT_REV, design.V1_INSTRUCTION, design.V1_GUIDANCE])[:16]
SEARCH_REV = digest([EXPERIMENT_REV, design.INSTRUCTION, design.GUIDANCE])[:16]
ATTACH_REV = digest([SEARCH_REV, design.ATTACH])[:16]
DIAGNOSIS_REV = digest([ATTACH_REV, diagnosis.GUIDANCE, diagnosis.EXTENSION])[:16]
ADAPTIVE_REV = digest([DIAGNOSIS_REV, initiative.GUIDANCE])[:16]
PROMPT_REV = digest([ADAPTIVE_REV, boundary.GUIDANCE])[:16]
MODULE = str(Path(__file__).parent.parent)
WORKER = "import sys;sys.path.insert(0,sys.argv[1]);from investigator.worker import main;main()"


def case_path(home, name):
    # Nested verification journals must not change latest() or memory.rebuild().
    original = home / name
    if not original.is_dir() and re.fullmatch(r"verify-[0-9a-f]{12}", name):
        return home / ".verifications" / name
    return original


class Case:
    def __init__(self, path, workers=1, *, create=False):
        self.path = path
        if not create and not (path / "state.sqlite").is_file():
            raise ValueError("Расследование не найдено")
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(path / "state.sqlite", isolation_level=None, timeout=15)
        self.db.row_factory = sqlite3.Row
        if create:
            self.db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
                CREATE TABLE questions (id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE attempts (
                    id TEXT PRIMARY KEY, tag TEXT UNIQUE NOT NULL, epoch INTEGER,
                    q TEXT, kind TEXT, intent TEXT, started REAL, deadline REAL, result TEXT
                );
            """)
        self.slots = asyncio.Semaphore(workers)
        self.deadline = 0
        self.ssh_key = None
        self.office = None

    @contextlib.contextmanager
    def lock(self, inherited=None):
        path = self.path / "coordinator.lock"
        with open(path, "a+") if inherited is None else os.fdopen(inherited, "a+") as lock:
            if inherited is not None and not os.path.samestat(os.fstat(inherited), path.stat()):
                raise ValueError("Блокировка не относится к этому делу")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Для этого дела уже работает координатор") from None
            yield lock

    def owned(self):
        try:
            with open(self.path / "coordinator.lock", "rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except FileNotFoundError:
            pass
        return False

    def get(self, k, default=None):
        row = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, k, v):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, dump(v)))

    def questions(self):
        return [
            json.loads(r[0]) for r in self.db.execute("SELECT data FROM questions ORDER BY rowid")
        ]

    def save(self, q):
        self.db.execute(
            "INSERT INTO questions VALUES (?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
            (q["id"], dump(q)),
        )

    def rows(self, q=None):
        rows = self.db.execute(
            "SELECT * FROM attempts WHERE epoch=? ORDER BY started", (self.get("epoch"),)
        )
        return [r for r in rows if q is None or r["q"] in {"*", q}]

    def receipt(self, row):
        if not row or not row["result"]:
            return None
        return read_json(self.path / row["result"])

    def output(self, msg):
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        with (self.path / "progress.log").open("a", encoding="utf-8") as log:
            print(line, file=log)
        print(line, flush=True)

    def event(self, q, msg):
        text = ("" if q == "*" else f"{q} · ") + brief(msg, 400)
        self.put("last_event", {"time": time.time(), "text": text})
        self.output(text)

    def stage(self, label):
        self.put("stage", {"label": label, "since": time.time()})
        self.event("*", label)

    def complete(self, row):
        file = self.path / "evidence" / (row["id"] + ".json")
        payload = read_json(file)
        if payload["id"] != row["id"]:
            raise ValueError("Нарушена идентичность результата")
        self.db.execute(
            "UPDATE attempts SET result=? WHERE id=? AND result IS NULL",
            (str(file.relative_to(self.path)), row["id"]),
        )
        return payload

    async def recover(self):
        for row in self.rows():
            if row["result"]:
                continue
            receipt = self.path / "evidence" / (row["id"] + ".json")
            # An inherited flock covers fork, exec, and delivery across coordinator death.
            with open(receipt.with_suffix(".lock"), "a+") as guard:
                while not receipt.exists():
                    try:
                        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.time() > row["deadline"] + 3:
                            break
                        await asyncio.sleep(0.2)
                if receipt.exists():
                    self.complete(row)
                else:
                    unknown = receipt.with_suffix(".unknown.json")
                    r = response(
                        code=75,
                        err="Исход прерванной попытки неизвестен; автоматический повтор исключён",
                    )
                    write(
                        unknown, dump(dict(r, id=row["id"], start=row["started"], end=time.time()))
                    )
                    self.db.execute(
                        "UPDATE attempts SET result=? WHERE id=? AND result IS NULL",
                        (str(unknown.relative_to(self.path)), row["id"]),
                    )

    async def attempt(self, q, tag, kind, intent, job):
        tag = f"{self.get('epoch')}:{q}:{tag}"
        async with self.slots:
            row = self.db.execute("SELECT * FROM attempts WHERE tag=?", (tag,)).fetchone()
            if row:
                return self.receipt(row)
            aid = "E" + uuid.uuid4().hex[:12]
            receipt = self.path / "evidence" / (aid + ".json")
            receipt.parent.mkdir(exist_ok=True)
            now = time.time()
            cfg = self.get("config")
            resources = self.get("resources", {})
            if resources.get("epoch") != self.get("epoch"):
                resources = dict(epoch=self.get("epoch"), calls=len(self.rows()), input_bytes=0)
            size = 0
            if job.get("type") == "model":
                from .worker import model_input

                size = len(
                    (
                        model_input(
                            job["role"], job["payload"], job.get("legacy"), job.get("previous")
                        )
                        + "\n"
                    ).encode()
                )
            # No await between admission and persistence. This also fences simultaneous workers.
            denied = (
                "calls"
                if resources["calls"] >= cfg.get("case_calls", 4096)
                else "tokens"
                if size and resources["input_bytes"] + size > cfg.get("case_input_bytes", 134217728)
                else ""
            )
            if denied:
                if self.get("resource_stop") != denied:
                    self.put("resource_stop", denied)
                    self.event(
                        q,
                        "Остановлен запуск · исчерпан общий бюджет "
                        + ("вызовов" if denied == "calls" else "входа модели"),
                    )
                return dict(
                    response(code=78, err="Исчерпан общий бюджет дела"),
                    id="",
                    intent=intent,
                    start=now,
                    end=now,
                )
            resources["calls"] += 1
            resources["input_bytes"] += size
            self.put("resources", resources)
            limit = cfg.get("clone_timeout", cfg["timeout"]) if kind == "clone" else cfg["timeout"]
            timeout = min(float(limit), max(0.0, self.deadline - now))
            self.db.execute(
                "INSERT INTO attempts VALUES (?,?,?,?,?,?,?,?,NULL)",
                (aid, tag, self.get("epoch"), q, kind, dump(intent), now, now + timeout),
            )
            detail = describe(kind, intent)
            self.event(q, detail)
            if self.office:
                self.office.start(aid, q, kind, intent)
            job = dict(job, id=aid, timeout=timeout, receipt=str(receipt), intent=intent)
            # Hold guard before spawning and pass the same open-file description to the child.
            with open(receipt.with_suffix(".lock"), "a+") as guard:
                fcntl.flock(guard, fcntl.LOCK_EX)
                child = None
                try:
                    if timeout <= 0:
                        raise TimeoutError
                    child = await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-c",
                        WORKER,
                        MODULE,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                        start_new_session=True,
                        pass_fds=(guard.fileno(),),
                    )
                    await asyncio.wait_for(child.communicate(dump(job).encode()), timeout + 1)
                except (TimeoutError, OSError):
                    pass
                finally:
                    if child and child.returncode is None:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(child.pid, signal.SIGTERM)
                        try:
                            await asyncio.wait_for(child.wait(), 5)
                        except TimeoutError:
                            with contextlib.suppress(ProcessLookupError):
                                os.killpg(child.pid, signal.SIGKILL)
                        await child.wait()
                if not receipt.exists():
                    r = response(
                        code=124, err="Время истекло или исполнитель прерван; результат неизвестен"
                    )
                    write(receipt, dump(dict(r, start=now, end=time.time(), id=aid)))
            row = self.db.execute("SELECT * FROM attempts WHERE id=?", (aid,)).fetchone()
            result = self.complete(row)
            if self.office:
                self.office.finish(aid, bool(result["code"]))
            outcome = "Готово" if not result["code"] else f"Ошибка {result['code']}"
            error = " · " + brief(result["error"]) if result["error"] else ""
            self.event(
                q, f"{outcome} · {detail} · {result['end'] - result['start']:.1f} с · {aid}{error}"
            )
            return result
