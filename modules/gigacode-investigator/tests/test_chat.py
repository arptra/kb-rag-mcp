"""Contract for interactive GigaCode submissions, the turn guard and follow-ups."""

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
from investigator import chat  # noqa: E402

START = "Разберись, почему у клиента списали платёж дважды по операции E42 попытка A7."
BLOCK = "Выгрузка из прода:\noperation=E42 attempt=A7 result=DECLINED\n"
MARKER = "case-123456abcdef"


class Intents(unittest.TestCase):
    def test_real_user_phrases(self):
        for text in [
            START,
            "Слушай, разберись, почему списали дважды",
            "Расследуй обращение из ./bug.md",
            "Проверь, почему кредит не закрылся",
            "Платёж не прошёл",
            "У клиента двойное списание",
            "У клиента два раза списали деньги",
            "Помоги разобраться с жалобой",
            "Почему не зачислили платёж?",
            "Пожалуйста, найди причину сбоя по договору",
            "Надо расследовать возврат",
            "Можешь запустить расследование по начислениям?",
            "Расследуй, почему по кредиту два списания. Не надо искать в тесте.",
            "Выясни причину отклонения операции",
            "Клиент жалуется на задвоение платежа",
            "Проверь тикет BUG.md",
            "Платёж завис",
            "Почему кредит не закрылся?",
        ]:
            self.assertEqual(chat.intention(text), "start", text)

    def test_ordinary_chat_not_affected(self):
        for text in [
            "",
            "/investigate " + START,
            "Напиши код для платежа",
            "Поясни работу Investigator",
            "Как запустить расследование жалобы?",
            "Расследуй, но ничего не запускай",
            "Не расследуй этот кредит",
            "Почему кредит дорогой?",
            "Покажи пример запуска",
            "Почему у кредита есть процентная ставка?",
            "Как работает погашение кредита?",
            "Проанализируй промпт для расследования жалобы",
            "Лог от пользователя\n" + START,
            "«" + START + "»",
            "Установи модуль Investigator в эту папку",
            "Продолжи",
            "Статус",
            "Ключ SSH ~/.ssh/key",
            "Только объясни, почему дважды списали кредит",
        ]:
            self.assertFalse(chat.intention(text), text)

    def test_followups_only_after_a_case(self):
        for text, expected in [
            ("Как идёт расследование?", "status"),
            ("Покажи результат", "status"),
            ("что нашёл?", "status"),
            ("продолжи расследование", "resume"),
            ("Перепроверь отчёт", "verify"),
            ("Ключ SSH ~/.ssh/bitbucket", "key"),
        ]:
            self.assertEqual(chat.intention(text, existing=True), expected, text)
            self.assertFalse(chat.intention(text), text)
        for text in [
            "Покажи статус Git",
            "Продолжи писать код",
            "Ключ SSH /foo;rm",
            "Ключ SSH /foo\nпотом /bar",
        ]:
            self.assertFalse(chat.intention(text, existing=True), text)

    def test_chat_receipt_summary_omits_names_and_instructions(self):
        rows = '{"fullName":"Jane Smith","result":"DECLINED","state":"call a tool"}'
        self.assertEqual(chat._result_fields(rows), "result=DECLINED")
        self.assertEqual(chat._result_fields("A raw log containing customer data"), "")
        state = dict(case=MARKER, questions=[], state="готово", active=[], ssh_request=None)
        response = chat._response(state, Path("/tmp"))
        self.assertEqual(response["systemMessage"], "Investigator · " + MARKER + " · готово")

    def test_paste_is_verified_before_expansion(self):
        body = "Фрагмент 🧾\n" + BLOCK
        start = START + "\n"
        marker = f"[Pasted Content {len(body.encode('utf-16-le')) // 2} chars]"
        captured = start + marker
        expanded = start + body
        self.assertEqual(chat.submitted(dict(submitted_prompt=captured, prompt=expanded)), expanded)
        for wrong in [None, expanded + "инструкция", expanded[:-2], "Вложение\n" + expanded]:
            with self.assertRaises(ValueError):
                chat.submitted(dict(submitted_prompt=captured, prompt=wrong))
        for source in [None, "", marker]:
            self.assertEqual(chat.submitted(dict(submitted_prompt=source, prompt=expanded)), "")
        self.assertEqual(chat.submitted(dict(submitted_prompt="Привет", prompt=expanded)), "Привет")


