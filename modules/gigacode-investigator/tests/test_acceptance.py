import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from itertools import pairwise
from pathlib import Path

from scenario_cli import BUSINESS, INCIDENT_Q, LINE, ROUTE, RULE_Q

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable


def call(args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, timeout=60, **kwargs)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


class Harness:
    def __init__(self, path, *, workers=3, history=True, slow=False, unavailable=False):
        self.base = path
        self.home = path / "cases"
        self.home.mkdir()
        repo = path / "original"
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "subscription.py").write_text("def handle(event, active_from):\n    " + LINE + "\n")
        (repo / "fixture.py").write_text(
            "import json,sys,time\nfrom subscription import handle\n"
            + ("time.sleep(3)\n" if slow else "")
            + 'f=json.load(sys.stdin)\nfor key in ("normal","boundary"):\n    print(key+"="+handle(f[key],f["active_from"]))\n'
            'open("isolated-diagnostic.txt","w").write("only in test clone")\n'
        )
        git(repo, "add", ".")
        git(
            repo,
            "-c",
            "user.name=Acceptance",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "fixture",
        )
        self.sha = git(repo, "rev-parse", "HEAD")
        for folder in ("kb", "graph", "history"):
            (path / folder).mkdir()
        (path / "kb/rule.md").write_text(BUSINESS)
        (path / "graph/routes.txt").write_text("подписка " + ROUTE)
        record = "op=E42 attempt=A7 filter=passed created=09:59 processed=10:01"
        (path / "history/trace.log").write_text(
            record + (" sha=" + self.sha if history else "") + "\n"
        )
        self.ticket = path / "BUG-123.md"
        self.ticket.write_text(RULE_Q + "\n" + INCIDENT_Q + "\nДумаю, виноват фильтр.")
        cli = path / "scenario-cli"
        shutil.copyfile(ROOT / "tests/scenario_cli.py", cli)
        cli.chmod(0o755)
        self.cfg = path / "config.json"
        cfg = {
            "data_mode": "test",  # The fixture and its history live on the same stand.
            "workers": workers,
            "timeout": 1 if slow else 8,
            "rounds": 5,
            "cli": {"command": str(cli), "args": []},
            "sources": {
                "specs": {
                    "kind": "files",
                    "path": str(path / ("missing" if unavailable else "kb")),
                },
                "graph": {"kind": "files", "path": str(path / "graph")},
                "audit": {
                    "kind": "history_files",
                    "path": str(path / "history"),
                    "role": "history",
                },
                "service": {
                    "kind": "git",
                    "url": str(repo),
                    "checks": {"fixture": [PY, "fixture.py"]},
                },
            },
        }
        self.cfg.write_text(json.dumps(cfg))
        self.bin = path / "local bin/investigate"
        r = call(
            [
                PY,
                str(ROOT / "install.py"),
                "--bin-dir",
                str(self.bin.parent),
                "--commands-dir",
                str(path / "commands"),
            ]
        )
        assert r.returncode == 0, r.stderr
        self.base_cmd = [str(self.bin), "--home", str(self.home), "--config", str(self.cfg)]

    def run(self):
        r = call([*self.base_cmd, "run", "--ticket", str(self.ticket)])
        assert r.returncode == 0, r.stderr + r.stdout
        return r.stdout

    @property
    def case(self):
        return next(self.home.iterdir())

    def status(self):
        r = call([*self.base_cmd, "status", self.case.name, "--json"])
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)

    def journal(self):
        with sqlite3.connect(self.case / "state.sqlite") as db:
            db.row_factory = sqlite3.Row
            return [
                (dict(row), json.loads((self.case / row["result"]).read_text()))
                for row in db.execute(
                    "SELECT * FROM attempts WHERE result IS NOT NULL ORDER BY started"
                )
            ]


