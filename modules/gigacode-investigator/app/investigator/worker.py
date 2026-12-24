"""Private subprocess entry point. Each worker writes exactly one receipt."""

import json
import signal
import sys
import tempfile
import time
from pathlib import Path

from . import prompts
from .common import clean, dump, proc, write
from .roles import INSTRUCTIONS, PREVIOUS_INSTRUCTIONS
from .sources import execute, response


def model_input(role, payload, legacy=False, previous=False):
    instructions = (
        {
            "split": prompts.SPLIT,
            "plan": prompts.PLAN,
            "review": prompts.REVIEW,
            "smoke": prompts.SMOKE,
        }
        if legacy
        else PREVIOUS_INSTRUCTIONS
        if previous
        else INSTRUCTIONS
    )
    if role.startswith("claim_"):
        from .verify_prompts import INSTRUCTIONS as verification

        instructions = verification
    elif role == "experiment":
        if payload.get("attach_phase"):
            from .design import ATTACH as INSTRUCTION
        elif payload.get("active_phase"):
            from .design import INSTRUCTION, V1_INSTRUCTION

            if payload.get("v1"):
                INSTRUCTION = V1_INSTRUCTION
        else:
            from .experiments import INSTRUCTION

        instructions = {role: INSTRUCTION}
    elif role in {"brief", "audit_brief"}:
        from .brief import INSTRUCTIONS as brief_instructions

        instructions = brief_instructions
    if role in {"plan", "review", "devil"} and payload.get("active"):
        from .design import GUIDANCE, V1_GUIDANCE

        instructions = {role: instructions[role] + (V1_GUIDANCE if payload.get("v1") else GUIDANCE)}
    if payload.get("guided") and not payload.get("attach_phase"):
        from .diagnosis import EXTENSION, GUIDANCE

        detail = EXTENSION if payload.get("active") and role in {"plan", "review", "devil"} else ""
        instructions = {role: instructions[role] + GUIDANCE + detail}
    if payload.get("adaptive"):
        from .initiative import GUIDANCE

        instructions = {role: instructions[role] + GUIDANCE}
    if payload.get("scan_packet") and role == "code":
        from .graph_agent import SCAN

        instructions = {role: SCAN}
    elif payload.get("code_graph"):
        from .graph_agent import GUIDE, compact

        payload = compact(payload)
        if role in {"plan", "graph", "code", "review"}:
            instructions = {role: instructions[role] + "\n" + GUIDE}
    if payload.get("production_case"):
        from .boundary import GUIDANCE

        instructions = {role: instructions[role] + GUIDANCE}
    prompt = (
        prompts.COMMON
        + "\n"
        + instructions[role]
        + "\nJSON вход:\n"
        + dump(payload).replace("@", "\\u0040")
    )
    return prompt


def model(cli, role, payload, timeout, legacy=False, previous=False):
    prompt = model_input(role, payload, legacy, previous)
    with tempfile.TemporaryDirectory(prefix="investigate-cli-") as cwd:
        # Leave the worker enough time to classify a CLI login timeout and publish
        # its receipt before SIGALRM. The overall timeout still belongs to the case.
        budget = timeout - min(0.5, timeout / 10)
        code, out, err = proc([cli["command"], *cli["args"]], cwd, prompt + "\n", budget)
    # Only trust a failing process and its diagnostic stream. An answer from
    # the model claiming unavailable tools cannot disable the coordinator.
    if code and "SecretPersistenceError: GigaCode protected storage is unavailable" in err:
        return dict(
            response(
                code=code,
                err="GigaCode не открыл защищённое хранилище. Проверьте доступ в текущей сессии CLI.",
            ),
            cli_blocked="storage",
        )
    if code and "Failed to open browser automatically" in err and "[ссылка входа скрыта]" in err:
        return dict(
            response(
                code=code,
                err="GigaCode запрашивает вход. После авторизации продолжите расследование.",
            ),
            cli_blocked="login",
        )
    if code == 55 and "--max-tool-calls" in cli["args"]:
        return response(
            code=code,
            err="GigaCode исчерпал лимит вызовов инструментов. Роль должна передать checks координатору.",
        )
    if code:
        return response(code=code, err=err or f"CLI завершился с кодом {code}")
    text = out.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.partition("\n")[2][:-3].strip()
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        return response(code=65, err="CLI не вернул ожидаемый JSON. " + clean((err or text)[:260]))
    return response(dump(data), command=[cli["command"], *cli["args"]])


def main():
    job = json.load(sys.stdin)
    started = time.time()

    def interrupt(*_):
        raise TimeoutError("Исполнитель прерван или исчерпал бюджет времени")

    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGALRM, interrupt)
    signal.setitimer(signal.ITIMER_REAL, max(0.001, job["timeout"]))
    try:
        if job["type"] == "model":
            r = model(
                job["cli"],
                job["role"],
                job["payload"],
                job["timeout"],
                job.get("legacy", False),
                job.get("previous", False),
            )
            r["version"] = job["version"]
        else:
            r = execute(
                job["source"],
                Path(job["root"]) if job["root"] else None,
                job["action"],
                job["version"],
                job["timeout"],
            )
    except TimeoutError as exc:
        r = response(code=124, err=str(exc))
    except Exception as exc:
        r = response(code=1, err=f"{type(exc).__name__}: {exc}")
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    r.update(id=job["id"], start=started, end=time.time(), intent=job["intent"])
    write(Path(job["receipt"]), dump(r))
