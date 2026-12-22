from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .access import git_env
from .code_search import CodeSearch
from .common import LIMIT, clean, dump, proc

SKIP = {
    ".git",
    ".idea",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
    "target",
    "__pycache__",
    ".gradle",
}
EXT = {
    ".md",
    ".txt",
    ".py",
    ".java",
    ".kt",
    ".kts",
    ".go",
    ".rs",
    ".js",
    ".ts",
    ".sql",
    ".xml",
    ".json",
    ".yaml",
    ".yml",
    ".log",
    ".jsonl",
    ".csv",
    ".properties",
    ".gradle",
    ".feature",
    ".scala",
    ".cs",
}
KB = {"files", "mcp", "kb_http", "graph_http"}
MAX_FILE = 2_000_000


def text_files(root):
    if not root.exists():
        raise FileNotFoundError("Нет доступа к файлу или каталогу источника")
    if root.is_file():
        yield root
        return
    for folder, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP and not d.startswith("."))
        for name in sorted(names):
            p = Path(folder, name)
            if eligible(p):
                yield p


def eligible(p):
    return (
        not p.is_symlink()
        and not p.name.startswith(".")
        and p.suffix.lower() in EXT
        and not re.search(r"credential|password|secret|token\.json", p.name, re.I)
    )


def response(out="", *, code=0, err="", version="", command=None):
    return {
        "code": code,
        "out": clean(out)[:LIMIT],
        "error": clean(err)[:1600],
        "version": version,
        "command": command or [],
    }


def subprocess_result(argv, cwd, timeout, data="", version="", *, env=None):
    code, out, err = proc(argv, cwd, data, timeout, env=env)
    return response(
        out, code=code, err=err or ("таймаут" if code == 124 else ""), version=version, command=argv
    )


