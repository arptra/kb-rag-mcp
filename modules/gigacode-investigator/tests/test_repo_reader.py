"""Receipt validation, bounded model calls and recovery of unfinished Git windows."""

import asyncio
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
from investigator import repo_graph, repo_index  # noqa: E402
from investigator import repo_reader as reader  # noqa: E402


def answer(part):
    for i, text in enumerate(part["lines"]):
        if text and text not in ("…", "[скрыто]"):
            return dict(
                key=part["key"],
                line=part["start"] + i,
                verdict="candidate",
                quote=text[:48],
                why="Проверить условие",
                check="Сопоставить с исходной операцией",
            )
    raise AssertionError("empty window")


class Model:
    def __init__(self):
        self.cfg = {"workers": 1}
        self.packets = []
        self.tags = []
        self.transform = lambda rows: rows
        self.active = self.peak = 0

    async def model(self, qid, role, tag, payload):
        assert qid == "Q1" and role == "code" and tag.startswith("scan-")
        packet = payload["scan_packet"]
        assert len(packet) <= 24 and len(reader.dump(packet)) <= 24_000
        self.tags.append(tag)
        self.packets.append(packet)
        self.active += 1
        self.peak = max(self.active, self.peak)
        try:
            await asyncio.sleep(0)
            data = self.transform([answer(p) for p in packet])
            return dict(
                id=f"E{self.tags.index(tag) + 1}", out=json.dumps({"reviews": data}), code=0
            )
        finally:
            self.active -= 1


