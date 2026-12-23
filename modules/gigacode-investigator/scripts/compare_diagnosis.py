"""Reproduce the two offline comparisons. No corporate tools or credentials are required."""

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(baseline=None):
    sys.path.insert(0, str(ROOT / "tests"))
    sys.path.insert(0, str(ROOT / "app"))
    from investigator.evaluation import evaluate
    from test_chain import exercise

    cases = ROOT / "examples/diagnosis-cases.json"
    subject = json.loads(cases.read_text())
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "text-only.json"
        path.write_text(
            json.dumps(
                [
                    {k: v for k, v in x.items() if k not in ("events", "deprioritized")}
                    for x in subject
                ]
            )
        )
        ranking = {}
        for name, file in (("text_only", path), ("text_with_records", cases)):
            report = evaluate(Path(temp), file)
            scored = [row for row in report["results"] if row["top5"] is not None]
            ranking[name] = dict(
                hit=sum(row["top5"] for row in scored),
                total=len(scored),
                unexpected=report["summary"]["unexpected_cases"],
                misses=[row["index"] for row in scored if not row["top5"]],
            )
    measurements = {}
    for name in ("baseline", "cost", "mcts", "reversal", "posted", "ambiguous"):
        previous = name == "baseline"
        app = baseline if previous and baseline else ROOT / "app"
        mode = name if name in {"reversal", "posted", "ambiguous"} else "base"
        planner = "mcts" if name == "mcts" else "off" if previous and not baseline else "cost"
        q, calls = exercise(planner, app, mode=mode)
        diagnosis = q.get("diagnosis", {})
        measurements[name] = dict(
            tools=[call[0] for call in calls],
            invocations=q["invocations"],
            operation=q["operation"],
            status=q["status"],
            top5=[r["id"] for r in diagnosis.get("candidates", [])[:5]],
            signals=sorted(diagnosis.get("signals", {})),
            missing=q["missing"],
        )
    return dict(
        data="synthetic",
        baseline="separate_checkout" if baseline else "planner_off",
        ranking=ranking,
        silent_model=measurements,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, help="Path to a previous app directory or zipapp")
    args = parser.parse_args()
    print(
        json.dumps(
            run(args.baseline.resolve() if args.baseline else None), indent=2, ensure_ascii=False
        )
    )
