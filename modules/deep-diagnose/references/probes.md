# Probe recipes (read only the matching subsection)

## INVENTORY / SOURCE
List actual MCP schemas and namespaces. For every relevant server, execute one narrow authorized read-only probe; record returned pages/counts/scope. A connectivity probe alone is not source inspection. Correct tool arguments from schema and error (e.g. max_tokens range), verify aliases before calling unknown service, and use a different source on repeated failure. Enumerate KB, documents, code, graph, DB, logs/events, incident attachments and test capability; mark unavailable or out of scope transparently.

## RULE
Search symptom and exact business terms, then follow linked primary requirements and exceptions; inspect relevant clauses with pagination, not just snippets. Bind applicability/version/date to incident. Record the exact rule and what observation would contradict it.

## CODE
Find producer and consumer of the value; use exact identifier/table/field search plus semantics. For a nested condition, carry ALL enclosing guards, ELSE/ELSIF, early returns, exception paths and assignments. Track value origin separately from branch selection. Follow indirect service calls, DB writers and event consumers until further paths cannot materially change the outcome. Pin revision and record incomplete index coverage. No guessed PL+ syntax; inspect real files.

## GRAPH
Start from known service/operation. Expand upstream and downstream neighbors; record visited nodes/edges and pending frontier. For each result check direction, page/limit and edge semantics. A shared table or event is a possible relation, not proof of execution. Search by operation/field/topic/alias if graph misses a relevant component.

## DATA / INCIDENT / EXPERIMENT
Use historical exports for actual values, event ordering and transaction state; distinguish settled/reversed/pending. Test DB/harness/logs are for orientation and verified read-only metadata ONLY; never retrieve business rows, search customer IDs, export records, run tests on that DB or use its values as evidence. Local offline synthetic calculations with fabricated inputs only, when authorized. See evidence-policy.md. Use exact decimal units, dates, keys and versions. For missing evidence, specify the smallest observation that distinguishes the remaining mechanisms; do not fabricate missing fields. An authorized offline synthetic calculation should vary one discriminator at a time and include negative control if feasible. It cannot establish historical execution.

## HYPOTHESIS / REVIEW
Examples of distinct mechanisms: input already wrong; rule selection wrong; correct calculation but incorrect allocation or downstream transformation; duplicate event vs duplicate final transaction; correct system behavior mistaken for fault. These are prompts, not a fixed list. For each candidate record a predicted observable difference, test it, and preserve contrary evidence. Reviewer independently attacks the leading claim, including scope and revision mismatch; never call unsupported a confirmed root cause.

## STOP / REPORT
Report expected vs actual value, first divergent transformation or branch, mechanism, relevant dependency, supporting evidence and rejected alternatives. For ambiguity or blocked inputs, give minimal discriminating evidence still required. Do not state that a case is proven if the gate does not allow it, and do not perform corrective writes.

## Deep search without drowning the model
- LocAgent-inspired: maintain structural neighborhood and bounded multi-hop frontier, using exact identifier search as a fallback rather than a full graph dump. Separate caller/callee and producer/consumer edges. Fetch one procedure/block with parent guards, then follow value-specific reads/writes. Recheck graph version against code.
- SWE-Search-inspired: retain alternative branches in queue; rank by ability to eliminate competing causal mechanisms per estimated tool cost. Do not claim actual MCTS: use explicit queue, dedup and escalation. Avoid preselected hypothesis counts and premature “all done”.
- OpenRCA 2.0-inspired: reverse locate cause from symptom, then forward reconstruct transformations and transitions to the same actual observed symptom. Mark possible-but-unobserved transitions.
- AgentRx-inspired: when candidate fails, locate first invalid assumption/tool call; correct it and invalidate dependent conclusions instead of restarting whole case. Persist actual tool receipts and error class; bounded retry with corrected schema.
- Compact workers: return source/locator, observation, conditions/limitations, next distinguishing question and receipt; not long transcripts. Use Python locally on authorized incident artifacts for exact decimal comparison/aggregation and preserve lineage. Never read/export TEST business data.
