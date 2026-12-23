"""One complaint, independent retries, service-specific revisions and immutable forecasts."""

import json
import sys
import time
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import active, provenance
from investigator.common import digest, dump
from investigator.engine import Coordinator
from test_probe_integrity import rule

FIRST = "a" * 40
SECOND = "b" * 40
PEER = "c" * 40


class IncidentEvidence(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        co = self.co = Coordinator.__new__(Coordinator)
        co.production = False  # Synthetic incident and test records share a deployment.
        self.rows, self.receipts = [], {}
        co.c = Mock(deadline=time.time() + 180)
        co.c.rows.side_effect = lambda _: self.rows
        co.c.receipt.side_effect = lambda r: self.receipts[r["id"]]
        co.c.attempt = self.dispatch
        co.observe = Mock()
        co.checkout = AsyncMock()
        co.repos = Path("/unused")
        co.cfg = dict(checks_per_question=20, solver_backend="python")
        co.sources = {
            "audit": dict(kind="history_files", path="/audit"),
            "consumer": dict(kind="history_files", path="/consumer"),
            "handler": dict(kind="git", service="payment"),
        }
        co.catalog = {k: dict(version="v1") for k in co.sources}
        co.catalog["handler"] = dict(version=FIRST, checks=["fixture"])
        model = dict(
            domains={"x": [0, 1]},
            hypotheses=[rule("A", "x", "applied", "skipped"), rule("B", "x", "skipped", "applied")],
            outcome_field="state",
        )
        active._validate(model)
        self.s = dict(model=model, trials=[], probes=[], skipped=[])
        self.q = dict(
            id="Q1",
            quote="E42",
            round=1,
            operation="E42",
            attempt="",
            hypotheses=[],
            notes=[],
            active=self.s,
            decision=None,
        )

    def add(self, text, source="audit", intent=None):
        rid = f"R{len(self.rows) + 1}"
        if intent is None:
            intent = dict(
                source=source,
                source_version="v1",
                action=dict(action="lookup", query="E42"),
                artifact="history",
                predictions=[],
                hypotheses=[],
            )
        self.rows.append(
            dict(q="Q1", id=rid, kind=intent["action"]["action"], result=True, intent=dump(intent))
        )
        r = dict(
            id=rid,
            code=0,
            version=intent["source_version"],
            error="",
            intent=intent,
            out=text,
            start=0,
            end=1,
        )
        self.receipts[rid] = r
        return r

    async def dispatch(self, qid, tag, kind, intent, job):
        action = intent["action"]
        if kind == "test":
            data = action["input"]
            result = {k: "applied" if v["x"] == 1 else "skipped" for k, v in data.items()}
            return self.add(dump(result), intent=intent)
        if kind == "call":
            args = action["arguments"]
            return self.add(dump(dict(args, state="applied")), intent=intent)
        attempt = action["query"].split()[-1]
        return self.add(f"op=E42 attempt={attempt} state=applied", intent=intent)

    def observe(self):
        active._observe(self.co, self.q, self.s)
        active._resolve(self.s)

    def attempts(self):
        self.add(
            f"op=E42 attempt=A7 x=0 service=payment sha={FIRST}\n"
            f"op=E42 attempt=A8 x=1 service=payment sha={SECOND}\n"
            f"op=E42 attempt=A7 x=1 service=posting sha={PEER}\n"
            f"op=E420 attempt=A9 x=0 service=payment sha={FIRST}"
        )
        self.observe()

    async def test_attempts_are_independent_even_with_opposite_predictions(self):
        self.attempts()
        self.assertTrue(active.multi_attempt(self.q))
        self.assertEqual(self.q["attempt"], "")
        self.assertFalse(self.s["observed"])
        self.assertNotIn("deployed", self.s)
        a, b = (self.s["attempts"][x] for x in ("A7", "A8"))
        self.assertEqual(a["versions"], {"payment": FIRST, "posting": PEER})
        self.assertEqual(a["deployed"], FIRST)
        self.assertEqual(b["deployed"], SECOND)
        self.assertEqual(a["observed"]["x"]["value"], 0)
        self.assertEqual(b["observed"]["x"]["value"], 1)
        self.assertFalse(self.s["conflict"])
        for i in range(2):
            self.assertTrue(await active._probe(self.co, self.q, self.s))
        self.assertEqual([p["attempt"] for p in self.s["probes"]], ["A7", "A8"])
        self.assertEqual(self.s["alive"], ["A", "B"])
        one = active.scoped_question(self.q, "A7")
        two = active.scoped_question(self.q, "A8")
        self.assertEqual(one["active"]["alive"], ["B"])
        self.assertEqual(two["active"]["alive"], ["A"])
        self.assertEqual(len(one["active"]["probes"]), 1)
        active.check_conclusion(one, dict(kind="incident", hypothesis_id="B"))
        with self.assertRaises(ValueError):
            active.check_conclusion(two, dict(kind="incident", hypothesis_id="B"))
        with self.assertRaises(ValueError):
            active.check_conclusion(self.q, dict(kind="incident", hypothesis_id="B"))
        with self.assertRaises(ValueError):
            active.scoped_question(self.q, "A9")
        self.assertEqual(set(active.view(self.q)["attempts"]), {"A7", "A8"})
        self.assertIn("Попытка A8", " ".join(active.narrative(self.q)))
        self.assertNotIn("связывающая", active.missing(self.q))

    async def test_two_revisions_get_independent_experiments(self):
        self.s["model"]["test"] = dict(
            source="handler",
            check="fixture",
            revision=FIRST,
            input={"normal": {"x": "$normal.x"}, "boundary": {"x": "$boundary.x"}},
        )
        self.attempts()
        for i in range(2):
            self.assertTrue(await active._run(self.co, self.q, self.s))
        self.assertEqual([t["sha"] for t in self.s["trials"]], [FIRST, SECOND])
        self.assertEqual([t["supported"] for t in self.s["trials"]], [["A"], ["A"]])
        self.assertFalse(await active._run(self.co, self.q, self.s))
        for attempt, sha in (("A7", FIRST), ("A8", SECOND)):
            q = active.scoped_question(self.q, attempt)
            self.assertEqual([t["sha"] for t in q["active"]["trials"]], [sha])
            self.assertEqual(q["active"]["mechanisms"], ["A"])

    def test_same_service_conflict_is_local_to_attempt(self):
        self.attempts()
        self.add(f"op=E42 attempt=A8 x=0 service=payment sha={FIRST}")
        self.observe()
        self.assertTrue(self.s["conflict"])
        bad = self.s["attempts"]["A8"]
        self.assertTrue(bad["conflict"])
        self.assertIn("sha", bad["disputed_fields"])
        self.assertIn("x", bad["disputed_fields"])
        self.assertNotIn("deployed", bad)
        self.assertFalse(self.s["attempts"]["A7"]["conflict"])
        self.assertIn("A8", active.missing(self.q))

    def test_explicit_ticket_attempt_and_historical_revision_lookup(self):
        self.q.update(attempt="A8", quote="E42 A8")
        self.attempts()
        self.assertFalse(active.multi_attempt(self.q))
        self.assertEqual(self.s["deployed"], SECOND)
        read = dict(
            git=True, source="handler", version=FIRST, action=dict(action="read", path="Gate.java")
        )
        self.assertEqual(active.revision_read(self.q, [read])["revision"], SECOND)
        self.assertIsNone(active.revision_read(self.q, [dict(read, source="another-service")]))

    def test_late_retry_and_proven_chain_reopen_singleton(self):
        self.q.update(operation="", quote="loan L123")
        self.observe()
        self.q.update(
            operation="E42",
            data_path={"binding": dict(anchor="L123", operation="E42", ids=["X", "Y"])},
        )
        self.add("op=E42 attempt=A7 x=0")
        self.observe()
        self.assertEqual(self.q["attempt"], "A7")
        self.add("op=E42 attempt=A8 x=1")
        self.observe()
        self.assertEqual(self.q["attempt"], "")
        self.assertTrue(active.multi_attempt(self.q))
        self.assertEqual(self.q["operation"], "E42")

    def test_ambiguous_ticket_anchor_across_operations_stays_unknown(self):
        self.q.update(operation="", quote="order ORD123")
        self.add("order=ORD123 op=E42 attempt=A7 x=1\norder=ORD123 op=E43 attempt=A7 x=0")
        self.observe()
        self.assertEqual(self.q["operation"], "")
        self.assertFalse(self.s["observed"])

    async def test_same_gateway_needs_declared_independent_backends(self):
        source = dict(
            kind="mcp",
            server="gateway",
            role="history",
            history_fields=dict(
                operation="payment_id", attempt="retry_id", service="application", sha="commit_id"
            ),
        )
        self.co.sources = {"audit": source}
        props = {"payment_id": {}, "retry_id": {}}
        schema = dict(properties=props, required=list(props))
        self.co.catalog = {
            "audit": dict(
                version="v1",
                tools={"read_audit": dict(schema=schema), "read_consumer": dict(schema=schema)},
            )
        }
        intent = dict(
            source="audit",
            source_version="v1",
            action=dict(action="call", tool="read_audit", arguments={"payment_id": "E42"}),
            artifact="initial",
            predictions=[],
            hypotheses=[],
        )
        original = dump(
            dict(payment_id="E42", retry_id="A7", application="payment", commit_id=FIRST, x=0)
        )
        audit = self.add(original, intent=intent)
        self.observe()
        self.assertEqual(self.s["deployed"], FIRST)
        self.assertEqual(self.q["attempt"], "A7")
        self.assertFalse(await active._probe(self.co, self.q, self.s))
        source["tool_origins"] = {"read_consumer": "stream"}
        self.assertFalse(await active._probe(self.co, self.q, self.s))
        source["tool_origins"]["read_audit"] = "posting"
        self.assertTrue(await active._probe(self.co, self.q, self.s))
        self.assertEqual(self.s["alive"], ["B"])
        self.assertEqual(self.s["probes"][0]["tool"], "read_consumer")
        self.assertEqual(audit["out"], original)
        decision = dict(kind="incident", hypothesis_id="B")
        active.check_history(self.co, self.q, audit, FIRST, decision)
        source["tool_origins"]["read_consumer"] = "posting"
        with self.assertRaises(ValueError):
            active.check_history(self.co, self.q, audit, FIRST, decision)

    def test_independence_works_across_aliases(self):
        one = dict(kind="mcp", server="one", origin="database")
        two = dict(kind="mcp", server="two", origin="database")
        self.assertFalse(provenance.independent(one, {}, two, {}))
        self.assertFalse(
            provenance.independent(
                one, {}, dict(kind="lookup", argv=["audit"], origin="database"), {}
            )
        )
        same = dict(kind="history_files", path="/one", origin="one")
        self.assertFalse(provenance.independent(same, {}, dict(same, origin="other"), {}))
        for fields in (
            {"attempt": "operation_id"},
            {"attempt": "tx", "operation": "tx"},
            {"unknown": "foo"},
        ):
            with self.assertRaises(ValueError):
                provenance.validate_source("audit", dict(one, history_fields=fields))
        with self.assertRaises(ValueError):
            provenance.validate_source("audit", dict(one, tool_origins={"x": []}))

    def test_alias_collision_and_type_spoof_do_not_create_a_binding(self):
        source = dict(history_fields={"operation": "payment_id", "attempt": "retry"})
        for text in (
            '{"operation":"E42","payment_id":"E43","retry":"A7"}',
            "operation=E42 payment_id=E43 retry=A7",
            "op=E42 payment_id=E43 retry=A7",
        ):
            self.assertFalse(provenance.events(self.add(text), source))
        row = provenance.events(self.add("payment_id=E42 retry=A7 x=0"), source)
        self.assertEqual(row[0][0], ("E42", "A7"))

    async def test_schema_extension_preserves_forecasts_and_quarantines_incomplete_trials(self):
        self.q.update(attempt="A7")
        self.add("op=E42 attempt=A7 x=0 retry_count=1")
        self.s["trials"] = [
            dict(
                id="T1",
                normal={"x": 0},
                boundary={"x": 1},
                supported=["B"],
                predictions={"A": "applied", "B": "skipped"},
                sha=FIRST,
                source="handler",
                code=0,
            )
        ]
        self.observe()
        self.assertTrue(await active._probe(self.co, self.q, self.s))
        before = deepcopy(self.s)
        extra = dict(
            domains={"x": [0, 1, 2], "retry": [0, 1]},
            fields={"retry": "retry_count"},
            constraints=[dict(op="ge", args=["$retry", 0])],
            hypotheses=[rule("C", "retry", "applied", "skipped")],
        )
        self.assertTrue(active.extend(self.co, self.q, "extension-1", extra))
        self.assertEqual(self.s["model_version"], 2)
        self.assertEqual(self.s["extensions"][0]["previous_digest"], digest(before["model"]))
        self.assertEqual(self.s["extensions"][0]["model_digest"], digest(self.s["model"]))
        self.assertEqual(self.s["initial_model"], before["model"])
        self.assertEqual(self.s["recheck_trials"], ["T1"])
        self.assertEqual(self.s["trials"], before["trials"])
        self.assertEqual(self.s["probes"][0]["expected"], before["probes"][0]["expected"])
        self.assertEqual(self.s["observed"]["retry"]["value"], 1)
        self.assertIn("C", self.s["probes"][0]["unknown"])
        self.assertEqual(self.s["alive"], ["B", "C"])
        self.assertFalse(active._current(self.s))
        self.assertFalse(active.extend(self.co, self.q, "extension-1", extra))
        self.assertEqual(json.loads(dump(self.s)), self.s)

    def test_bad_constraint_or_field_change_rejected_atomically(self):
        self.attempts()
        for n, extra in enumerate(
            (
                dict(constraints=[dict(op="eq", args=["$x", 0])]),
                dict(fields={"x": "amount"}),
                dict(domains={"x": [0]}),
                dict(domains={"y": [1, 2]}, constraints=[dict(op="ge", args=["$z", 0])]),
                dict(domains={"x": [0, 1, "bad"]}),
            )
        ):
            before = deepcopy(self.s)
            self.assertFalse(active.extend(self.co, self.q, "ext" + str(n), extra))
            self.assertEqual(self.s, before)

    def test_json_array_cannot_join_identifiers_across_rows(self):
        rows = [
            dict(op="E42", attempt="A7", sha=FIRST, order="ORD-111"),
            dict(op="E42", attempt="A8", sha=SECOND, order="ORD-222"),
            dict(op="E43", attempt="A7", sha=SECOND),
        ]
        r = self.add(dump(rows))
        src = self.co.sources["audit"]
        self.assertTrue(
            provenance.matches_history(
                r, src, "E42", "A7", FIRST, quote=dump(rows), anchor="ORD-111"
            )
        )
        self.assertFalse(
            provenance.matches_history(
                r, src, "E42", "A7", FIRST, quote=dump(rows), anchor="ORD-222"
            )
        )
        self.assertFalse(provenance.matches_history(r, src, "E42", "A7", SECOND, quote=dump(rows)))
        self.assertFalse(
            provenance.matches_history(r, src, "E42", "A7", FIRST, quote=dump(rows[1]))
        )
        self.assertFalse(provenance.matches_history(r, src, "E42", "A8", FIRST))
        bad = self.add(dump([*rows, dict(op="E42", attempt="A7", sha=SECOND)]))
        self.assertFalse(
            provenance.matches_history(bad, src, "E42", "A7", FIRST, quote=dump(rows[0]))
        )

    async def test_engine_verifies_every_attempt_before_accepting_joint_decision(self):
        self.s["model"]["test"] = dict(
            source="handler",
            check="fixture",
            revision=FIRST,
            input={"normal": {"x": "$normal.x"}, "boundary": {"x": "$boundary.x"}},
        )
        events = [
            dict(op="E42", attempt="A7", service="payment", x=1, sha=FIRST),
            dict(op="E42", attempt="A8", service="payment", x=1, sha=SECOND),
        ]
        audit = self.add(dump(events))
        self.observe()
        self.q["goal"] = "incident"
        for _ in range(2):
            self.assertTrue(await active._run(self.co, self.q, self.s))
            self.assertTrue(await active._probe(self.co, self.q, self.s))
        parts = []
        for entry, run in zip(events, self.s["trials"], strict=True):
            read = self.add(
                "Gate.java:3: if (x >= 1) apply();",
                intent=dict(
                    source="handler",
                    source_version=entry["sha"],
                    action=dict(action="read", path="Gate.java"),
                    artifact="code",
                    predictions=[],
                    hypotheses=[],
                ),
            )
            code = dict(id=read["id"], quote="if (x >= 1) apply();")
            parts.append(
                dict(
                    kind="incident",
                    summary="applied",
                    operation="E42",
                    attempt=entry["attempt"],
                    hypothesis_id="A",
                    code=code,
                    rule=code,
                    evidence=run["id"],
                    quote='"boundary": ' + dump(run["actual"]),
                    control='"normal": ' + dump(run["actual_control"]),
                    history=dict(id=audit["id"], quote=dump(events)),
                )
            )
        d = dict(kind="attempts", summary="Both attempts confirmed", attempts=parts)
        result = self.co.decide(self.q, d)
        self.assertEqual([x["attempt"] for x in result["attempts"]], ["A7", "A8"])
        swapped = [dict(events[0], sha=SECOND), dict(events[1], sha=FIRST)]
        wrong_audit = self.add(dump(swapped))
        for bad in (
            parts[:1],
            [parts[0], parts[0]],
            [dict(parts[0], history=dict(id=wrong_audit["id"], quote=dump(swapped))), parts[1]],
            [dict(parts[0], code=parts[1]["code"], evidence=parts[1]["evidence"]), parts[1]],
            [parts[0], dict(parts[1], operation="E43")],
        ):
            with self.assertRaises(ValueError):
                self.co.decide(self.q, dict(d, attempts=bad))

    def trace(self, body, marker="filter=passed"):
        self.q.pop("active", None)
        self.q.update(goal="incident", attempt="A7", operation="E42")
        history = self.add(
            body,
            intent=dict(
                source="audit",
                source_version="v1",
                action=dict(action="lookup", query="E42"),
                artifact="check",
                predictions=[marker, "filter=blocked"],
                hypotheses=["A", "B"],
            ),
        )
        read = self.add(
            "Gate.java:3: if (x >= 1) apply();",
            intent=dict(
                source="handler",
                source_version=FIRST,
                action=dict(action="read", path="Gate.java"),
                artifact="code",
                predictions=[],
                hypotheses=[],
            ),
        )
        code = dict(id=read["id"], quote="if (x >= 1) apply();")
        return dict(
            kind="trace",
            summary="Проверено",
            operation="E42",
            attempt="A7",
            code=code,
            rule=code,
            evidence=history["id"],
            quote=marker,
            history=dict(id=history["id"], quote=body),
        )

    def test_without_ledger_rejects_mixed_rows_and_marker_from_another_attempt(self):
        record = dict(op="E42", attempt="A7", sha=FIRST, filter="passed", service="payment")
        marker = '"filter": "passed"'
        d = self.trace(dump([record]), marker)
        self.assertEqual(self.co.decide(self.q, d)["kind"], "trace")
        for rows in (
            [dict(record, sha=SECOND), dict(record, attempt="A8")],
            [dict(record, filter="unknown"), dict(record, attempt="A8")],
            [dict(record, service="posting")],
            [dict(record, op="E43"), dict(record, attempt="A8")],
            [record, dict(record, sha=SECOND)],
        ):
            d = self.trace(dump(rows), marker)
            with self.assertRaises(ValueError):
                self.co.decide(self.q, d)

    def test_chain_reread_rejects_ambiguous_stale_or_rebound_operations(self):
        from investigator import itinerary

        self.add("contractNumber=C12 paymentId=P22")
        self.add("paymentId=P22 op=E42")
        d = self.trace(f"op=E42 attempt=A7 filter=passed sha={FIRST}")
        initial = dict(operation="", attempt="")
        self.q.update(
            quote="договор C12", operation="", attempt="", data_path=dict(initial=initial)
        )
        chain = itinerary.facts(self.co, self.q)[-1]
        self.assertEqual(chain["operation"], "E42")
        self.assertEqual(chain["ids"], ["R1", "R2"])
        self.q.update(operation="E42", attempt="A7")
        self.q["data_path"]["binding"] = chain
        self.assertEqual(self.co.decide(self.q, d)["kind"], "trace")
        for invalid in (
            dict(ambiguous=True),
            dict(chain, operation="E43"),
            dict(chain, ids=["R2"]),
        ):
            self.q["data_path"]["binding"] = invalid
            with self.assertRaises(ValueError):
                self.co.decide(self.q, d)
        self.q["data_path"]["binding"] = chain
        self.add("paymentId=P22 op=E43")
        with self.assertRaises(ValueError):
            self.co.decide(self.q, d)

    def test_order_prefix_only_allowed_on_matching_mcp_record_argument(self):
        line = f"ORD-123 op=E42 attempt=A7 filter=passed sha={FIRST}"
        action = dict(action="call", tool="lookup_audit", arguments={"order": "ORD-123"})
        r = self.add(
            dump(dict(record=line)), intent=dict(source="audit", action=action, source_version="v1")
        )
        source = dict(kind="mcp", server="gateway")

        def valid():
            return provenance.matches_history(
                r, source, "E42", "A7", FIRST, quote=line, anchor="ORD-123"
            )

        self.assertTrue(valid())
        action["arguments"] = {"order": "ORD-124"}
        self.assertFalse(valid())
        action["arguments"] = {"query": "ORD-123"}
        self.assertFalse(valid())
        action["arguments"] = {"order": "ORD-123"}
        r["out"] = dump(dict(record="ORD-99 " + line))
        self.assertFalse(valid())

    def test_numeric_amount_is_not_a_ticket_anchor(self):
        for op in ("", "1000"):
            self.q.update(operation=op, attempt="", quote="Платёж 1000 рублей списан дважды")
            self.s.pop("ticket_identity", None)
            self.add("op=1000 attempt=A1 x=1")
            self.observe()
            self.assertEqual(self.q["operation"], "")
            self.assertFalse(self.s["observed"])

    def test_initial_ticket_identity_survives_late_retraction_of_a_chain(self):
        self.q.update(
            operation="E42",
            attempt="",
            quote="договор C12",
            data_path=dict(
                initial=dict(operation="", attempt=""),
                binding=dict(operation="E42", anchor="C12", ids=["A1"]),
            ),
        )
        self.add("op=E42 attempt=A1 x=1")
        self.observe()
        self.assertEqual(self.q["attempt"], "A1")
        self.q["data_path"]["binding"] = {"ambiguous": True}
        self.observe()
        self.assertEqual(self.q["operation"], "")
        self.assertEqual(self.q["attempt"], "")
        self.assertFalse(self.s["observed"])