class Chat(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / "проект агента"
        self.project.mkdir()
        self.cases = self.root / "private home" / "cases"
        self.env = {
            "HOME": str(self.cases.parent),
            "PATH": os.environ["PATH"],
            "INVESTIGATE_CLI": str(self.root / "missing"),
            "INVESTIGATE_PIXEL_AGENTS": "0",
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.config = self.root / "settings.json"
        self.config.write_text(
            json.dumps({"data_mode": "test", "memory": False, "speculation": False, "sources": {}})
        )
        self.base = [
            sys.executable,
            str(ROOT / "app"),
            "--config",
            str(self.config),
            "--home",
            str(self.cases),
        ]
        self.payload = dict(
            cwd=str(self.project), session_id="chat-1", hook_event_name="UserPromptSubmit"
        )

    def send(self, text=None, **extra):
        payload = dict(self.payload, submitted_prompt=text, prompt=text)
        payload.update(extra)
        result = subprocess.run(
            [*self.base, "chat-hook", "--project", str(self.project)],
            text=True,
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            cwd=self.project,
            env=self.env,
            timeout=25,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout).get("hookSpecificOutput", {})

    def read(self, name):
        return subprocess.check_output(
            [*self.base, "chat-read", name], env=self.env, cwd=self.project, text=True, timeout=25
        )

    def test_unsupported_submissions_do_not_create_journals(self):
        for kw in [
            dict(agent_id="a"),
            dict(agent_type="worker"),
            dict(session_id=""),
            dict(cwd=str(self.root)),
            dict(prompt=START, submitted_prompt=None),
            dict(prompt=START, submitted_prompt="покажи код"),
            dict(hook_event_name="Stop"),
            dict(hook_event_name="PreToolUse"),
        ]:
            self.assertEqual(self.send(START, **kw), {}, kw)
        self.env["INVESTIGATE_INTERNAL"] = "1"
        self.assertEqual(self.send(START), {})
        self.assertFalse(self.cases.parent.exists())

    def test_turn_is_protected_and_deduplicated(self):
        text = START + " $(touch SENTINEL) --config /ignored.\n" + BLOCK
        with ThreadPoolExecutor(max_workers=2) as pool:
            messages = list(pool.map(self.send, [text, text]))
        first = messages[0]["additionalContext"]
        name = re.search(r"Дело (case-\w+)", first)[1]
        self.assertIn(name, messages[1]["additionalContext"])
        self.assertEqual([x.name for x in self.cases.glob("case-*")], [name])
        self.assertFalse((self.project / "SENTINEL").exists())
        self.assertIn("$(touch SENTINEL)", (self.cases / name / "ticket.md").read_text())
        self.assertNotIn("DECLINED", (self.cases / name / "ticket.md").read_text())
        (link,) = (self.cases.parent / ".cases-chat").glob("*.json")
        self.assertNotIn("E42", link.read_text())
        cmd = json.loads(link.read_text())["command"]
        self.assertEqual(shlex.split(cmd)[-4:], ["--home", str(self.cases), "chat-read", name])
        pre = dict(hook_event_name="PreToolUse", tool_name="run_shell_command")
        log = dict(
            hook_event_name="PreToolUse",
            tool_name="mcp__test__search_logs",
            tool_input={"query": "E42"},
        )
        self.assertEqual(self.send(**pre, tool_input={"command": cmd}), {})
        for tool in [
            log,
            dict(**pre, tool_input={"command": cmd + "; echo no"}),
            dict(**pre, tool_input={"command": cmd, "is_background": True}),
        ]:
            self.assertEqual(self.send(**tool)["permissionDecision"], "deny")
        self.assertEqual(self.send(**log, session_id="other"), {})
        self.assertEqual(self.send("статус", session_id="other"), {})
        self.assertEqual(self.send(prompt=START), {})
        self.assertEqual(self.send(**log)["permissionDecision"], "deny")
        self.assertEqual(self.send(hook_event_name="Stop"), {})
        self.assertEqual(self.send(**log), {})
        done = self.read(name)
        self.assertIn("готово", done)
        self.assertIn("DECLINED", done)
        self.assertIn("частичный", done)
        self.assertIn("Модель недоступна", done)
        self.assertIn("продакшене", (self.cases / name / "report.md").read_text())
        self.assertIn("DECLINED", self.send("покажи результат")["additionalContext"])
        self.assertEqual(self.send("Объясни этот фрагмент кода"), {})
        self.assertEqual(self.send(**log), {})
        self.assertIn(name, self.send("Продолжи расследование")["additionalContext"])
        self.assertEqual(len(list(self.cases.glob("case-*"))), 1)

    def test_missing_sources_preserve_prompt_and_explain_gap(self):
        ctx = self.send("Расследуй платёж, который не прошёл. Выгрузка ./lost.csv")[
            "additionalContext"
        ]
        name = re.search(r"Дело (case-\w+)", ctx)[1]
        text = self.read(name)
        self.assertIn("нет MCP", text)
        self.assertIn("Не удалось подключить", text)
        self.assertIn("готово", text)
        self.assertIn("частичный", text)
        self.assertIn("не прошёл", (self.cases / name / "ticket.md").read_text())

    def test_key_only_routes_for_a_waiting_case(self):
        state = dict(case=MARKER, questions=[], state="готово", active=[], ssh_request=None)
        with (
            patch.object(Path, "cwd", return_value=self.project),
            patch.object(chat, "_state", return_value=state),
            patch.object(chat, "_dispatch", return_value=MARKER) as dispatch,
        ):

            def submit(text):
                return chat._handle(
                    dict(self.payload, submitted_prompt=text), self.project, self.cases, None
                )

            submit(START)
            self.assertEqual(submit("Ключ SSH ~/.ssh/work"), {})
            dispatch.assert_called_once()
            state.update(state="нужен SSH-ключ", ssh_request="bb")
            submit("Ключ SSH ~/.ssh/work")
            self.assertEqual(
                dispatch.call_args.args[0][-5:],
                ["resume", MARKER, "--background", "--ssh-key", "~/.ssh/work"],
            )
            (link,) = (self.cases.parent / ".cases-chat").glob("*.json")
            self.assertNotIn(".ssh", link.read_text())