class Reader(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = self.root / "local.sqlite"
        self.con = sqlite3.connect(self.db)
        self.addCleanup(self.con.close)
        self.con.executescript(repo_index._SCHEMA + repo_graph._SCHEMA)
        self.data = {}
        self.model = Model()

        def blobs(root, oids, until):
            for oid in oids:
                if oid in self.data:
                    yield oid, self.data[oid]

        self.blobs = self.enterContext(patch.object(repo_index, "blobs", side_effect=blobs))

    def add(self, path, body):
        n = len(self.data) + 1
        oid = f"{n:040x}"
        self.data[oid] = body.encode()
        with self.con:
            self.con.execute(
                "INSERT INTO files(id,path,oid,state) VALUES(?,?,?,'indexed')", (n, path, oid)
            )
            self.con.execute(
                "INSERT INTO candidates(task,file_id,state) VALUES('task',?,'reviewed')", (n,)
            )
        return oid

    async def run_pass(self, number=0, seconds=8):
        return await reader.read(
            self.model,
            dict(id="Q1", scan_pass=number),
            "loan",
            self.root,
            self.db,
            "task",
            time.monotonic() + seconds,
            "loan amount",
        )

    def test_reject_wrong_line_key_quote_receipt_and_ambiguity(self):
        packet = reader._windows(
            1, "Pay.java", b"if (a > limit) decline();\nledger.save(); // another"
        )[0][0]
        row = answer(packet.packet)

        def submit(rows, receipt="E1"):
            return reader._validated(
                dict(id=receipt, code=0, out=json.dumps({"reviews": rows})), {row["key"]: packet}
            )

        self.assertTrue(submit([row]))
        for invalid in [
            dict(line=2),
            dict(line=True),
            dict(quote="…"),
            dict(quote="decline();\\nledger"),
            dict(key="other"),
            dict(verdict="proven"),
            dict(quote=""),
            dict(why=""),
        ]:
            self.assertFalse(submit([dict(row, **invalid)]), invalid)
        self.assertFalse(submit([row, row]))
        self.assertFalse(submit([row], ""))

    def test_final_block_without_newline_keeps_physical_line_numbers(self):
        for name, block in (
            ("Pay.java", "/* closing\ncomment */"),
            ("Pay.py", "'''end\nstring'''"),
            ("Pay.kt", '"""last\nstring"""'),
            ("Pay.sql", "$$closing\ntext$$"),
            ("Pay.ts", "`last\nstring`"),
        ):
            for ending in ("", "\n", "\r\n"):
                with self.subTest(name=name, ending=ending):
                    data = ("debit();\n" + block + ending).encode()
                    view = list(reader._lines(name, data))
                    self.assertEqual(len(view), 3)
                    self.assertEqual(view[0][1], "debit();")
                    self.assertEqual(view[-1][1], "…")
                    summary = reader.repo_review._analyse(
                        data, Path(name).suffix, set(), 1, time.monotonic() + 5
                    )
                    self.assertEqual(summary["scanned_lines"], 3)

    async def test_only_missing_parts_are_retried_and_inspection_requires_every_part(self):
        self.add("Pay.java", "if (amount >= 1050) reject();\n" * 900)
        self.model.transform = lambda rows: [r for r in rows if r["key"].endswith("P1")]
        before = await self.run_pass()
        self.assertEqual((before["pending"], before["inspected"], before["candidates"]), (1, 0, 0))
        self.assertFalse(before["highlights"])
        self.assertEqual(self.con.execute("SELECT count(*) FROM observations").fetchone()[0], 1)
        old = len(self.model.tags)
        self.assertEqual(old, 3)
        self.model.transform = lambda rows: rows
        after = await self.run_pass(number=1)
        self.assertEqual((after["pending"], after["inspected"], after["candidates"]), (0, 1, 2))
        self.assertEqual([v["receipt"] for v in after["highlights"]], ["E1", "E4"])
        self.assertTrue(all(p["key"] != "F1P1" for b in self.model.packets[old:] for p in b))
        self.assertEqual(len(set(self.model.tags)), 4)
        self.blobs.reset_mock()
        self.assertEqual(after, await self.run_pass(number=2))
        self.blobs.assert_not_called()

    async def test_no_raw_settings_comments_literals_or_secrets_in_model_input(self):
        self.add("service.yml", "retry: 123456789\nurl: https://localhost/path?id=local-only")
        self.add("Cred.java", "String password = secretValue;")
        self.add("Loan.py", 'if amount >= 31: reject()\n# Customer Name\nmemo = "Not Reproduced"')
        self.add("Empty.java", " \n")
        self.add("Comments.java", "/* line 1\n line 2 */")
        stats = await self.run_pass()
        self.assertEqual(stats["inspected"], 3)
        self.assertEqual(stats["empty"], 2)
        self.assertEqual(stats["structural"], 2)
        self.assertEqual(stats["uncertain"], 2)
        self.assertEqual([r["path"] for r in stats["highlights"]], ["Loan.py"])
        self.assertFalse(stats["pending"])
        payload = reader.dump(self.model.packets)
        for marker in (
            "123456789",
            "local-only",
            "password",
            "secretValue",
            "Customer Name",
            "Secret Message",
        ):
            self.assertNotIn(marker, payload)

    async def test_no_infinite_calls_when_model_ignores_entire_packets(self):
        for i in range(144):
            self.add(f"L{i}.kt", "fun post() = Unit")
        self.model.transform = lambda rows: []
        self.model.cfg["workers"] = 5
        self.assertEqual((await self.run_pass())["pending"], 144)
        self.assertEqual(len(self.model.tags), 2)
        self.model.transform = lambda rows: rows
        done = await self.run_pass(number=1)
        self.assertEqual(done["inspected"], 144)
        self.assertEqual(done["candidates"], 144)
        self.assertEqual(self.model.peak, 5)

    async def test_operator_followup_preempts_a_retry_and_the_next_wave(self):
        for i in range(30):
            self.add(f"R{i}.java", "class Payment {}")

        def follow(rows):
            self.model.c = {"code_requests": [{"text": "Посмотри код другого обработчика"}]}
            return rows[:1]

        self.model.transform = follow
        result = await self.run_pass()
        self.assertEqual(result["inspected"], 1)
        self.assertEqual(result["pending"], 29)
        self.assertEqual(len(self.model.tags), 1)

    async def test_deadline_unavailable_object_and_read_error_are_not_successes(self):
        oid = self.add("Long.java", "x" * 45000 + "return amount;")
        self.assertEqual((await self.run_pass(seconds=-1))["pending"], 1)
        self.blobs.assert_not_called()
        original = self.blobs.side_effect
        for error in (TimeoutError(), OSError("not public")):
            self.blobs.side_effect = error
            self.assertEqual((await self.run_pass())["pending"], 1)
        self.blobs.side_effect = original
        value = self.data.pop(oid)
        self.assertEqual((await self.run_pass())["pending"], 1)
        self.assertEqual(self.model.tags, [])
        self.data[oid] = value
        self.assertEqual((await self.run_pass())["inspected"], 1)
        self.assertEqual(
            "".join(part["lines"][0] for packet in self.model.packets for part in packet),
            value.decode(),
        )
