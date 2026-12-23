"""Optional type resolution for a read window, using only the installed JDK (17+)."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import tempfile
import time
from importlib.resources import files
from pathlib import Path

from .common import proc

_NAME = re.compile(r"[A-Za-z_$][A-Za-z_$0-9]*\.java")
_MAX_BYTES = 4_000_000
_MAX_UNITS = 128


def _sources(base, target, content, candidates, until):
    """Prioritize likely collaborators and their implementations on large checkouts."""
    types = set(re.findall(rb"\b[A-Z][A-Za-z0-9_]*\b", content))
    names = {token.decode("ascii") for token in types}
    nearby = []
    partial = False
    for path in candidates:
        if time.monotonic() > until:
            partial = True
            break
        if not _NAME.fullmatch(path.name) or path == target:
            continue
        rel = path.relative_to(base).as_posix()
        if ":" in rel or not rel.isprintable() or path.is_symlink() or not path.is_file():
            continue
        if "/test/" in "/" + rel and "/test/" not in "/" + target.relative_to(base).as_posix():
            continue
        priority = (
            path.stem in names,
            path.stem.removesuffix("Impl") in names,
            path.parent == target.parent,
        )
        nearby.append((priority, path))
    selected = [(target, content)]
    used = len(content)
    for _, path in sorted(nearby, key=lambda x: x[0], reverse=True):
        if len(selected) >= _MAX_UNITS or time.monotonic() > until:
            partial = True
            break
        size = path.stat().st_size
        if size > 2_000_000 or used + size > _MAX_BYTES:
            partial = True
            continue
        selected.append((path, path.read_bytes()))
        used += size
    return selected, partial


def _decode(text, paths, first, last, partial):
    links, guards = [], []
    errors = None
    for row in text.splitlines():
        fields = row.split("\t")
        kind = fields[0]
        if kind == "S":
            errors = int(fields[1])
        elif kind == "C" and len(fields) == 6:
            _, line, index, declaration, relation, signature = fields
            if (
                relation not in {"DECLARES", "OVERRIDES", "CALLS"}
                or not first <= int(line) <= last
                or not 0 <= int(index) < len(paths)
                or not 1 <= int(declaration) <= 10_000_000
            ):
                continue
            entry = dict(
                at=int(line),
                path=paths[int(index)],
                line=int(declaration),
                kind=relation,
                signature=signature[:220],
            )
            if entry not in links:
                links.append(entry)
        elif kind == "G" and len(fields) == 4:
            _, start, end, expr = fields
            if first <= int(start) <= int(end) <= last and len(expr) <= 4096:
                guards.append(dict(line=int(start), end=int(end), when=json.loads(expr)))
    if errors is None:
        return {"java_status": "fallback: incomplete javac response"}
    partial = partial or errors > 0 or len(links) > 24 or len(guards) > 24
    return dict(
        java_links=links[:24],
        java_guards=guards[:24],
        java_status=f"javac: {'partial' if partial else 'ok'}, sources={len(paths)}, errors={errors}",
    )


def inspect(base, path, data, first, last, candidates, until):
    """Use a trusted source launcher in an empty directory; never execute checkout code."""
    java = shutil.which("java")
    if os.environ.get("INVESTIGATE_JAVA_INDEX") == "0" or not java:
        return {"java_status": "fallback: disabled or no JDK"}
    if not _NAME.fullmatch(path.name) or until - time.monotonic() < 1:
        return {"java_status": "fallback: name or budget"}
    if not re.search(rb"\b(class|record|interface|enum)\s+", data):
        return {"java_status": "fallback: no Java type"}
    try:
        selected, partial = _sources(
            base, path, data, candidates, min(time.monotonic() + 0.6, until - 1)
        )
        payload = "".join(
            f"{p.name}\n{base64.b64encode(raw).decode('ascii')}\n" for p, raw in selected
        )
        bundle = files(__package__).joinpath("InvestigatorJavac.java")
        with tempfile.TemporaryDirectory(prefix="investigator-jdk-") as work:
            helper = Path(work) / "InvestigatorJavac.java"
            helper.write_bytes(bundle.read_bytes())
            cmd = [
                java,
                "-Xmx192m",
                "-XX:ActiveProcessorCount=2",
                "-Dfile.encoding=UTF-8",
                "--class-path",
                work,
                str(helper),
                str(first),
                str(last),
            ]
            # Exclude inherited JAVA_TOOL_OPTIONS, JDK_JAVA_OPTIONS and CLASSPATH.
            env = {k: os.environ[k] for k in ("PATH", "JAVA_HOME", "SystemRoot") if k in os.environ}
            env.update(HOME=work, TMPDIR=work)
            code, out, _ = proc(
                cmd, work, payload, min(6, until - time.monotonic() - 0.3), env=env, cap=160_000
            )
        if code:
            return {"java_status": f"fallback: JDK 17+ unavailable or stopped ({code})"}
        paths = [p.relative_to(base).as_posix() for p, _ in selected]
        return _decode(out, paths, first, last, partial)
    except (OSError, ValueError, IndexError, RecursionError):
        return {"java_status": "fallback: cannot complete javac analysis"}
