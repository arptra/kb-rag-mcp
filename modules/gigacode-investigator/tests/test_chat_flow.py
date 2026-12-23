"""Install in a disposable project and drive the same hooks a GigaCode session uses."""

import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from test_production import FORBIDDEN, MARKERS, MODEL, ROOT

PROMPT = (
    "Разберись, почему по кредиту платёж отклонён, операция OP-510 попытка A2. "
    "Выгрузка из прода в ./payments.csv"
)
EXPORT = (
    "operation,attempt,loanId,eventId,traceId,fullName,result\n"
    "OP-5100,A2,L-7770,LOCAL-9100,TR-3010,Ложное совпадение,UNRELATED\n"
    "OP-510,A2,L-777,LOCAL-910,TR-301,Иванов,DECLINED\n"
)
ALLOWED = {"kb_search", "code_graph_search", "list_tables", "describe_table", "get_foreign_keys"}


def _facts(folder):
    with closing(sqlite3.connect(folder / "state.sqlite")) as db:
        meta = {k: json.loads(v) for k, v in db.execute("SELECT k,v FROM meta")}
        (question,) = [json.loads(row[0]) for row in db.execute("SELECT data FROM questions")]
        records = []
        for rid, intent, path in db.execute(
            "SELECT id,intent,result FROM attempts WHERE kind='lookup' ORDER BY started"
        ):
            receipt = json.loads((folder / path).read_text())
            records.append(
                {
                    "receipt": rid,
                    "source": json.loads(intent)["source"],
                    "sha256": receipt["version"],
                    "records": receipt.get("record_numbers", []),
                    "rows": [json.loads(line) for line in receipt["out"].splitlines()],
                }
            )
        return {
            "id": folder.name,
            "state": meta["status"],
            "data_mode": meta["config"]["data_mode"],
            "result": question["status"],
            "limitation": question.get("missing") or question.get("reason"),
            "next_step": question.get("next_step"),
            "origin": meta.get("verification", {}).get("origin"),
            "lookups": records,
        }


