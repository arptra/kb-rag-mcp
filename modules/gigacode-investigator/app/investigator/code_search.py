"""Rank source locations from a checkout. Frequencies and positions are local to one search."""

from __future__ import annotations

import heapq
import math
import re
from collections import Counter

from . import repo_plsql
from .common import clean

_WORD = re.compile(r"[^\W_]+")
_CASE = re.compile(r"(?<=[a-zа-яё0-9])(?=[A-ZА-ЯЁ])|(?<=[A-ZА-ЯЁ])(?=[A-ZА-ЯЁ][a-zа-яё])")
_RUS = re.compile(r"[а-яё]{5,}")
_END = re.compile(
    r"(?:иями|ями|ами|ого|его|ому|ему|ией|иях|ах|ях|ая|яя|ое|ее|ые|ие|ый|ий|ой|"
    r"ия|ию|ым|им|ую|юю|ом|ем|ов|ев|ых|их|ам|ям|а|я|ы|и|е|у|ю|о)$"
)
_TEST = re.compile(r"(?:^|/)(?:tests?/|test_|[^/]*Test(?:Case|s)?\.)", re.I)
_DECL = re.compile(
    r"\b(?:class|interface|record|def|fun|func|function|enum|object|trait)\s+(\w+)"
    r"|(?:^|\s)(?!(?:return|new|throw|if|while|for)\s)[\w.$<>\[\]?]+\s+(\w+)\s*\("
)


def tokens(text):
    """Keep exact identifiers alongside their segments and light Russian stems."""
    for word in _WORD.findall(text):
        pieces = _CASE.split(word)
        if len(pieces) > 1:
            yield word.casefold()
        for part in pieces:
            token = part.casefold()
            if len(token) < 2:
                continue
            yield token
            if _RUS.fullmatch(token):
                stem = _END.sub("", token)
                if 3 <= len(stem) < len(token):
                    yield stem


def terms(text):
    return set(tokens(text))


def declared(line):
    m = _DECL.search(line[:480])
    return (m.group(1) or m.group(2)).casefold() if m else ""


class CodeSearch:
    """BM25 over files with path and declaration bonuses. Emit standard file:line rows."""

    def __init__(self, query):
        # A filename from the ticket can be relative to a nested source root.
        # Match complete path components, never a similar test or backup file.
        file_query = re.fullmatch(
            r"([\w./-]+\.(?:java|kt|py|go|rs|js|ts|scala|cs|"
            + "|".join(sorted(re.escape(x[1:]) for x in repo_plsql.EXT))
            + r"))(?:#(\w+))?",
            query,
            re.I,
        )
        self.filename = file_query[1] if file_query else ""
        if file_query:
            query = file_query[2] or ""
        self.query = terms(query)
        names = [v.casefold() for v in _WORD.findall(query)]
        self.names = set(names) & self.query
        self.target = names[-1] if names else ""
        self.tests = bool(self.query & {"test", "tests", "тест"})
        self.df = Counter()
        self.count = self.length = 0
        self.candidates = []
        self.literal = query.casefold().strip()
        self.fallback = []
        # A walk probes a single exact symbol. Preserve matching calls in the
        # per-file heap even when comments or shared word stems dominate BM25.
        self.callable = (
            re.compile(r"(?<!\w)" + re.escape(query) + r"\s*\(")
            if re.fullmatch(r"[a-zA-Z_]\w{2,99}", query)
            else None
        )

    def accepts(self, path):
        return not self.filename or ("/" + path).endswith("/" + self.filename)

    def add(self, path, lines):
        if not self.accepts(path):
            return
        path_terms = self.query & terms(path)
        rows = []
        freq = Counter()
        size = 0
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            words = list(tokens(line))
            size += len(words)
            matches = set(words) & self.query
            if not matches and not path_terms and not self.filename:
                if self.literal and len(self.fallback) < 40 and self.literal in line.casefold():
                    self.fallback.append((1, f"{path}:{number}: {clean(line[:480])}"))
                continue
            freq.update(w for w in words if w in matches)
            declaration = declared(line)
            quality = (
                len(matches)
                + 1.5 * len(matches & self.names)
                + (declaration in self.query)
                + 3 * (bool(declaration) and declaration == self.target)
            )
            if line.lstrip().startswith(("//", "#", "*", "import ", "package ")):
                quality *= 0.25
            elif self.callable and self.callable.search(line[:480]):
                quality += 9
            if len(rows) < 6 or quality > rows[0][0]:
                heapq.heappush(rows, (quality, -number, f"{path}:{number}: {clean(line[:480])}"))
                if len(rows) > 6:
                    heapq.heappop(rows)
        self.count += 1
        self.length += size
        if rows:
            self.df.update(freq.keys())
            self.candidates.append((path, path_terms, size, freq, rows))

    def ranked(self):
        if not self.candidates:
            return self.fallback
        avg = max(1, self.length / self.count)
        idf = {w: math.log(1 + (self.count - df + 0.5) / (df + 0.5)) for w, df in self.df.items()}
        hits = []
        for path, path_terms, size, freq, rows in self.candidates:
            norm = 1.2 * (0.25 + 0.75 * size / avg)
            score = sum(idf[w] * n * 2.2 / (n + norm) for w, n in freq.items())
            score += len(path_terms) + 1.5 * len(path_terms & self.names)
            penalty = 0.4 if _TEST.search(path) and not self.tests else 1.0
            for quality, _, row in sorted(rows, reverse=True):
                hits.append(((score + quality) * penalty, row))
        return hits
