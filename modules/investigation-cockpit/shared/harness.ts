/** Read-only projection of one OpsHarness JSON file. A percentage is in [0, 100]. */
export interface Harness {
  kind: 'verifier' | 'evolver' | 'evaluation' | 'proposals' | 'stage' | 'promotion' | 'comparison'
  title: string
  status: 'success' | 'error' | 'unknown'
  summary: string
  rows: { label: string; value: number; before?: number; unit: '%' | 'ms' | 'tokens' | 'count' }[]
  notes: string[]
}
