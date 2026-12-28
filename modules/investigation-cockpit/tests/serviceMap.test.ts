import assert from 'node:assert/strict'
import { test } from 'node:test'
import { parseServiceMap } from '../server/serviceMap.ts'

const dep = {
  id: 'secret-edge',
  source_service_id: 'private-a',
  target_service_id: 'private-b',
  target_hint: 'private-hint',
  protocol: 'HTTP',
  operation: 'private-operation',
  resolved: true,
  status: 'confirmed',
  confidence: 'HIGH',
  evidence_ids: ['missing', 'secret-e2'],
}
const snapshot = {
  schema_version: 2,
  services: ['private-b', 'private-a'].map((id) => ({
    id,
    name: 'private-name',
    repository: 'private-repo',
    repository_path: 'private-path',
    owner: 'private-owner',
  })),
  evidence: ['secret-e1', 'secret-e2'].map((id, i) => ({
    id,
    line: i + 34,
    snippet: 'private-snippet',
    file: 'private-file',
    repository: 'private-repo',
    extractor: 'private-extractor',
  })),
  dependencies: [dep],
}

test('confirmed directed edge includes only aliases, protocol, evidence position and line', () => {
  const result = parseServiceMap(snapshot)
  assert.deepEqual(result, [
    { from: 'Сервис 01', to: 'Сервис 02', proof: 'HTTP · свидетельство №2 · строка 35' },
  ])
  assert.deepEqual(parseServiceMap({ ...snapshot, services: [...snapshot.services].reverse() }), result)
  assert.doesNotMatch(JSON.stringify(result), /secret|private/)
})

test('merge duplicate edges and proofs per protocol while preserving reverse direction', () => {
  const dependencies = [
    dep,
    dep,
    { ...dep, protocol: 'KAFKA', evidence_ids: ['secret-e1', 'secret-e1'] },
    { ...dep, source_service_id: dep.target_service_id, target_service_id: dep.source_service_id },
  ]
  const result = parseServiceMap({ ...snapshot, dependencies })
  assert.deepEqual(result, [
    {
      from: 'Сервис 01',
      to: 'Сервис 02',
      proof: 'HTTP · свидетельство №2 · строка 35 / KAFKA · свидетельство №1 · строка 34',
    },
    { from: 'Сервис 02', to: 'Сервис 01', proof: 'HTTP · свидетельство №2 · строка 35' },
  ])
  assert.deepEqual(parseServiceMap({ ...snapshot, dependencies: dependencies.reverse() }), result)
})

test('no inference from a hint, operation, confidence, invalid endpoint or absent evidence', () => {
  const dependencies = [
    { status: 'inferred' },
    { status: 'rejected' },
    { status: 'unresolved' },
    { resolved: 'true' },
    { resolved: false },
    { target_service_id: null, target_hint: 'private-b' },
    { source_service_id: 'missing' },
    { target_service_id: 'missing' },
    { target_service_id: dep.source_service_id },
    { evidence_ids: [] },
    { evidence_ids: ['secret-e3'] },
    { evidence_ids: 'secret-e2' },
    { protocol: 'private-name' },
  ].map((change) => ({ ...dep, ...change }))
  assert.deepEqual(parseServiceMap({ ...snapshot, dependencies: [...dependencies, null, []] }), [])
  for (const line of [undefined, 0, '3', -1, 9.5, Number.NaN, Number.MAX_SAFE_INTEGER + 1]) {
    assert.deepEqual(parseServiceMap({ ...snapshot, evidence: [{ id: 'secret-e2', line }] }), [])
  }
  assert.deepEqual(
    parseServiceMap({ ...snapshot, services: [...snapshot.services, snapshot.services[0]] }),
    [],
  )
  assert.deepEqual(
    parseServiceMap({ ...snapshot, evidence: [...snapshot.evidence, snapshot.evidence[1]] }),
    [],
  )
})

test('wrong schema or overview-only file fails without echoing input', () => {
  for (const raw of [
    null,
    'secret',
    { ...snapshot, schema_version: '2' },
    { ...snapshot, schema_version: 1 },
    { ...snapshot, evidence: undefined },
    { schema_version: 2 },
  ]) {
    assert.throws(() => parseServiceMap(raw), { message: 'Ожидается полный снимок карты сервисов версии 2' })
  }
  assert.deepEqual(parseServiceMap({ schema_version: 2, services: [], dependencies: [], evidence: [] }), [])
})
