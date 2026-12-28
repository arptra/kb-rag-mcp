// Browser-only, per-tab opaque aliases. No originals are placed in browser storage.
const names = new Map<string, string>()
export function digest(key: string) {
  if (!names.has(key)) names.set(key, crypto.randomUUID().replaceAll('-', '').slice(0, 12))
  return names.get(key)!
}
