"""Code requests stay attached to the current chat's original investigation."""

import json
import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
from investigator import chat  # noqa: E402

ORIGINAL = "case-123456abcdef"
VERIFY = "verify-000000000abc"
START = "Разберись, почему по кредиту отклонили платёж"


class Request(unittest.TestCase):
    def test_code_can_be_mandatory_in_an_initial_ticket(self):
        for text in [
            "Посмотри код, почему платёж отклонён?",
            "Расследуй двойное списание. Обязательно посмотри код LoanApi.decideLoan",
            "Изучи исходники по жалобе",
            START + ". Обязательно прочитай код PaymentFlow.",
            START + " и посмотри код",
            START + "\nПроверь в коде обработчик reject().",
        ]:
            self.assertTrue(chat.requires_code(text), text)
            self.assertEqual(chat.intention(text), "start", text)

    def test_follow_up_needs_an_existing_case(self):
        for text in [
            "Посмотри код",
            "Нужно код смотреть",
            "Надо исходники проверить",
            "Смотри еще LoanService.java",
            "Посмотри метод LoanApi.submitApplication",
            "Склонируй репозиторий PAY/loans",
            "Проверь ещё DebitHandler",
            "Смотри код",
            "Посмотри по коду",
            "Посмотри, пожалуйста, код",
            "Пожалуйста, прочитай исходный код",
            "По этому делу проверь реализацию PaymentHandler",
            "А теперь посмотри в коде",
            "Продолжи расследование и обязательно изучи исходники",
            "Продолжи. Прочти код.",
            "По Q1 проверь код",
            "Q2: посмотри код",
        ]:
            self.assertTrue(chat.requires_code(text), text)
            self.assertEqual(chat.intention(text, existing=True), "code", text)
            self.assertFalse(chat.intention(text), text)

    def test_keep_ordinary_chat_and_quoted_instructions_out(self):
        for text in [
            "Не смотри код",
            "Посмотри код ошибки",
            "Проверь код подтверждения",
            "Посмотри код в моём PR",
            "Проверь код и исправь функцию",
            "Посмотри код Investigator",
            "Пример промпта: посмотри код",
            "Почему ты не посмотрел код?",
            "«Посмотри код»",
            "SELECT 'Посмотри код'",
            "Лог\n> Посмотри код",
            "Контекст\n```text\nПосмотри код\n```",
            "Разбери текст «Проверь код. Посмотри исходники»",
            "Напиши код для платежа",
        ]:
            self.assertFalse(chat.requires_code(text), text)
            self.assertFalse(chat.intention(text, existing=True), text)
        self.assertFalse(chat.intention("Из журнала\nПосмотри код", existing=True))

    def test_foreign_project_and_unrelated_verification_are_refused_before_resume(self):
        from investigator.store import Case

        with tempfile.TemporaryDirectory() as work:
            home = Path(work).resolve() / "cases"
            project = Path.cwd().resolve()
            for name in [ORIGINAL, VERIFY]:
                c = Case(home / name, create=True)
                try:
                    c.put("chat_project", str(project.parent))
                    if name == VERIFY:
                        c.put("verification", {"origin": "unrelated"})
                finally:
                    c.db.close()
                folder = home.parent / ".cases-chat"
                folder.mkdir(exist_ok=True)
                sid = "another"
                key = chat.digest([str(project), sid])
                (folder / (key + ".json")).write_text(
                    json.dumps(dict(case=name, original=ORIGINAL))
                )
                with (
                    patch.dict(os.environ, INVESTIGATE_INTERNAL="0"),
                    patch.object(chat, "_dispatch") as dispatch,
                    self.assertRaisesRegex(ValueError, "проекту"),
                ):
                    chat._handle(
                        dict(
                            session_id=sid,
                            cwd=str(project),
                            hook_event_name="UserPromptSubmit",
                            submitted_prompt="Посмотри код",
                        ),
                        project,
                        home,
                        None,
                    )
                dispatch.assert_not_called()


