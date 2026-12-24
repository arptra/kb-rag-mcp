"""Opt-in local lexical index for explicitly allowed extra PL export suffixes."""

import re
from contextlib import closing
from itertools import islice
from pathlib import PurePosixPath

from . import repo_graph, repo_index, repo_plsql

SAFE_SUFFIX = re.compile(r"\.[a-z0-9_+]{1,16}")


def scan(root, db, task, extensions, entries, until):
    """The normal inventory is authoritative. Never promote a lexical hit to a source receipt."""
    keys = {repo_plsql.lookup(e) for e in entries}
    keys.discard("")
    indexed = ignored = hits = total = 0
    leads = []
    with closing(repo_graph.connect(db, until)) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS extra_pl (
            task TEXT, file_id INTEGER, line INTEGER, kind TEXT, name TEXT)""")
        c.execute("DELETE FROM extra_pl WHERE task=?", (task,))

        def selected():
            for ident, path, oid in c.execute(
                "SELECT id,path,oid FROM files WHERE state='excluded' AND reason='unsupported' ORDER BY id"
            ):
                repo_index._check(until)
                if PurePosixPath(path).suffix.lower() in extensions:
                    yield ident, path, oid

        # Pair each committed object with its own path, including duplicates.
        stream = selected()
        batch = []
        while group := list(islice(stream, 64)):
            with closing(repo_index._batch(root, (oid for _, _, oid in group), until)) as data:
                for (ident, path, want), (oid, raw, reason) in zip(group, data, strict=True):
                    if want != oid:
                        raise ValueError("Не совпал объект Git")
                    if not reason:
                        text, reason = repo_index._text(raw, source=False, legacy=True)
                    if reason:
                        ignored += 1
                        continue
                    indexed += 1
                    for name, kind, line, owner, _ in repo_plsql.extract("export.plp", text):
                        repo_index._check(until)
                        key = repo_plsql.lookup((owner + "." if owner else "") + name)
                        if not key or kind not in {"type", "method", "call", "ref"}:
                            continue
                        batch.append((task, ident, line, kind, key))
                        total += 1
                        if key in keys or repo_plsql.lookup(name) in keys:
                            hits += 1
                            if len(leads) < 64:
                                leads.append(dict(path=path, line=line, kind=kind))
                        if len(batch) >= 512:
                            c.executemany("INSERT INTO extra_pl VALUES (?,?,?,?,?)", batch)
                            batch.clear()
        c.executemany("INSERT INTO extra_pl VALUES (?,?,?,?,?)", batch)
        c.commit()
    return dict(indexed=indexed, excluded=ignored, symbols=total, matches=hits, leads=leads)
