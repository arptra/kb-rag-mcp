import type { CaseState } from '../shared/types.ts'

type Row = Record<string, unknown>
type Witness = { index: number; line: number }
const protocols = new Set(['HTTP', 'KAFKA', 'SCHEDULED', 'GRPC', 'CLI', 'UNKNOWN'])
const isRow = (value: unknown): value is Row =>
  value !== null && typeof value === 'object' && !Array.isArray(value)
const isId = (value: unknown): value is string => typeof value === 'string' && value.trim().length > 0

// A duplicate ID does not identify a unique endpoint or proof.
function uniqueIds(rows: unknown[]) {
  const found = new Map<string, number>()
  const ambiguous = new Set<string>()
  rows.forEach((row, i) => {
    if (!isRow(row) || !isId(row.id)) return
    if (found.has(row.id)) ambiguous.add(row.id)
    else found.set(row.id, i)
  })
  for (const id of ambiguous) found.delete(id)
  return found
}

/** Allowlisted projection of src/service_map/models.py ServiceMapSnapshot v2.
 * Names and evidence text never leave the source. Indices in proof are one-based.
 */
export function parseServiceMap(raw: unknown): NonNullable<CaseState['links']> {
  if (
    !isRow(raw) ||
    raw.schema_version !== 2 ||
    !Array.isArray(raw.services) ||
    !Array.isArray(raw.dependencies) ||
    !Array.isArray(raw.evidence)
  ) {
    throw new Error('Ожидается полный снимок карты сервисов версии 2')
  }

  const aliases = new Map<string, string>()
  // Stable within the same inventory, regardless of array and traversal order.
  const services = [...uniqueIds(raw.services).keys()].sort()
  services.forEach((id, i) => aliases.set(id, 'Сервис ' + String(i + 1).padStart(2, '0')))

  const evidence = new Map<string, Witness>()
  for (const [id, i] of uniqueIds(raw.evidence)) {
    const line: unknown = raw.evidence[i].line
    if (typeof line === 'number' && Number.isSafeInteger(line) && line > 0) {
      evidence.set(id, { index: i + 1, line })
    }
  }

  // React Flow draws one edge per ordered pair. Keep one verifiable citation
  // per protocol, even if the snapshot contains many operations on that edge.
  const pairs = new Map<string, { from: string; to: string; proofs: Map<string, Witness> }>()
  for (const dep of raw.dependencies) {
    if (
      !isRow(dep) ||
      dep.resolved !== true ||
      dep.status !== 'confirmed' ||
      !isId(dep.source_service_id) ||
      !isId(dep.target_service_id) ||
      typeof dep.protocol !== 'string' ||
      !protocols.has(dep.protocol) ||
      !Array.isArray(dep.evidence_ids)
    )
      continue
    const from = aliases.get(dep.source_service_id)
    const to = aliases.get(dep.target_service_id)
    if (!from || !to || from === to) continue
    const key = from + '>' + to
    const pair = pairs.get(key) ?? { from, to, proofs: new Map<string, Witness>() }
    for (const ref of dep.evidence_ids) {
      const witness = isId(ref) && evidence.get(ref)
      if (!witness) continue
      const previous = pair.proofs.get(dep.protocol)
      if (!previous || previous.index > witness.index) pair.proofs.set(dep.protocol, witness)
    }
    if (pair.proofs.size) pairs.set(key, pair)
  }
  return [...pairs.keys()].sort().map((key) => {
    const { from, to, proofs } = pairs.get(key)!
    const proof = [...proofs.keys()]
      .sort()
      .map((protocol) => {
        const { index, line } = proofs.get(protocol)!
        return `${protocol} · свидетельство №${index} · строка ${line}`
      })
      .join(' / ')
    return { from, to, proof }
  })
}
