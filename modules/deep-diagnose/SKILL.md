---
name: deep-diagnose
description: Investigate or resume a difficult business/technical incident in OpsHarness using MCP, business rules, source code and service graphs; continue until evidence, coverage and closure are checked.
---

# Deep Diagnose

**Do not answer the case yet.** The next action comes from a persistent work queue. An empty search, plausible answer or exhausted context is NOT completion.

## Start or resume
1. Read the case request and existing investigation artifacts. Respect approved scope, account permissions, and test/production boundaries. Use only authorized read-only sources; test execution must be expressly allowed.
2. Resolve the absolute path to this skill and use `python3 <skill>/scripts/state.py init <state.json> --question "<original question>"`. Use a private case directory; reuse an existing state file, do not overwrite it. Preserve existing genuine evidence, not previous verdicts as facts.
3. Read [references/state.md](references/state.md) for the exact state contract. Discover actual MCP server/tool schemas from the runtime; do not invent tools or assume an unavailable server is available. Populate the server inventory and required source groups. Only mark inventory complete after an actual discovery attempt.
4. Read the stock OpsHarness diagnose workflow if installed. Use its telemetry methods only when applicable. Do not force a time-window anomaly model onto a business calculation or read benchmark truth/labels as evidence.

## Execute ONE task at a time
Repeat this loop until the gate permits a terminal status:
1. Run `python3 <skill>/scripts/state.py next <state.json>`. Read only the indicated task and the matching section in [references/probes.md](references/probes.md).
2. Run a real tool query/read/test for that task. On error inspect the actual schema and retry with corrected arguments; on empty results vary the search or use a different permitted source. Never treat an error, truncated response or no rows as proof of absence.
3. Record a compact evidence record: observation, actual source/locator, kind, and ID of the tool call or artifact when available. Save state atomically (write temp and rename). Store sensitive source material only in its authorized location; use pointers, not copies.
4. Update the task status. Add newly discovered relevant paths and discriminating checks to the queue. Deduplicate by target + operation + unresolved question. No repeated identical successful request.
5. Run `next` again. **A task marked done requires positive evidence of what was inspected; a blocked task requires the observed obstacle.** If budget permits, continue all material open directions. Do not invent evidence to pass the gate.

## Mandatory analysis
- Compare expected behavior (primary business rule, applicable version) to actual incident evidence. Find the first divergence, then trace the input/value and enclosing branch guards through PL+/Java, database writes, event consumers and indirect calls.
- Retain competing mechanisms, including an incorrect premise. Use the smallest check that separates them. Record each result as supported/refuted/blocked; a synthetic reproduction does not establish a historical cause.
- Follow graph branches in both directions only while they could change the answer. Preserve pagination/frontier when results are incomplete.
- Reuse verified lessons from OpsHarness L2/L3 if relevant; not a substitute for current evidence.
- Before proven closure, have an independent reviewer try to disprove the mechanism when the runtime supports this; otherwise report the lack of independent review.

## Stop
Run `python3 <skill>/scripts/state.py gate <state.json>` before any final response. CONTINUE or REPAIR means execute its next step, not write a final report. If a real user-approved time/tool budget or access limit is hit, save the frontier and state why; do not claim proof.
The gate is a structural check, **not** a truth oracle. Report PROVEN only with corroborated incident evidence and independent review. Otherwise report AMBIGUOUS, BLOCKED or BUDGET_EXHAUSTED. Final report: answer the original question, explain first divergence, cite facts, alternatives and remaining checks. No unverified correction or production mutation.