class Cases(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_early_final_parallel_and_confirmed_incident(self):
        h = Harness(self.base)
        # Current HEAD is fixed, the audit names the historical buggy commit.
        repo = self.base / "original"
        handler = repo / "subscription.py"
        handler.write_text(handler.read_text().replace('event["created"]', 'event["processed"]'))
        git(repo, "add", "subscription.py")
        git(
            repo,
            "-c",
            "user.name=Acceptance",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "fix clock",
        )
        self.assertNotEqual(git(repo, "rev-parse", "HEAD"), h.sha)
        output = h.run()
        self.assertIn("Ранний вывод отклонён", output)
        self.assertIn("Клонирую репозиторий · service", output)
        self.assertIn("Запускаю проверку · service · fixture", output)
        q = h.status()["questions"]
        self.assertEqual(["rule", "incident"], [v["decision"]["kind"] for v in q])
        rows = h.journal()
        lookup = next(r for row, r in rows if row["kind"] == "lookup")
        test = next(r for row, r in rows if row["kind"] == "test")
        wrong = next(r for row, r in rows if row["kind"] == "plan" and "E-never" in r["out"])
        self.assertLessEqual(wrong["end"], lookup["start"])
        self.assertLessEqual(lookup["end"], test["start"])
        self.assertIn("filter=passed", lookup["out"])
        self.assertIn("normal=applied\nboundary=skipped", test["out"])
        self.assertEqual(test["version"], h.sha)
        planning = [(row, r) for row, r in rows if row["kind"] == "plan"]
        self.assertTrue(
            any(
                x["start"] < y["end"] and y["start"] < x["end"] and a["q"] != b["q"]
                for a, x in planning
                for b, y in planning
            )
        )
        points = sorted([(r["start"], 1) for _, r in rows] + [(r["end"], -1) for _, r in rows])
        active = peak = 0
        for _, delta in points:
            active += delta
            peak = max(active, peak)
        self.assertLessEqual(peak, 3)
        self.assertGreaterEqual(peak, 2)
        report = (h.case / "report.md").read_text()
        self.assertIn(h.sha, report)
        self.assertIn(RULE_Q, report)
        self.assertIn(INCIDENT_Q, report)
        self.assertFalse(any(h.case.rglob("isolated-diagnostic.txt")))

    def test_local_only_amend_and_serial(self):
        h = Harness(self.base, history=False, workers=1)
        h.run()
        q = h.status()["questions"][1]
        self.assertEqual(q["status"], "частичный")
        self.assertEqual(q["local"]["kind"], "component")
        self.assertIn("связь с этим инцидентом не установлена", (h.case / "report.md").read_text())
        rows = h.journal()
        for (_, a), (_, b) in pairwise(rows):
            self.assertLessEqual(a["end"], b["start"])
        h.ticket.write_text(h.ticket.read_text().replace("виноват фильтр", "виноват транспорт"))
        r = call([*h.base_cmd, "amend", h.case.name, "--ticket", str(h.ticket)])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(h.status()["questions"][1]["local"]["quote"], q["local"]["quote"])
        self.assertTrue((h.case / "report-v1.md").exists())

    def test_timeout_and_unavailable_source_leave_questions_open(self):
        h = Harness(self.base, slow=True, unavailable=True)
        h.run()
        questions = h.status()["questions"]
        self.assertEqual(["установлен", "частичный"], [q["status"] for q in questions])
        self.assertIsNone(questions[1]["local"])
        rows = [r for row, r in h.journal() if row["kind"] == "test"]
        self.assertEqual([124], [r["code"] for r in rows])
        self.assertGreater(questions[1]["repeats"], 0)
        self.assertTrue(questions[1]["missing"])
        self.assertIn("specs", (h.case / "report.md").read_text())

    def test_process_death_resume_reuses_receipts_and_locks(self):
        h = Harness(self.base)
        marker = self.base / "paused"
        with subprocess.Popen(
            [*h.base_cmd, "run", "--ticket", str(h.ticket)],
            env=dict(os.environ, SCENARIO_PAUSE=str(marker)),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as child:
            # This tests the recovery point, not the speed of the entire investigation.
            # Keep the 20 s stall check. Only a new completed receipt advances it.
            end = time.monotonic() + 90
            stalled = time.monotonic() + 20
            received = 0
            try:
                while not marker.exists() and child.poll() is None:
                    now = time.monotonic()
                    count = sum(1 for _ in h.home.glob("*/evidence/*.json"))
                    if count > received:
                        received, stalled = count, now + 20
                    if now >= min(stalled, end):
                        break
                    time.sleep(0.05)
                self.assertTrue(marker.exists(), f"Review not reached after {received} receipts")
                # Hold the test coordinator at the actual checkpoint. Starting another
                # interpreter must not race the scenario model's one-second pause.
                child.send_signal(signal.SIGSTOP)
                conflict = call([*h.base_cmd, "resume", h.case.name])
                self.assertNotEqual(conflict.returncode, 0)
                self.assertIn("уже работает", conflict.stderr)
                before = [r["id"] for row, r in h.journal() if row["kind"] == "test"]
            finally:
                child.kill()
                child.wait()
        stopped = h.status()
        self.assertEqual(stopped["state"], "прервано")
        self.assertFalse(stopped["active"])
        r = call([*h.base_cmd, "resume", h.case.name])
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(h.status()["questions"][1]["decision"]["kind"], "incident")
        self.assertEqual(before, [r["id"] for row, r in h.journal() if row["kind"] == "test"])
        self.assertEqual(len(before), 1)

    def test_live_status_while_background_worker_is_waiting(self):
        h = Harness(self.base)
        cfg = json.loads(h.cfg.read_text())
        cfg["timeout"] = 20
        h.cfg.write_text(json.dumps(cfg))
        gate = self.base / "release-split"
        started = call(
            [*h.base_cmd, "run", "--ticket", str(h.ticket), "--background"],
            env=dict(os.environ, SCENARIO_RELEASE_SPLIT=str(gate)),
        )
        self.assertEqual(started.returncode, 0, started.stderr)
        self.assertIn("Дело: " + h.case.name, started.stdout)
        log = h.case / "progress.log"
        try:
            until = time.monotonic() + 13
            while "Разбираю жалобу на вопросы · GigaCode · ожидание" not in log.read_text():
                self.assertLess(time.monotonic(), until, log.read_text())
                time.sleep(0.1)
            result = call([*h.base_cmd, "status", "--json", "--wait", "1"])
            self.assertEqual(result.returncode, 0, result.stderr)
            live = json.loads(result.stdout)
            self.assertEqual((live["state"], live["stage"]), ("работает", "Разбор жалобы"))
            self.assertEqual(live["case"], h.case.name)
            self.assertEqual(live["active"][0]["action"], "split")
            self.assertGreaterEqual(live["active"][0]["elapsed_seconds"], 1)
            self.assertIsNone(live["report"])
        finally:
            gate.touch()
        watch = call([*h.base_cmd, "status", "--watch"])
        self.assertEqual(watch.returncode, 0, watch.stderr)
        self.assertIn("Обработано вопросов: 2/2", watch.stdout)
        self.assertIn("Отчёт:", watch.stdout)
        self.assertEqual(h.status()["active"], [])

    def test_background_startup_failure_is_visible(self):
        h = Harness(self.base)
        cfg = json.loads(h.cfg.read_text())
        cfg["cli"]["command"] = str(self.base / "absent-cli")
        h.cfg.write_text(json.dumps(cfg))
        started = call(
            [
                *h.base_cmd,
                "run",
                "--ticket",
                str(h.ticket),
                "--hint",
                "Проверь subscription.py:2",
                "--background",
            ]
        )
        self.assertEqual(started.returncode, 0, started.stderr)
        done = call([*h.base_cmd, "status", "--watch"])
        self.assertEqual(done.returncode, 0, done.stderr)
        status = h.status()
        self.assertEqual(status["state"], "готово")
        self.assertEqual(status["questions"][0]["status"], "частичный")
        self.assertIn("Модель недоступна", (h.case / "progress.log").read_text())
        partial = (h.case / "report.md").read_bytes()
        first = h.journal()
        self.assertTrue(any(row["kind"] == "read" and LINE in r["out"] for row, r in first))
        retry = call([*h.base_cmd, "resume", h.case.name, "--background"])
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(h.journal(), first)
        (self.base / "absent-cli").symlink_to(self.base / "scenario-cli")
        resumed = call([*h.base_cmd, "resume", h.case.name, "--background"])
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        finished = call([*h.base_cmd, "status", "--watch"])
        self.assertIn("Обработано вопросов: 2/2", finished.stdout)
        self.assertEqual((h.case / "report-v1.md").read_bytes(), partial)
        journal = h.journal()
        self.assertEqual(journal[: len(first)], first)
        self.assertEqual({row["epoch"] for row, _ in journal}, {1, 2})
        self.assertEqual(sum(row["kind"] == "test" for row, _ in journal), 1)
        again = call([*h.base_cmd, "resume", h.case.name])
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(h.journal(), journal)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--demo":
        path = Path(sys.argv[2]).resolve()
        path.mkdir(parents=True, exist_ok=False)
        h = Harness(path)
        print(h.run(), end="")
    else:
        unittest.main()
