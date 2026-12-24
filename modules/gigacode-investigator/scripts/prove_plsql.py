"""Exercise PL+ routing in a disposable 10k-file Git repository with synthetic data."""

import argparse
import json
import os
import sys
from pathlib import Path
from time import monotonic

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))


def main():
    from test_code_flow import CodeFlow
    from test_corporate_route import run

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--probe", action="store_true", help="Include a synthetic Python test adapter"
    )
    parser.add_argument("--app", type=Path, help="Test a local Investigator zipapp instead of app/")
    args = parser.parse_args()
    os.environ.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    case = CodeFlow()
    case.setUp()
    try:
        if args.app:
            case.app = args.app.resolve(strict=True)
        for i in range(5000):
            folder = case.repo / "archive" / f"service{i // 100:03d}"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"Loan{i}.java").write_text(
                f"class Loan{i} {{ public int ASSIGN_BALANCE_TEST() {{return {i};}} }}\n"
            )
            method = "Calc_Balance" if i % 1000 == 0 else f"calc_amount_{i}"
            (folder / f"old{i}.pkb").write_text(
                f"package body LEGACY_{i} as\n procedure {method} is\n begin\n null;\n end;\nend;\n"
            )
        # No fixture or target path in the default run. The test variant has an explicit binding.
        case.cfg.pop("checks_per_question")
        start = monotonic()
        q, count, calls = run(case, probe=args.probe)
        scan = q["sweeps"]["loans"]
        result = dict(
            seconds=round(monotonic() - start, 2),
            questions=count,
            git={
                k: scan[k] for k in ("phase", "tracked", "indexed", "reviewed", "failed", "pending")
            },
            files_read=case.paths,
            declarations=q.get("pl_declarations", {}),
            amounts=q.get("amount_observations", []),
            flow=q["flow"],
            fixtures=[
                intent["action"]["input"] for _, kind, intent, _ in case.rows if kind == "test"
            ],
            status=q["status"],
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        case.assertEqual(count, 1)
        case.assertTrue(q["plsql_only"])
        case.assertEqual(scan["phase"], "ready")
        case.assertEqual(scan["tracked"], 10007 + int(args.probe))
        case.assertEqual(scan["tracked"], scan["indexed"])
        case.assertEqual(scan["reviewed"], 5002)
        case.assertTrue({"routine.plp", "logic.pkb"} <= set(case.paths))
        case.assertFalse(any(p.endswith(".java") for p in case.paths))
        # Static review covers every supported PL file. No evidence slots spent on unrelated archives.
        case.assertEqual(set(case.paths), {"routine.plp", "logic.pkb"})
        for symbol in ("PKG_SAMPLE.Calc_Balance", "ASSIGN_BALANCE_TEST"):
            case.assertTrue(result["declarations"][symbol])
        case.assertEqual(q["flow"]["records"], 2)
        case.assertIn("Значения различаются", result["amounts"][0])
        case.assertNotIn("OP-735", json.dumps(calls))
        case.assertEqual(q["flow"]["tests"], int(args.probe))
        case.assertEqual(q["flow"]["test_errors"], 0)
        if args.probe:
            case.assertEqual(
                result["fixtures"], [{"normal": {"amount": 999}, "boundary": {"amount": 1000}}]
            )
        case.assertFalse(q["decision"])
        print("PASS")
    finally:
        case.doCleanups()


if __name__ == "__main__":
    main()
