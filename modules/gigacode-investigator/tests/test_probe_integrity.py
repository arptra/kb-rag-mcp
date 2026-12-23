"""Exercise resolver inputs through the coordinator's actual cached-check path."""

import json
import sys
import time
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import active
from investigator.engine import Coordinator


def rule(name, field, yes, no):
    return {
        "id": name,
        "description": name,
        "when": {"op": "ge", "args": ["$" + field, 1]},
        "then": yes,
        "else": no,
    }


class ProbeIntegrity(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        co = self.co = Coordinator.__new__(Coordinator)
        co.production = False  # Synthetic incident and test records share a deployment.
        self.rows, self.receipts = [], {}
        co.c = Mock(deadline=time.time() + 60)
        co.c.rows.side_effect = lambda _: self.rows
        co.c.receipt.side_effect = lambda row: self.receipts[row["id"]]
        co.c.attempt = self.dispatch
        co.cfg = {"checks_per_question": 10}
        co.observe = Mock()
        co.sources, co.catalog = {}, {}
        self.source("audit")
        self.source("consumer")
        self.q = dict(
            id="Q1", quote="E42 A7", round=1, operation="E42", attempt="A7", hypotheses=[], notes=[]
        )
        self.add_read("audit", "x=0")

    def source(self, name, path=None):
        self.co.sources[name] = dict(kind="history_files", path=path or name)
        self.co.catalog[name] = dict(version="v1")

    def add_read(self, name, content, intent=None):
        if intent is None:
            intent = dict(
                source=name,
                source_version="v1",
                action=dict(action="lookup", query="E42 A7"),
                hypotheses=[],
                predictions=[],
                artifact="обычное чтение",
            )
        rid = f"E{len(self.rows) + 1}"
        self.rows.append(
            dict(q="Q1", id=rid, kind="lookup", result=True, intent=json.dumps(intent))
        )
        receipt = dict(
            id=rid,
            code=0,
            version="v1",
            error="",
            intent=intent,
            out="op=E42 attempt=A7 " + content,
        )
        self.receipts[rid] = receipt
        return receipt

    async def dispatch(self, qid, tag, kind, intent, job):
        return self.add_read(intent["source"], "state=applied", intent)

    def design(self, third=False):
        hypotheses = [rule("A", "x", "applied", "skipped"), rule("B", "x", "skipped", "applied")]
        domains = {"x": [0, 1]}
        if third:
            domains["y"] = [0, 1]
            hypotheses.append(rule("C", "y", "applied", "skipped"))
        model = dict(domains=domains, hypotheses=hypotheses, outcome_field="state")
        active._validate(model)
        state = self.q["active"] = dict(model=model, trials=[], probes=[], skipped=[])
        active._observe(self.co, self.q, state)
        active._resolve(state)
        return state

    async def test_unpredicted_cached_read_cannot_close_a_case(self):
        self.add_read("consumer", "state=applied")
        state = self.design()
        self.assertFalse(await active._probe(self.co, self.q, state))
        self.assertEqual(state["alive"], ["A", "B"])
        self.assertEqual(state["probes"], [])
        self.assertEqual(len(self.rows), 2)
        with self.assertRaises(ValueError):
            active.check_conclusion(self.q, dict(kind="incident", hypothesis_id="B"))

    async def test_stale_read_skips_alias_and_uses_independent_source(self):
        self.add_read("consumer", "state=skipped")
        self.source("consumer_alias", "consumer")
        self.source("consumer_backup")
        state = self.design()
        self.assertTrue(await active._probe(self.co, self.q, state))
        self.assertEqual(len(self.rows), 3)
        self.assertEqual([r["source"] for r in state["probes"]], ["consumer_backup"])
        self.assertEqual(state["alive"], ["B"])

    async def test_alias_ranking_first_does_not_repeat_an_old_query(self):
        self.source("consumer_alias", "consumer")
        self.add_read("consumer_alias", "state=skipped")
        state = self.design()
        self.assertFalse(await active._probe(self.co, self.q, state))
        self.assertEqual(len(self.rows), 2)
        self.assertEqual(state["alive"], ["A", "B"])

    async def test_partial_forecast_runs_and_preserves_unknown(self):
        state = self.design(third=True)
        self.assertEqual(state["predictions"], {"A": "skipped", "B": "applied", "C": None})
        self.assertTrue(await active._probe(self.co, self.q, state))
        (probe,) = state["probes"]
        self.assertEqual(probe["coverage"], 2)
        self.assertEqual(probe["expected"], {"A": "state=skipped", "B": "state=applied"})
        self.assertEqual(probe["unknown"], ["C"])
        self.assertEqual(state["alive"], ["B", "C"])
        with self.assertRaises(ValueError):
            active.check_conclusion(self.q, dict(kind="incident", hypothesis_id="B"))

    async def test_resume_recovers_original_intent_without_a_second_read(self):
        state = self.design()
        saved = deepcopy(state)
        await active._probe(self.co, self.q, state)
        self.receipts["E2"].pop("intent")
        self.q["active"] = saved
        self.assertTrue(await active._probe(self.co, self.q, saved))
        self.assertEqual(saved["alive"], ["B"])
        self.assertEqual(len(self.rows), 2)
        self.assertEqual(saved["probes"][0]["id"], "E2")

    async def test_same_wire_pair_does_not_authorize_a_changed_third_prediction(self):
        self.add_read("audit", "y=1")
        state = self.design(third=True)
        await active._probe(self.co, self.q, state)
        self.assertEqual(state["alive"], ["B", "C"])
        self.assertEqual(self.receipts["E3"]["intent"]["hypotheses"], ["A", "B"])
        changed = self.design(third=True)
        changed["predictions"]["C"] = "skipped"
        self.assertFalse(await active._probe(self.co, self.q, changed))
        self.assertEqual(changed["probes"], [])
        self.assertEqual(len(self.rows), 3)