def exercise(root=ROOT):
    """Return a path-free proof from the installed package, never the developer's settings."""
    root = Path(root).resolve()
    with tempfile.TemporaryDirectory() as work:
        base = Path(work).resolve()
        project, home = base / "тестовый harness", base / "home"
        home.mkdir()
        settings = project / ".gigacode/settings.json"
        settings.parent.mkdir(parents=True)
        cases, calls = home / "cases", base / "calls.jsonl"
        model = base / "model"
        model.write_text(MODEL)
        model.chmod(0o700)
        binary = home / "agent's bin" / "investigate"
        env = {
            "HOME": str(home),
            "PATH": os.environ["PATH"],
            "INVESTIGATE_HOME": str(cases),
            "INVESTIGATE_CLI": str(model),
            "INVESTIGATE_PIXEL_AGENTS": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
        }
        settings.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "mixed": {
                            "command": sys.executable,
                            "args": [str(root / "tests/stand_mcp.py"), str(calls)],
                        }
                    }
                }
            )
        )
        export = project / "payments.csv"
        export.write_text(EXPORT)

        def invoke(command, event=None):
            # shell=True applies only to a validated hook from this temporary installation.
            proc = subprocess.run(
                command,
                shell=event is not None,
                cwd=project,
                env=env,
                timeout=40,
                input=json.dumps(event, ensure_ascii=False) if event else "",
                text=True,
                capture_output=True,
            )
            if proc.returncode:
                raise AssertionError((proc.stdout + proc.stderr)[-1800:])
            return proc.stdout

        invoke(
            [
                sys.executable,
                str(root / "install.py"),
                "--bin-dir",
                str(binary.parent),
                "--chat-project",
                str(project),
            ]
        )
        hooks = json.loads(settings.read_text())["hooks"]

        def hook(event_type, **kwargs):
            (item,) = [item for group in hooks[event_type] for item in group["hooks"]]
            command = item["command"]
            if shlex.split(command) != [str(binary), "chat-hook", "--project", str(project)]:
                raise AssertionError("Unexpected hook command")
            event = dict(
                hook_event_name=event_type,
                session_id="integration-chat",
                cwd=str(project),
                **kwargs,
            )
            return json.loads(invoke(command, event))

        def ask(text):
            response = hook("UserPromptSubmit", submitted_prompt=text, prompt=text)
            output = response.get("hookSpecificOutput", {}).get("additionalContext", "")
            match = re.search(r"(?m)^Дело ([a-z0-9._-]+) · ", output)
            if not match:
                raise AssertionError(f"Hook returned no case ID: {response!r}")
            return match[1], output

        def finish(case_id):
            deadline = time.monotonic() + 95
            while time.monotonic() < deadline:
                summary = invoke([str(binary), "chat-read", case_id])
                state = json.loads(invoke([str(binary), "status", case_id, "--json"]))
                if state["state"] == "готово":
                    if f"Дело {case_id} · готово" not in summary:
                        continue
                    if not state["report"] or not Path(state["report"]).is_file():
                        raise AssertionError("Completed case has no report")
                    hook("Stop")
                    return
                if state["state"] in {"ошибка", "нужен SSH-ключ", "прервано"}:
                    raise AssertionError(summary)
            raise AssertionError("Investigation did not finish in time")

        first, _ = ask(PROMPT)
        finish(first)
        status_id, status = ask("Статус расследования")
        hook("Stop")
        initial = _facts(cases / first)
        initial["status_in_chat"] = status_id == first and f"Дело {first} · готово" in status
        initial["has_scope"] = (
            "## Границы расследования" in (cases / first / "report.md").read_text()
        )
        split = len(calls.read_text().splitlines()) if calls.exists() else 0
        # A fresh verification can only see the immutable copy in the first case.
        export.unlink()
        check, _ = ask("Перепроверь отчёт")
        finish(check)
        verify = _facts(cases / ".verifications" / check)
        history = (
            [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
        )
        result = {
            "prompt": PROMPT,
            "case": initial,
            "verify": verify,
            "calls": history,
            "case_call_count": split,
            "snapshot_sha256": hashlib.sha256(EXPORT.encode()).hexdigest(),
        }
        if str(base) in json.dumps(result, ensure_ascii=False):
            raise AssertionError("Proof contains temporary paths")
        return result


class InstalledChatFlow(unittest.TestCase):
    def test_chat_rechecks_the_same_snapshot_and_never_asks_the_stand_for_history(self):
        proof = exercise()
        case, verify = proof["case"], proof["verify"]
        self.assertTrue(case["status_in_chat"])
        self.assertTrue(case["has_scope"])
        self.assertEqual(case["result"], "частичный")
        self.assertEqual(verify["origin"], case["id"])
        self.assertNotEqual(case["id"], verify["id"])
        self.assertEqual(verify["result"], "unknown")
        for stage in (case, verify):
            self.assertEqual(stage["state"], "готово")
            self.assertEqual(stage["data_mode"], "production")
            self.assertTrue(stage["limitation"])
            self.assertTrue(stage["lookups"])
            for hit in stage["lookups"]:
                self.assertEqual(hit["source"], "attachment-1")
                self.assertEqual(hit["records"], [2])
                self.assertEqual(hit["sha256"], proof["snapshot_sha256"])
                (row,) = hit["rows"]
                self.assertEqual(
                    (row["operation"], row["attempt"], row["result"]), ("OP-510", "A2", "DECLINED")
                )
                self.assertNotIn("fullName", row)
        self.assertTrue(
            {r["receipt"] for r in case["lookups"]}.isdisjoint(
                r["receipt"] for r in verify["lookups"]
            )
        )
        remote = json.dumps(proof["calls"], ensure_ascii=False)
        for marker in [
            *MARKERS,
            "DECLINED",
            "UNRELATED",
            "Ложное совпадение",
            "payments.csv",
            "Разберись",
            "Выгрузка из прода",
        ]:
            self.assertNotIn(marker.casefold(), remote.casefold())
        self.assertFalse(FORBIDDEN.intersection(name for name, args in proof["calls"]))
        self.assertEqual({name for name, args in proof["calls"]}, ALLOWED)
        for name, args in proof["calls"]:
            if name in {"code_graph_search", "kb_search"}:
                self.assertEqual(set(args), {"query"})
                self.assertRegex(args["query"], r"^[а-яёА-ЯЁ ]+$")
            elif name == "list_tables":
                self.assertEqual(args, {})
            else:
                self.assertEqual(args, {"table": "loan_payment"})
        self.assertGreater(proof["case_call_count"], 0)
        self.assertLess(proof["case_call_count"], len(proof["calls"]))