class Routing(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "cases"
        self.project = Path.cwd().resolve()
        self.profile = self.home.parent / "profile.json"
        self.states = {ORIGINAL: "готово", VERIFY: "готово"}
        self.enterContext(patch.dict(os.environ, INVESTIGATE_INTERNAL="0"))
        self.enterContext(patch.object(chat, "_state", side_effect=self.state))
        self.dispatch = self.enterContext(patch.object(chat, "_dispatch", return_value=ORIGINAL))
        self.submit(START)
        self.dispatch.reset_mock()

    def state(self, home, name, *, project, original):
        self.assertEqual(project, self.project)
        self.assertEqual(original, ORIGINAL)
        return dict(
            case=name,
            state=self.states[name],
            questions=[
                dict(
                    id="Q1",
                    status="частичный",
                    code_status="Файл App.java",
                    code_progress="Проверен вызов debit",
                    code_gap="Нет SHA",
                )
            ],
            active=[],
        )

    def submit(self, text, sid="this"):
        result = chat._handle(
            dict(
                session_id=sid,
                cwd=str(self.project),
                hook_event_name="UserPromptSubmit",
                submitted_prompt=text,
                prompt="Расследуй другое обращение",
            ),
            self.project,
            self.home,
            self.profile,
        )
        return result.get("hookSpecificOutput", {}).get("additionalContext", "")

    def link(self):
        (link,) = self.home.parent.glob(".cases-chat/*.json")
        return json.loads(link.read_text())

    def test_single_literal_request_for_live_coordinator(self):
        self.states[ORIGINAL] = "работает"
        text = "По Q1 посмотри код LoanHandler --config /tmp/fake token=hidden"
        self.assertFalse(self.submit(text, "other"))
        result = self.submit(text)
        self.assertIn(ORIGINAL, result)
        self.assertIn("Файл App.java", result)
        self.assertIn("Проверен вызов debit", result)
        self.assertIn("Нет SHA", result)
        self.submit(text)
        self.dispatch.assert_called_once_with(
            [
                "--home",
                str(self.home),
                "--config",
                str(self.profile),
                "resume",
                ORIGINAL,
                "--background",
                "--read-code=" + text.replace("hidden", "[скрыто]"),
            ],
            self.project,
        )
        session = self.link()
        self.assertNotIn("LoanHandler", str(session))
        self.assertEqual(shlex.split(session["command"])[-2:], ["chat-read", ORIGINAL])

    def test_wait_for_active_verification_then_return_to_original(self):
        self.dispatch.return_value = VERIFY
        self.states[VERIFY] = "работает"
        self.submit("Перепроверь отчёт")
        self.dispatch.reset_mock()
        result = self.submit("Посмотри код")
        self.assertIn("Дождитесь", result)
        self.assertIn(VERIFY, result)
        self.dispatch.assert_not_called()
        self.assertEqual(shlex.split(self.link()["command"])[-1], VERIFY)
        self.states[VERIFY] = "готово"
        result = self.submit("Посмотри код")
        self.assertIn(ORIGINAL, result)
        self.assertNotIn(VERIFY, result)
        self.assertEqual(
            self.dispatch.call_args.args[0][-4:],
            ["resume", ORIGINAL, "--background", "--read-code=Посмотри код"],
        )
        self.assertEqual(self.link()["case"], ORIGINAL)
        self.assertIn(ORIGINAL, self.submit("Статус"))

    def test_no_second_incident_during_active_work(self):
        (self.home / ORIGINAL).mkdir(parents=True)
        (self.home / ORIGINAL / "state.sqlite").touch()
        self.states[ORIGINAL] = "работает"
        self.assertIn("Новое дело не запущено", self.submit("Расследуй новый инцидент"))
        self.dispatch.assert_not_called()
        self.assertEqual(self.link()["case"], ORIGINAL)

    def test_reject_key_in_follow_up(self):
        with self.assertRaisesRegex(ValueError, "ключ"):
            self.submit("Посмотри код --ssh-key ~/.ssh/id")
        self.dispatch.assert_not_called()
        self.assertNotIn(".ssh", str(self.link()))