class FixedEndpoint(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def remote(s, query, timeout):
    url = s["url"]
    if urllib.parse.urlsplit(url).scheme not in {"https", "http"}:
        raise ValueError("Ожидается HTTP(S) URL источника")
    endpoint = url.rstrip("/") + ("/api/v1/search" if s["kind"] == "kb_http" else "/api/search")
    fields = {"query": query, "top_k" if s["kind"] == "kb_http" else "limit": "4"}
    headers = {"Accept": "application/json"}
    if s.get("token_env"):
        token = os.environ.get(s["token_env"])
        if not token:
            raise ValueError("Не задана переменная с токеном источника")
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(endpoint + "?" + urllib.parse.urlencode(fields), headers=headers)
    with urllib.request.build_opener(FixedEndpoint()).open(req, timeout=timeout) as r:
        raw = r.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise ValueError("Ответ слишком велик; уточните запрос")
        obj = json.loads(raw)
        return response(
            json.dumps(obj, ensure_ascii=False, indent=2),
            version=r.headers.get("ETag", s.get("version", "")),
            command=["GET", endpoint, query],
        )


def mcp_request(source, action, timeout):
    module_path = str(Path(__file__).parent.parent)
    launcher = (
        "import sys;sys.path.insert(0,sys.argv[1]);from investigator.mcp_query import main;main()"
    )
    with tempfile.TemporaryDirectory() as work:
        code, out, err = proc(
            [source.get("python", sys.executable), "-c", launcher, module_path],
            work,
            dump({"source": source, "action": action, "timeout": timeout}),
            timeout,
            cap=2_000_000,
        )
    command = ["MCP", source["server"], action.get("tool", "tools/list")]
    if code:
        return response(code=code, err=err or f"Ошибка MCP, код {code}", command=command)
    try:
        data = json.loads(out)
    except ValueError:
        return response(
            code=65,
            err="Каталог или ответ MCP превысил лимит либо не является JSON",
            command=command,
        )
    if "tools" in data:
        return dict(response(", ".join(data["tools"]), command=command), tools=data["tools"])
    return dict(
        response(
            data["text"],
            command=command,
            version=(data.get("code_ref") or {}).get("revision") or source.get("version", ""),
        ),
        repositories=data["repositories"],
        graph_hits=data.get("graph_hits", []),
        code_ref=data.get("code_ref"),
    )


def mcp(s, query, timeout, probe=False):
    if not s.get("tool"):
        return mcp_request(s, {"action": "discover"}, timeout)
    args = dict(s.get("arguments", {}))
    args[s.get("query_field", "query")] = query
    return mcp_request(
        s, {"action": "probe" if probe else "call", "tool": s["tool"], "arguments": args}, timeout
    )


def git_args(*args):
    return ["git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.ext.allow=never", *args]


def git_remote(source, argv, cwd, timeout):
    key = source.get("ssh_key")
    result = subprocess_result(git_args(*argv), cwd, timeout, env=git_env(key))
    if key:
        result["error"] = result["error"].replace(key, "[SSH]")
    return result


def prepare(s, dest, timeout):
    if s["kind"] != "git":
        raise ValueError("Ожидался Git")
    result = git_remote(
        s, ["clone", "--no-hardlinks", "--", s["url"], str(dest)], dest.parent, timeout
    )
    if result["code"]:
        return result
    ref = s.get("revision") or "HEAD"
    rev = subprocess_result(
        git_args("rev-parse", "--verify", "--end-of-options", ref + "^{commit}"), dest, timeout
    )
    if rev["code"]:
        return rev
    sha = rev["out"].strip()
    res = subprocess_result(git_args("checkout", "--detach", sha), dest, timeout)
    if not res["code"]:
        res.update(out=sha, version=sha, command=result["command"] + ["(checkout)", sha])
    return res


def available_checks(s, root):
    if "checks" in s:
        return s["checks"]
    if root:
        if (root / "gradlew").is_file():
            return {"test": ["./gradlew", "test"]}
        if (root / "tests").is_dir() and any((root / "tests").glob("test_*.py")):
            return {"test": [sys.executable, "-m", "unittest", "discover", "-s", "tests"]}
        if (root / "mvnw").is_file():
            return {"test": ["./mvnw", "test"]}
    return {}


def snapshot(s):
    """Key repeated reads by source snapshot as well as action and input."""
    if s.get("version_file"):
        return hashlib.sha256(Path(s["version_file"]).read_bytes()).hexdigest()
    if s["kind"] not in {"files", "history_files"}:
        return s.get("version", "")
    fingerprint = hashlib.sha256()
    try:
        for path in text_files(Path(s["path"])):
            st = path.stat()
            fingerprint.update(
                dump([str(path), st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]).encode()
            )
    except OSError as exc:
        return "недоступен: " + type(exc).__name__
    return fingerprint.hexdigest()


def diagnostic_files(raw):
    if not isinstance(raw, dict) or len(raw) > 3:
        raise ValueError("Разрешено до трёх новых файлов теста")
    for name, contents in raw.items():
        path = Path(name)
        if (
            path.is_absolute()
            or any(v.startswith(".") for v in path.parts)
            or not any(
                path.is_relative_to(root)
                for root in ("tests", "src/test/java", "src/test/kotlin", "src/test/resources")
            )
            or path.suffix not in {".java", ".kt", ".py", ".json", ".csv"}
            or not isinstance(contents, str)
            or len(contents) > 12000
        ):
            raise ValueError("Недопустимый путь, тип или размер диагностического теста")
    return raw


def sandbox_test(image, clone, argv, data, timeout, version):
    import uuid

    container = "investigate-" + uuid.uuid4().hex
    cmd = [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=256",
        "--memory=2g",
        "--cpus=2",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--env",
        "HOME=/tmp",
        "--volume",
        str(clone) + ":/work",
        "--workdir",
        "/work",
        "--name",
        container,
        "-i",
        image,
        *argv,
    ]
    try:
        return subprocess_result(cmd, clone, timeout, data, version)
    finally:
        proc(["docker", "rm", "-f", container], clone, timeout=4)


def file_action(root, job, sha, timeout):
    import time

    root = root.resolve()
    until = time.monotonic() + timeout
    base = root if root.is_dir() else root.parent
    action = job["action"]
    if action == "read":
        rel = Path(job["path"])
        p = (base / rel).resolve()
        if (
            rel.is_absolute()
            or not p.is_relative_to(base)
            or (root.is_file() and p != root)
            or not eligible(p)
            or any(t.startswith(".") or t in SKIP for t in rel.parts)
        ):
            raise ValueError("Файл вне разрешённого набора")
        files = [p]
    else:
        files = text_files(root)
    terms = [v.casefold() for v in re.findall(r"[\w.-]+", job.get("query", ""))][:12]
    ranking = CodeSearch(job["query"]) if action == "search" and sha else None
    hits = []
    versions = hashlib.sha256()
    for path in files:
        if time.monotonic() > until:
            return response(code=124, err="Таймаут поиска; укажите точный файл")
        if not eligible(path) or not path.is_file() or path.stat().st_size > MAX_FILE:
            continue
        data = path.read_bytes()
        rows = data.decode("utf-8", errors="replace").splitlines()
        rel = path.relative_to(base).as_posix()
        versions.update(rel.encode() + hashlib.sha256(data).digest())
        if ranking:
            ranking.add(rel, rows)
            continue
        for n, line in enumerate(rows, 1):
            if action == "read":
                include = job["line"] <= n < job["line"] + 40
                score = 1
            else:
                if action == "lookup":
                    score = int(bool(terms) and all(t in line.casefold() for t in terms))
                else:
                    score = sum(t in line.casefold() or t in rel.casefold() for t in terms)
                include = bool(score)
            if include:
                hits.append((score, f"{rel}:{n}: {clean(line[:480])}"))
                if len(hits) >= 512:
                    hits = sorted(hits, key=lambda x: -x[0])[:40]
    if ranking:
        hits = ranking.ranked()
    out = "\n".join(row for _, row in sorted(hits, key=lambda x: -x[0])[:40])
    return response(
        out,
        version=sha or versions.hexdigest(),
        command=[action, str(root), job.get("path") or job.get("query"), str(job.get("line", 1))],
    )


def execute(s, root, job, version, timeout):
    kind, act = s["kind"], job["action"]
    if act == "clone":
        return prepare(s, root, timeout)
    if kind == "mcp":
        if act in {"discover", "call", "describe"}:
            return mcp_request(s, job, timeout)
        if act == "read":
            reader = dict(
                s,
                tool=s["read_tool"],
                query_field=s.get("read_field", "document_id"),
                arguments=s.get("read_arguments", {}),
            )
            return mcp(reader, job["path"], timeout)
        return mcp(s, job["query"], timeout)
    if kind in {"kb_http", "graph_http"}:
        return remote(s, job["query"], timeout)
    if kind == "lookup":
        with tempfile.TemporaryDirectory() as work:
            return subprocess_result(
                s["argv"], work, timeout, dump({"query": job["query"]}), s.get("version", "")
            )
    if act == "test":
        argv = available_checks(s, root)[job["check"]]
        with tempfile.TemporaryDirectory(prefix="investigate-test-") as work:
            clone = Path(work) / "repo"
            res = prepare({"kind": "git", "url": str(root), "revision": version}, clone, timeout)
            if res["code"]:
                return res
            data = dump(job["input"]) + "\n"
            files = diagnostic_files(job.get("files", {}))
            if files and not s.get("test_image"):
                raise ValueError("Для новых исполняемых тестов настройте локальный test_image")
            for name, contents in files.items():
                target = clone / name
                if (
                    target.resolve() != clone.resolve() / name
                    or target.is_symlink()
                    or target.exists()
                ):
                    raise ValueError("Диагностический тест может создать только новый файл в клоне")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(contents, encoding="utf-8")
            if s.get("test_image"):
                return sandbox_test(s["test_image"], clone, argv, data, timeout, version)
            return subprocess_result(argv, clone, timeout, data, version)
    if kind == "git" and job.get("revision"):
        with tempfile.TemporaryDirectory(prefix="investigate-revision-") as work:
            clone = Path(work) / "repo"
            res = prepare({"kind": "git", "url": str(root), "revision": version}, clone, timeout)
            if res["code"]:
                return res
            result = file_action(clone, job, version, timeout)
            result["command"] = ["git", str(root), "at", version, *result["command"][2:]]
            return result
    return file_action(root or Path(s["path"]), job, version if kind == "git" else "", timeout)


def probe(s, timeout=5):
    try:
        k = s["kind"]
        if k in {"files", "history_files"}:
            p = Path(s["path"])
            ok = os.access(p, os.R_OK) and (p.is_dir() or (p.is_file() and eligible(p)))
            return ok, "доступен для чтения" if ok else "нет читаемого источника"
        if k == "lookup":
            ok = shutil.which(s["argv"][0]) is not None
            return (
                ok,
                "адаптер найден; доступ к операции проверяется по её ID"
                if ok
                else "не найден адаптер",
            )
        if k == "git":
            r = git_remote(s, ["ls-remote", "--", s["url"], "HEAD"], None, timeout)
        elif k == "mcp":
            r = mcp(s, "", timeout, probe=True)
            if not r["code"] and "tools" in r:
                return bool(r["tools"]), "Инструменты: " + (
                    ", ".join(r["tools"]) or "доступных инструментов чтения нет"
                )
        else:
            r = remote(s, "investigate-doctor", timeout)
        return not r["code"], "проверка чтения прошла" if not r["code"] else r["error"][
            :220
        ] or f"код {r['code']}"
    except (OSError, ValueError, KeyError) as exc:
        return False, clean(str(exc))[:220]
