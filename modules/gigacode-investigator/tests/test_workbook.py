"""Actual OOXML tables in the local incident intake, without external Office software."""

import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

APP = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP))
from investigator import (  # noqa: E402
    attachments,
    boundary,
    local_history,
    prompt_input,
    reconciliation,
)
from investigator.store import Case  # noqa: E402

FIRST = "attachment-1234567.xlsx"
SECOND = "attachment-2345678.xlsx"
NAMES = FIRST + " & " + SECOND
NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def workbook(*, with_id=True, amount="522.25", status="DECLINED", danger="", sheet_count=1):
    data = io.BytesIO()
    with ZipFile(data, "w", ZIP_DEFLATED) as book:

        def emit(name, body):
            book.writestr("xl/" + name, body.encode())

        sheets = "".join(
            f'<sheet name="Book{i}" sheetId="{i}" r:id="id{i}"/>' for i in range(1, sheet_count + 1)
        )
        emit("workbook.xml", f'<workbook {NS} xmlns:r="{REL}"><sheets>{sheets}</sheets></workbook>')
        rels = "".join(
            f'<Relationship Id="id{i}" Target="/xl/worksheets/sheet{i}.xml"/>'
            for i in range(1, sheet_count + 1)
        )
        emit("_rels/workbook.xml.rels", f"<Relationships>{rels}</Relationships>")
        emit(
            "styles.xml",
            f'<styleSheet {NS}><cellXfs><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs></styleSheet>',
        )
        emit(
            "sharedStrings.xml",
            f"<sst {NS}><si><r><t>Основной </t></r><r><t>долг</t></r></si></sst>",
        )
        labels = [
            "Операция" if with_id else "Кредит",
            "Попытка",
            "Статус",
            "Сумма",
            "Дата платежа",
            "Вид задолженности",
            "ФИО",
            "formula_value",
        ]
        day = (date(2025, 5, 19) - date(1899, 12, 30)).days

        def val(loc, text):
            return f'<c r="{loc}" t="inlineStr"><is><t>{escape(text)}</t></is></c>'

        heads = "".join(val(f"{chr(65 + i)}2", key) for i, key in enumerate(labels))

        def record(op, n, s):
            return (
                f'<row r="{n}">'
                + val(f"A{n}", op)
                + val(f"B{n}", "A7")
                + val(f"C{n}", s)
                + f'<c r="D{n}"><v>{amount}</v></c><c r="E{n}" s="1"><v>{day}</v></c>'
                + f'<c r="F{n}" t="s"><v>0</v></c>'
                + val(f"G{n}", "Private Person")
                + f'<c r="H{n}"><f>WEBSERVICE("not-called")</f><v>777999</v></c></row>'
            )

        for i in range(1, sheet_count + 1):
            emit(
                f"worksheets/sheet{i}.xml",
                f'<worksheet {NS}><sheetData><row r="2">{heads}</row>'
                + record("OP-510", 5, status)
                + record("OP-5100", 9, "UNRELATED")
                + "</sheetData></worksheet>",
            )
        if danger:
            emit(danger, "bad")
    return data.getvalue()


