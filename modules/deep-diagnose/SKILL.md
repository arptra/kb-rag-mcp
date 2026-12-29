---
name: deep-diagnose
description: Continue difficult banking business incident investigations with OpsHarness/GigaCode, using verified experience, persistent checkpoints, PL+/Java and cross-service paths, with strict separation of historical incident evidence and test environments.
---

# Deep Diagnose v2

Goal: establish what actually happened, why, and what correction is justified. The customer's or developer's initial explanation is a hypothesis. Do not stop at a plausible answer.

## Non-negotiable source boundary
- **Test DB/harness/logs: familiarization ONLY.** Inspect schema, table/column descriptions, keys, dependencies, permitted read-only metadata and generic implementation structure. Never fetch client/transaction rows, search production IDs, export/copy test records or use test amounts, rows, absence of rows, logs or execution results to confirm/refute the historical incident. No writes or test execution on this DB. If business data appears accidentally, discard it; do not persist it.
- Historical observations come only from authorized case-local incident artifacts with traceable production provenance. Complaint text is an allegation until corroborated. KB = intended behavior; code = possible behavior; graph = possible dependencies; memory = search hints. None establishes historical execution.
- Offline synthetic calculations using invented inputs may illustrate a mechanism; never claim historical proof. Unknown origin is inadmissible. Read [evidence-policy.md](references/evidence-policy.md) before all source access. This policy overrides any generic OpsHarness diagnostic recipe. For enforceable access controls, see [runtime-integration.md](references/runtime-integration.md).

## Start / resume
1. Resolve the actual OpsHarness root, current case and available runtime tools. Read native setup/diagnose, dataset profile, registered tools and applicable L1/L2/L3 guidance **if present**; do not run generic telemetry setup on arbitrary data or expose credentials. See [opsharness-memory.md](references/opsharness-memory.md).
2. Use a private case directory in the authorized contour. Run `python3 <skill>/scripts/state.py init <state.json> --question "<question>"`; reuse v2 state. For v1 use `migrate <old.json> --output <new.json>`; never use legacy verdicts as proof. Read [state.md](references/state.md) for schema.
3. Discover real MCP inventory, classify each source, check all relevant sources (including KB, code, indirect graph, metadata, incident exports); record actual errors and pagination. Unknown source: discover metadata only, do not query records. Retrieve at most three relevant VERIFIED method cards if available. No bulk memory or prior-case answers.
4. Set only approved time/tool limits. Checkpoint state before context compression/restart and after each verified result; see [state.md](references/state.md). Resume from frontier, never repeat completed equivalent checks unless source revision or question changed.

## One productive loop
Run `state.py next <state.json>` (same path for every worker). Coordinator is sole writer; workers return compact evidence packets.
- For a source or task: use actual schema and call the narrowest authorized probe. For TEST, prefer metadata tools; do not query business tables. Apply [probes.md](references/probes.md) for the current section only.
- Record source identity, origin, locator/revision, receipt, conclusion limits and lineage. Store raw authorized case evidence in place; record pointers, not copies. Checkpoint atomically. Deduplicate by source + revision + operation + question. Correct tool arguments after errors, switch paths when repeated retrieval adds nothing.
- Expand branches only when they could resolve an important uncertainty. Prioritize the check that rules out the most competing mechanisms cheaply, not the longest search. When stuck, change search modality (KB exact term, source identifier, value slicing, upstream/downstream graph), not just paraphrase the same query.
- Preserve expected/actual/first divergence/mechanism; trace every material enclosing PL+ guard or Java branch, exact decimal transformations and transitive services; verify causal path forward. Separate observed execution from possible path. Reframe if evidence contradicts original premise.
- Parallelize independent KB, code/graph, case-evidence tasks only if actual runtime permits; serialize dependent checks, deduplicate and merge via coordinator. Independent reviewer attempts falsification.

## Completion
Run `state.py gate <state.json>`. CONTINUE/REPAIR means resolve the requested next step within authorized scope/budget. Proven result needs historical evidence for actual, divergence and each causal transition, applicable rule, pinned code, alternatives tested and independent review. Unknown historical input means BLOCKED/AMBIGUOUS, even when code supports a compelling mechanism. Never fabricate or use test data to fill gaps. If material alternatives remain due to genuine limits, record them with the smallest needed artifact.
Preserve frontier on budget/end. Output expected vs actual, identified divergence, causal chain, source citations, rejected alternatives, correction recommendation (no writes), gaps. Separate historical facts, documented rules, possible mechanisms and test familiarization.
After a reviewed closed case, follow native evaluate/evolve workflow only in an isolated authorized staging session; main memory learns generalized verified methods, not answers. See [opsharness-memory.md](references/opsharness-memory.md).
