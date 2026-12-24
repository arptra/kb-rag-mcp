"""Offline, deterministic incident outcomes. Does not use a connected model or credentials."""

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import time
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "app"))


def measure(case, name, started, expected):
    from investigator.roles import MODEL_ROLES
    from scenario_cli import LINE

    with closing(sqlite3.connect(case / "state.sqlite")) as db:
        questions = [json.loads(q) for (q,) in db.execute("select data from questions")]
        (q,) = [item for item in questions if item["goal"] == "incident"]
        rows = {
            key: (kind, json.loads((case / path).read_text()))
            for key, kind, path in db.execute(
                "select id,kind,result from attempts where result is not null"
            )
        }
    d = q.get("decision") or {}
    accepted = d.get("kind") in {"incident", "attempts", "trace"}

    def receipt(id):
        return rows.get(id, ("", {}))[1]

    test = receipt(d.get("evidence"))
    history = receipt((d.get("history") or {}).get("id"))
    source = receipt((d.get("code") or {}).get("id"))
    correct = bool(
        expected
        and accepted
        and test.get("version") == source.get("version") == expected
        and LINE in source.get("out", "")
        and expected in history.get("out", "")
        and "normal=applied" in test["out"]
        and "boundary=skipped" in test["out"]
        and "время создания" in d["summary"]
    )
    kinds = [k for k, _ in rows.values()]
    return dict(
        case=name,
        seconds=round(time.monotonic() - started, 2),
        accepted=accepted,
        answerable=bool(expected),
        correct=correct,
        false=accepted and not correct,
        mcp=kinds.count("call"),
        tests=kinds.count("test"),
        model=sum(k in MODEL_ROLES for k in kinds),
        tools=sum(k not in MODEL_ROLES for k in kinds),
        definitions=sum(bool(ids) for ids in q.get("pl_declarations", {}).values()),
        alternatives=len(q.get("mechanisms", [])),
        comparisons=len(q.get("amount_observations", [])),
        branches=len(q.get("local_match", {}).get("branches", [])),
        rejected=sum(m["status"] == "falsified" for m in q.get("mechanisms", [])),
        files=len(
            {
                (r["version"], r["id"])
                for kind, r in rows.values()
                if kind == "read" and r.get("version") and not r["code"]
            }
        ),
        work=len(q.get("work_queue", [])),
        recalled=bool(q.get("experience")),
        hints=0,
        model_fee=0,
    )


def history_cases(app, remember):
    from test_acceptance import Harness, call

    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        h = Harness(root)
        cfg = json.loads(h.cfg.read_text())
        cfg.update(checks_per_question=12, memory=remember, case_seconds=120, rounds=5)
        h.cfg.write_text(json.dumps(cfg))
        # Different operations. The last one is missing the deployed SHA. A prior
        # positive verdict is never sufficient evidence for the second customer.
        for i in range(3):
            if i:
                for path in [h.ticket, root / "scenario-cli", root / "history/trace.log"]:
                    s = (
                        path.read_text()
                        .replace(f"E{41 + i}", f"E{42 + i}")
                        .replace(f"A{6 + i}", f"A{7 + i}")
                    )
                    if i == 2:
                        s = s.replace(" sha=" + h.sha, "")
                    path.write_text(s)
            old = set(h.home.iterdir())
            start = time.monotonic()
            res = call(
                [sys.executable, str(app), *h.base_cmd[1:], "run", "--ticket", str(h.ticket)]
            )
            if res.returncode:
                raise RuntimeError(res.stderr[-500:])
            (case,) = set(h.home.iterdir()) - old
            yield measure(case, "clock-" + str(i), start, h.sha if i != 2 else None)


def pl_cases(app):
    import test_corporate_route as route

    for name in ("bare", "ambiguous", "missing", "adapter"):
        h = route.test_code_flow.CodeFlow()
        h.setUp()
        try:
            h.app = app
            prompt = route.TEXT.replace(" попытка A4", "")
            original = route.xlsx

            def books(path, amount):
                original(path, amount)
                if name == "ambiguous":
                    with zipfile.ZipFile(path) as f:
                        z = {n: f.read(n) for n in f.namelist()}
                    sheet = "xl/worksheets/sheet1.xml"
                    row = z[sheet].split(b'<row r="2">')[1].split(b"</row>")[0]
                    row = (
                        b'<row r="3">'
                        + row.replace(b'2"', b'3"').replace(b">A4<", b">A5<")
                        + b"</row>"
                    )
                    z[sheet] = z[sheet].replace(b"</sheetData>", row + b"</sheetData>")
                    with zipfile.ZipFile(path, "w") as f:
                        for k, v in z.items():
                            f.writestr(k, v)

            h.cfg.update(case_seconds=120)
            start = time.monotonic()
            with patch.object(route, "TEXT", prompt), patch.object(route, "xlsx", books):
                route.run(h, probe=name == "adapter", no_source=name == "missing")
            yield measure(h.case, "pl-" + name, start, None)
        finally:
            h.doCleanups()


def threshold_cases(app):
    import test_pair_experiment as pair

    start = pair.test_code_flow.CodeFlow.setUp

    def configure(case):
        start(case)
        case.app = app
        case.cfg.update(case_seconds=120)

    for option in ("unconfigured", "configured", "inverse"):
        p = pair.PairExperiment()
        try:
            with patch.object(pair.test_code_flow.CodeFlow, "setUp", configure):
                started = time.monotonic()
                p.run_case(option != "unconfigured", reverse=option == "inverse")
                yield measure(p.h.case, "pair-" + option, started, None)
        finally:
            p.doCleanups()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", type=Path, default=ROOT / "app")
    args = parser.parse_args()
    app = args.app.resolve(strict=True)
    with (
        tempfile.TemporaryDirectory() as home,
        patch.dict(
            os.environ,
            {
                "PATH": os.environ["PATH"],
                "HOME": home,
                "INVESTIGATE_PIXEL_AGENTS": "0",
                "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z",
                "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            },
            clear=True,
        ),
    ):
        results = {
            "clock_off": list(history_cases(app, False)),
            "clock_on": list(history_cases(app, True)),
            "pl_off": list(pl_cases(app)),
            "pair_off": list(threshold_cases(app)),
        }
    print(json.dumps(results, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