class WorkbookInput(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "project"
        self.root.mkdir()
        self.home = self.root.parent / "cases"
        self.env = dict(
            HOME=str(self.root.parent),
            PATH=os.environ["PATH"],
            INVESTIGATE_CLI=str(self.root / "missing"),
            INVESTIGATE_PIXEL_AGENTS="0",
            PYTHONDONTWRITEBYTECODE="1",
        )
        self.config = self.root / "config.json"
        self.config.write_text('{"data_mode":"test"}')
        self.enterContext(contextlib.chdir(self.root))

    def run_cli(self, *args, payload=None):
        p = subprocess.run(
            [sys.executable, "-B", str(APP), "--home", self.home, "--config", self.config, *args],
            cwd=self.root,
            env=self.env,
            text=True,
            capture_output=True,
            input=payload,
            timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        return p.stdout

    def case(self):
        (path,) = [x for x in self.home.iterdir() if (x / "state.sqlite").is_file()]
        c = Case(path)
        self.addCleanup(c.db.close)
        return c

    def test_two_naturally_named_workbooks_and_physical_rows_in_a_chat(self):
        Path(FIRST).write_bytes(workbook())
        Path("attachments").mkdir()
        Path("attachments", SECOND).write_bytes(workbook(amount="1000"))
        prompt = f"Расследуй платёж, операция OP-510 попытка A7. Выгрузки {NAMES}."
        event = json.dumps(
            dict(
                cwd=str(self.root),
                session_id="t",
                hook_event_name="UserPromptSubmit",
                prompt=prompt,
                submitted_prompt=prompt,
            )
        )
        result = json.loads(self.run_cli("chat-hook", "--project", str(self.root), payload=event))
        name = re.search(
            "Дело (case-[a-f0-9]+)", result["hookSpecificOutput"]["additionalContext"]
        )[1]
        summary = self.run_cli("chat-read", name)
        self.assertIn("DECLINED", summary)
        self.assertNotIn("UNRELATED", summary)
        c = self.case()
        self.assertEqual(c.get("config")["data_mode"], "production")
        self.assertEqual(len(c.get("workbook_summaries")), 2)
        sources = c.get("config")["sources"]
        self.assertEqual(len(sources), 2)
        scope = boundary.Scope(c)
        self.assertTrue(scope.contains("OP-5100"))
        for op in ("OP-510", "OP-5100"):
            self.assertFalse(
                scope.allowed({"kind": "git"}, {"action": "test", "input": {"op": op}})
            )
            self.assertFalse(
                scope.allowed({"kind": "graph_http"}, {"action": "search", "query": op})
            )
        for source in sources.values():
            data = local_history.lookup(source, "operation=OP-510 attempt=A7", 3)
            self.assertEqual(data["record_numbers"], [1])
            row = json.loads(data["out"])
            self.assertEqual(row["workbookSheet"], 1)
            self.assertEqual(row["workbookRow"], 5)
            self.assertEqual(row["paymentDate"], "2025-05-19")
            self.assertEqual(row["debtType"], "Основной долг")
            for marker in ("UNRELATED", "Private Person", "WEBSERVICE", "777999"):
                self.assertNotIn(marker, data["out"])
        self.assertTrue(any("формул" in x for x in c.get("input_warnings")))
        self.assertNotIn(FIRST, (c.path / "ticket.md").read_text())

    def test_two_books_are_registered_with_profile_and_replayable_coordinates(self):
        for filename, amount in ((FIRST, "522,25"), (SECOND, "523,25")):
            with (
                ZipFile(io.BytesIO(workbook(sheet_count=2))) as origin,
                ZipFile(filename, "w") as dest,
            ):
                for name in origin.namelist():
                    data = origin.read(name)
                    if name.startswith("xl/worksheets"):
                        data = data.replace(
                            b'<c r="D5"><v>522.25</v></c>',
                            f'<c r="D5" t="inlineStr"><is><t>{amount}</t></is></c>'.encode(),
                        )
                        data = data.replace(b"<v>777999</v>", b"", 1)
                        if name.endswith("2.xml"):
                            data = data.replace(b"OP-510", b"OP-910")
                            data = data.replace(b'<c r="D9"><v>522.25</v></c>', b'<c r="D9"/>')
                    dest.writestr(name, data)
        self.run_cli(
            "run", "--complaint", f"Почему расходятся суммы операции OP-510? Выгрузки {NAMES}."
        )
        c = self.case()
        self.assertEqual(len(c.get("workbook_summaries")), 2)
        for filename, info in zip((FIRST, SECOND), c.get("workbook_summaries"), strict=True):
            source = c.get("config")["sources"][info["source"]]
            self.assertEqual(
                info["original_sha256"], hashlib.sha256(Path(filename).read_bytes()).hexdigest()
            )
            self.assertEqual(info["version"], source["version"])
            self.assertFalse(info["complete"])
            self.assertEqual(len(info["sheets"]), 2)
            for profile in info["sheets"]:
                self.assertEqual(profile["columns"]["D"]["header"], "Сумма")
                self.assertEqual(profile["records"], 2)
                self.assertEqual(profile["header_row"], 2)
                self.assertEqual(profile["date_formats"]["ISO"], 2)
                self.assertEqual(profile["amount_formats"]["запятая"], 1)
                self.assertEqual((profile["cached"], profile["uncached"]), (1, 1))
            Path(filename).unlink()
            result = local_history.lookup(source, "operation=OP-510", 2)
            self.assertEqual(result["workbook_cells"][0]["columns"]["amount"], "D5")
        question = c.questions()[0]
        match = question["local_match"]
        self.assertEqual(match["state"], "unambiguous", match)
        self.assertEqual(match["branches"][0]["attempt"], "A7")
        self.assertIn("Значения различаются", question["amount_observations"][0])
        report = (c.path / "report.md").read_text()
        for item in ("H5", "неизвестно", "H9", "522.25", "523.25", "заголовки", "SHA-256"):
            self.assertIn(item, report)
        self.assertNotIn("777999", report)

    def test_two_possible_attempts_remain_open(self):
        Path(FIRST).write_bytes(workbook())
        with ZipFile(io.BytesIO(workbook())) as origin, ZipFile(SECOND, "w") as dest:
            for name in origin.namelist():
                dest.writestr(name, origin.read(name).replace(b"A7", b"A8"))
        self.run_cli(
            "run", "--complaint", f"Почему расходятся суммы операции OP-510? Выгрузки {NAMES}."
        )
        c = self.case()
        question = c.questions()[0]
        match = question["local_match"]
        self.assertEqual(match["state"], "ambiguous", match)
        self.assertEqual(
            [(b["attempt"], b["status"]) for b in match["branches"]],
            [("A7", "open"), ("A8", "open")],
        )
        self.assertFalse(question["amount_observations"])
        self.assertFalse(question.get("decision"))

    def test_sheet_limit_and_invalid_receipt_cannot_count_as_full_coverage(self):
        Path(FIRST).write_bytes(workbook(sheet_count=65))
        with self.assertRaisesRegex(ValueError, "64 листов"):
            attachments.collect([FIRST])
        Path(FIRST).write_bytes(workbook())
        Path(SECOND).write_bytes(workbook(amount="254.02"))
        self.run_cli(
            "run", "--complaint", f"Почему расходятся суммы операции OP-510? Выгрузки {NAMES}."
        )
        c = self.case()
        q = c.questions()[0]
        cfg = c.get("config")
        co = SimpleNamespace(c=c, sources=cfg["sources"], cfg=cfg)
        entries = [e for e in c.rows(q["id"]) if e["kind"] == "lookup"]
        history = [dict(id=e["id"], **json.loads(e["intent"])) for e in entries]
        self.assertTrue(reconciliation.observations(co, q, history))
        first = entries[0]
        receipt = c.receipt(first)
        self.assertEqual(receipt["workbook_cells"][0]["columns"]["amount"], "D5")
        receipt["record_numbers"][0] = 2
        (c.path / first["result"]).write_text(json.dumps(receipt))
        self.assertFalse(reconciliation.observations(co, q, history))
        self.assertEqual(q["local_match"]["state"], "blocked")

    def test_ticket_local_summary_does_not_invent_an_operation(self):
        folder = self.root / "caseload"
        (folder / "attachments").mkdir(parents=True)
        (folder / "attachments" / FIRST).write_bytes(workbook(with_id=False))
        (folder / SECOND).write_bytes(workbook(with_id=False, amount="1000", sheet_count=2))
        ticket = folder / "BUG.md"
        ticket.write_text("Почему не уменьшилась задолженность по кредиту?\nВложения " + NAMES)
        self.run_cli("run", "--ticket", ticket)
        c = self.case()
        self.assertEqual(c.get("config")["data_mode"], "production")
        report = (c.path / "report.md").read_text()
        for marker in (
            "2025-05-19",
            "основной долг",
            "522.25",
            "1000",
            "лист 2, строка 5",
            FIRST,
            SECOND,
        ):
            self.assertIn(marker, report)
        for marker in ("Private Person", "OP-5100", "WEBSERVICE", "777999"):
            self.assertNotIn(marker, report)
        for q in c.questions():
            self.assertFalse(q.get("operation"))
            self.assertFalse(q.get("decision"))
            self.assertEqual(q["flow"]["records"], 0)
        receipts = [r for r in c.rows() if r["kind"] == "lookup"]
        self.assertEqual(len(receipts), 2)
        self.assertTrue(
            all(json.loads(r["intent"])["action"]["query"] == "@fields" for r in receipts)
        )

    def test_unsafe_workbook_references_cannot_authorise_a_read(self):
        Path(FIRST).write_bytes(workbook())
        Path("link.xlsx").symlink_to(FIRST)
        Path(".hidden").mkdir()
        Path(".hidden", FIRST).write_bytes(workbook())
        for text in (
            f"SELECT '{FIRST}'",
            f"> {FIRST}",
            f"Пример {FIRST}",
            f"Не читай {FIRST}",
            f"https://host/{FIRST}",
            f"../{FIRST}",
            f"./.hidden/{FIRST}",
            "link.xlsx",
            "~~~text\n" + FIRST + "\n~~~",
            f"‘отказ. {FIRST}’",
        ):
            with self.subTest(text=text):
                self.assertFalse(prompt_input.workbook_mentions(text, warnings=[])[1])
        Path("attachments").mkdir()
        Path("attachments", FIRST).write_bytes(workbook())
        warnings = []
        self.assertFalse(prompt_input.workbook_mentions(FIRST, warnings=warnings)[1])
        self.assertTrue(warnings)

    def test_explicit_workbook_rejects_non_excel_and_active_content(self):
        for data in (
            b"plain text",
            workbook(danger="vbaProject.bin"),
            workbook(danger="externalLinks/link.xml"),
        ):
            Path(FIRST).write_bytes(data)
            with self.assertRaisesRegex(ValueError, "xlsx"):
                attachments.collect([FIRST])

    def test_explicit_source_same_as_inline_reference_is_pinned_once(self):
        Path(FIRST).write_bytes(workbook())
        self.run_cli(
            "run", "--evidence", FIRST, "--complaint", "Почему отказ по операции OP-510? " + FIRST
        )
        c = self.case()
        Path(FIRST).unlink()
        (source,) = c.get("config")["sources"].values()
        result = local_history.lookup(source, "operation=OP-510", 2)
        self.assertEqual(result["record_numbers"], [1])
        self.assertEqual(result["version"], source["version"])
        self.assertIn("DECLINED", result["out"])

    def test_missing_workbook_does_not_hide_an_available_one(self):
        Path(SECOND).write_bytes(workbook())
        self.run_cli("run", "--complaint", "Отказ операции OP-510. " + NAMES)
        c = self.case()
        self.assertEqual(len(c.get("workbook_summaries")), 1)
        self.assertTrue(any("подключить" in x for x in c.get("input_warnings")))
