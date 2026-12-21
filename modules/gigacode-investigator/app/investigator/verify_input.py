"""Read an untrusted report as local text. Never follow links or load HTML resources."""

import os
import re
import stat
from html.parser import HTMLParser
from pathlib import Path

from .common import clean

MAX_BYTES = 500_000
CHUNK_CHARS = 6500

_HIDDEN_STYLE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", re.I)
_IGNORE = set("script style title template noscript iframe object svg canvas nav".split())
_VOID = set("area base br col embed hr img input link meta param source track wbr".split())
_BLOCKS = set(
    "article aside blockquote body dd details div dl dt figcaption figure footer h1 h2 h3 h4 "
    "h5 h6 header hr li main ol p pre section summary table tr ul".split()
)


class _ReportText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip = []
        self.pre = False

    def handle_starttag(self, tag, attrs):
        if self.skip:
            if tag == self.skip[-1]:
                self.skip.append(tag)
            return
        attrs = dict(attrs)
        if (
            tag in _IGNORE
            or "hidden" in attrs
            or (attrs.get("aria-hidden") or "").lower() == "true"
            or _HIDDEN_STYLE.search(attrs.get("style") or "")
        ):
            if tag not in _VOID:
                self.skip.append(tag)
            return
        if tag in _BLOCKS:
            self.parts.append("\n\n")
        elif tag == "br":
            self.parts.append("\n")
        elif tag in {"td", "th", "small"}:
            self.parts.append(" ")
        if tag == "pre":
            self.pre = True

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip[-1]:
                self.skip.pop()
        elif tag in _BLOCKS:
            self.parts.append("\n\n")
            if tag == "pre":
                self.pre = False

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data if self.pre else re.sub(r"[ \t\n]+", " ", data))

    def extract(self, text):
        try:
            self.feed(text)
            self.close()
        except (AssertionError, ValueError) as exc:
            raise ValueError(
                "Не удалось разобрать HTML. Передайте отчёт в TXT или Markdown."
            ) from exc
        if self.skip:
            raise ValueError("В HTML есть незакрытый скрытый блок. Проверьте исходный файл.")
        return re.sub(r"\n(?:[ \t]*\n)+", "\n\n", "".join(self.parts))


def load_report(path: Path) -> str:
    path = path.expanduser()
    ext = path.suffix.lower()
    if ext not in {".md", ".txt", ".html"}:
        raise ValueError("Укажите отчёт в формате .md, .txt или .html")
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Для проверки нужен обычный файл без символической ссылки")
    # Check the opened descriptor as well, in case the path changed after lstat.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Для проверки нужен обычный файл")
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"Размер отчёта превышает {MAX_BYTES} байт. Разделите файл на части.")
    if b"\0" in data:
        raise ValueError("Нужен текстовый отчёт в UTF-8")
    try:
        text = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError as exc:
        raise ValueError("Сохраните отчёт в UTF-8") from exc
    if ext == ".html":
        text = _ReportText().extract(text)
    text = clean(text).strip()
    if not text:
        raise ValueError("В отчёте нет текста для проверки")
    return text


def chunks(text: str) -> list[str]:
    """Keep the exact input, including separators, even for very long paragraphs."""
    parts = []
    start = 0
    while start + CHUNK_CHARS < len(text):
        end = start + CHUNK_CHARS
        for sep in ("\n\n", "\n", " "):
            minimum = start if sep == "\n\n" else start + CHUNK_CHARS // 2
            boundary = text.rfind(sep, minimum, end)
            if boundary >= 0:
                end = boundary + len(sep)
                break
        parts.append(text[start:end])
        start = end
    if start < len(text):
        parts.append(text[start:])
    return parts
