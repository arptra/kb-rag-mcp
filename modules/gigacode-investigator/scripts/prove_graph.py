"""Repeatable retrieval test. No corporate data, network, compiler, credentials or model."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import repo_sweep


def run(count, late):
    if not 2 <= count <= 100000 or not 1 <= late <= count:
        raise ValueError("Choose 2..100000 handlers and a target in that range")
    with tempfile.TemporaryDirectory(prefix="graph-proof-") as temp:
        home = Path(temp).resolve()
        root = home / "example"
        root.mkdir()

        def git(*args, data=None):
            return (
                subprocess.run(
                    ["git", "-c", "core.hooksPath=/dev/null", *args],
                    cwd=root,
                    env=dict(
                        HOME=temp,
                        PATH=os.environ["PATH"],
                        GIT_CONFIG_NOSYSTEM="1",
                        GIT_ALLOW_PROTOCOL="",
                    ),
                    check=True,
                    input=data,
                    stdout=subprocess.PIPE,
                )
                .stdout.strip()
                .decode()
            )

        git("init", "-q")
        # No dependency on filesystem enumeration order, no Java compiler required.
        stream = bytearray(
            b"commit refs/heads/proof\ncommitter Example <proof@example.invalid> 1600000000 +0000\ndata 5\nproof\n"
        )
        for i in range(1, count + 1):
            path = f"svc{(i - 1) // 100:04}/src/Rule{i:06}.java"
            op = ">=" if i == late else ">"
            body = (
                f"class Rule{i:06} implements LoanRule {{\n"
                "    public boolean decideLoan(int amount) {\n"
                f"        if (amount {op} 1000) return false;\n"
                "        return true;\n    }\n}\n"
            ).encode()
            if i == late:
                target = path
            stream.extend(f"M 100644 inline {path}\ndata {len(body)}\n".encode() + body + b"\n")
        stream.extend(b"\ndone\n")
        git("fast-import", "--quiet", data=stream)
        sha = git("rev-parse", "refs/heads/proof")
        start = time.monotonic()
        out = home / "review.jsonl"
        stats = repo_sweep._scan(
            root,
            home / "proof.sqlite",
            out,
            sha,
            "proof",
            ["decideLoan"],
            [],
            "decideLoan",
            start + 600,
            None,
        )
        records = 0
        unique = 0
        with out.open() as f:
            for raw in f:
                row = json.loads(raw)
                records += 1
                if row["review"] != "reviewed" or row["sha"] != sha:
                    raise AssertionError("Incomplete Git ledger")
                unique += int(any(">= 1000" in s for s in row["summary"]["signals"]))
        result = {
            k: stats[k]
            for k in (
                "sha",
                "tracked",
                "indexed",
                "modules",
                "related",
                "reviewed",
                "scanned_lines",
                "failed",
                "review_failed",
                "llm_files",
            )
        }
        first = stats["top"][0]
        result.update(
            records=records,
            expected=target,
            first=first["path"],
            line=first["line"],
            distinct_guards=unique,
            seconds=round(time.monotonic() - start, 3),
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not (
            records == count == stats["related"] == stats["reviewed"] == stats["indexed"]
            and unique == 1
            and first["path"] == target
            and first["line"] == 3
        ):
            raise AssertionError("Coverage or ranking mismatch")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=10000)
    parser.add_argument("--target", type=int)
    args = parser.parse_args()
    run(args.files, args.target if args.target is not None else args.files)
