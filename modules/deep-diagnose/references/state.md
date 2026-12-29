# Minimal state contract

The script creates one JSON file; edit it with a reliable JSON writer, preserving IDs and prior evidence. The initial state contains seven required source groups (not invented MCP server names). After discovery, fill `sources` with one row for each actually advertised MCP server, and add each discovered server ID to `inventory.server_ids`. Inventory completion requires a real discovery observation ID, even if no server is accessible. Never omit a server because it is inconvenient.

- `coverage` / `sources`: rows `{"id":"...", "status":"PENDING|PARTIAL|CHECKED|NOT_RELEVANT|BLOCKED", "evidence":["E1"], "note":"what was examined, what is missing, why irrelevant/blocked", "material":true}`. CHECKED means actual relevant query returned usable data or a verified bounded search; PARTIAL includes omitted pages, unsupported source region or incomplete material. NOT_RELEVANT needs a concrete case-specific reason, not just a generic label.
- `evidence`: `{"id":"E1","kind":"incident|rule|code|synthetic|query|error|inventory|review","locator":"actual document/version, file+SHA+line, tool event, or test receipt","observation":"short observation" }`. Contradictory facts are preserved. An evidence ID is a reference, not a proof.
- `tasks`: `{"id":"T1","target":"service/procedure/source","question":"what single uncertainty this check will resolve","priority":10,"status":"PENDING|DONE|BLOCKED","evidence":[],"material":true}`. Smaller priority runs first. Never mark DONE with only error evidence; do not remove pending tasks just to pass closure.
- `hypotheses`: `{"id":"H1","mechanism":"concrete cause","status":"OPEN|SUPPORTED|REFUTED|BLOCKED","evidence":[],"material":true}`. At least two distinct mechanisms before proven closure; never manufacture variants to hit a count. If no genuine alternatives exist, report insufficient justification for this strict gate.
- `claims`: `expected`, `actual`, `divergence`, `mechanism`, each `{"text":"...", "evidence":["..."]}`. Expected must cite rule evidence; actual and divergence must cite historical incident evidence; mechanism must cite code and historical incident facts. Where this cannot be established, report uncertainty.
- `review`: `{"status":"PENDING|PASSED|FAILED|UNAVAILABLE","independent":false,"evidence":[],"note":""}`. PASSED with independent reviewer and actual review evidence is required for proven closure.
- `budget`: optional explicit `max_seconds` and `max_tool_calls`; `tool_calls` is an observed count (if known), not an estimate. The script enforces recorded time/count when set; an external runtime supervisor must count actual tool events and enforce hard execution limits. Do not claim a recorded count is tamper-proof.
- `inventory`: `{"complete":false,"server_ids":[],"evidence":[]}`.

See `next` output for the current action. Its output is intentionally compact. Keep IDs unique. For an old state with schema mismatch, migrate a copy without deleting evidence or overwriting original case state.

Important: the script checks structure and referenced evidence IDs only. It neither queries MCP directly nor validates whether a model's claims about observations are factually true. Independent review and actual tool results are mandatory.

## v2 mandatory extension (supersedes v1 evidence schema)
Use schema 2. The case ID assigned on init is the scope key for this case; verify each artifact belongs to that case, not merely a matching identifier. The old definition of evidence.kind above is extended with orientation, graph, hint and allegation. All previously listed fields remain required; add source_registry, causal_chain, frontier and provenance fields. Every discovered server has a registry entry; register each separately classified tool or subsource with a unique ID when necessary. Add authorized local artifacts and code/requirements sources separately. For mixed servers, classify parent UNKNOWN and individual tools by real contour. Inventory still lists all actual server IDs.

Example record (fabricated IDs):
```json
{
 "id":"E1","kind":"incident","origin":"INCIDENT_EXPORT",
 "source_id":"local-case-export","operation":"read_case_artifact",
 "scope":"<state.case_id>","receipt":"<actual artifact digest or observed read event>",
 "locator":"<case export file, sheet, row, key>", "observation":"<verified observation>"
}
```
Registry: `"source_registry":{"runtime":"RUNTIME","local-case-export":"INCIDENT_EXPORT","test-schema-tool":"TEST"}`.
Use origins and operation compatibility in evidence-policy.md and provenance.py. TEST orientation requires `operation:"metadata",contains_rows:false` and actual metadata-only receipt. A derived record uses `origin:"DERIVED", parents:["E1","E2"]` and receipt/locator for actual computation. No parent record may be omitted. Historical conclusions may only reference proof origins, and SUPPORTED/REFUTED historical hypothesis status requires incident evidence. Keep a mechanism "OPEN" when it is just possible in code; if unable to disambiguate, mark it BLOCKED and record the missing observation. A hypothesis may arise from test orientation but its verdict may not depend on it.

`causal_chain`: ordered material transitions, e.g. `{"from":"received amount","to":"allocated debt","mechanism":"branch under version X","guard":"observed condition","evidence":["E1","C1"]}`. Each needs actual case incident evidence and code for the step; if a guard cannot be determined, do not claim a proven chain. Consecutive transitions share the exact boundary label. For multiple independent questions use separate state files linked by one coordinator instead of pretending a linear chain proves all answers.
`frontier`: material unexpanded graph branches, with direction, source locator, reason, and next task. Remove only after recording completed bounded inspection or documented blocker. Persist the complete frontier in checkpoints. 
`source_registry` and `authorize` are declarative checks, not authenticated runtime permissions. Never mark metadata/receipt as historical. Before a tool call use `state.py authorize <state.json> --source <classified ID> --operation <operation>`, then enforce actual tool+arguments via the host as described in runtime-integration.md.

Checkpoint after each completed wave or before context compaction:
```bash
python3 <skill>/scripts/state.py checkpoint <state.json>
python3 <skill>/scripts/state.py restore <checkpoint.json> --output <fresh-state.json>
```
State writer must use temp+rename and only coordinator writes. Checkpoint refuses structural REPAIR, hashes exact bytes, uses exclusive output and private permissions. Restore does not overwrite. No automatic trusted rollback: choose latest valid state, check scope, source revision and missing events after restart. Old schema: `state.py migrate <old.json> --output <fresh-state.json>` preserves original and initializes a clean v2 state. Inspect old task frontier as hints, recreate safe pending tasks, re-establish the real receipts; no automatic migration of previous evidence because it may include test data.
