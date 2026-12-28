export type Status = 'running' | 'success' | 'error' | 'pending' | 'unknown'
export type SourceKind =
  | 'mcp'
  | 'kb'
  | 'database'
  | 'repo'
  | 'file'
  | 'service'
  | 'check'
  | 'evidence'
  | 'tool'
export type EventKind = 'start' | 'agent' | 'call' | 'result' | 'end' | 'error' | 'notice' | 'approval'
export interface Action {
  id: string
  at: number
  kind: EventKind
  status: Status
  agent: string
  title: string
  detail?: string
  parent?: string
  task?: string
  callId?: string
  retryOf?: string
  tool?: string
  source?: string
  sourceKind?: SourceKind
  service?: string
  model?: string
  tokens?: number
  durationMs?: number
  clock?: 'source' | 'observed' | 'order'
  evidence?: string[]
}
export type HypStatus = 'new' | 'testing' | 'confirmed' | 'rejected' | 'insufficient'
export interface Hypothesis {
  id: string
  title: string
  status: HypStatus
  evidence: string[]
  checks: string[]
  against: string[]
  next?: string
}
export interface CaseState {
  complaint?: string
  goal?: string
  facts: string[]
  unknowns: string[]
  hypotheses: Hypothesis[]
  links?: { from: string; to: string; proof: string }[]
  result?: {
    cause?: string
    evidence?: string[]
    code?: string
    expected?: string
    actual?: string
    recommendation?: string
    open?: string[]
  }
}
export type ImportedState = { state: CaseState; events: Action[] }
export type Session = {
  id: string
  title: string
  origin: 'gigacode' | 'demo' | 'investigator' | 'opsharness' | 'probe' | 'services'
  live: boolean
  state?: CaseState
  snapshots?: { at: number; state: CaseState }[]
  events: Action[]
  issues: number
  /** Typed JSON records from the probe's stdout, including unrendered stream deltas. */
  jsonEvents?: number
  skipped?: number
  waiting?: boolean
}
export type Listing = Pick<Session, 'id' | 'title' | 'origin' | 'live'>
