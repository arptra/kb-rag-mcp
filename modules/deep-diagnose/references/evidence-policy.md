# Source and evidence policy (mandatory)

Classify every actual MCP or local source by contour and purpose before substantive calls. Do not trust server name alone, determine actual dataset from configured scope/schema/documentation. A server with mixed tools is UNKNOWN until each tool is classified; use separate source IDs per classified tool/subsource. Do not relax the policy to get a result.

| origin | permitted information | admissible role |
|---|---|---|
| INCIDENT_EXPORT | authorized historical case-local exports, receipts, production logs explicitly supplied for this case | actual incident facts; record incident scope/time and primary locator |
| COMPLAINT | user's description/ticket, developer assertion | claims to investigate, not established actual |
| REQUIREMENT | original applicable business requirement/version and business rule | expected behavior |
| REPOSITORY | exact code/config revision, applicability to incident if known | static possible mechanism |
| GRAPH | service/event/data dependency, graph version | possible paths |
| TEST | read-only schema/catalog/metadata; generic structure only | orientation, never a historical fact, never evidence of actual branch execution |
| LOCAL_SYNTHETIC | local offline calculations with invented values, if authorized | possibility/negative control, never history |
| MEMORY | verified method card or past experience | navigation hint only |
| RUNTIME | tool schema/discovery/error/review receipts | coverage and process only |
| UNKNOWN | only discovery/classification | no material evidence |
| DERIVED | computation with explicit evidence dependencies | inherits ALL origins transitively |

TEST: no SELECT from business-data tables, no customer/contract/account/transaction filters, no exports/dumps, no storage of test row contents, no copying via Python/bash/alternate MCP, no update/insert/delete/DDL, no procedures that could execute or mutate business state. Only metadata endpoints or read-only catalog queries positively verified as metadata; if generic SQL cannot enforce this, skip it. If credentials/contour uncertain, do not query. Do not repurpose tests supplied by standard OpsHarness. Local synthetic fixture is separate, fabricated inputs only. Never treat matching identifiers, zero rows, or test values as incident evidence.

Record direct evidence: origin, source_id from classified source inventory (or authorized local source), locator, receipt, scope (case ID for INCIDENT_EXPORT), observation summary. For a derived calculation record all parent evidence IDs; no invented origin or dropping ancestors. A primary receipt itself must be inspected. Record only pointers in retained data, and no test rows. A historical claim can use validated rule/code plus historical evidence but **must not depend on TEST, LOCAL_SYNTHETIC, MEMORY, COMPLAINT or UNKNOWN data**; hypotheses may be inspired by them but then rechecked independently. Test structure can be cited only under orientation. Review the actual direct artifact provenance, not labels assigned by the model. Negative evidence requires bounded complete relevant search, not no rows on another contour.

Example: complaint says duplicated payment. Test schema identifies debt table and relation (orientation). Historical attachment has posting ID, amount, date, actual distribution (fact). Applicable requirement defines precedence (rule). Pinned PL+ code shows branch conditions (possible mechanism). Derive expected allocation offline from historical inputs + rule. Compare with actual export and prove each material guard/transition from historical facts; if missing, state what field/event/version is needed. Do not fill missing value with a matching test row.
