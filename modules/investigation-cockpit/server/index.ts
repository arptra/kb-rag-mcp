import { Store } from './catalog.ts'
import { createCockpit } from './http.ts'
const port = Number(process.env.COCKPIT_PORT || 4317)
if (!Number.isInteger(port) || port < 1024 || port > 65535)
  throw Error('COCKPIT_PORT должен быть от 1024 до 65535')
const store = new Store()
try {
  await store.setup(process.argv.slice(2))
} catch {
  console.error(
    'Проверьте пути и форматы. Поддерживаются --watch FILE, --replay FILE, --investigator CASE, --ops FILE',
  )
  process.exit(1)
}
const server = createCockpit(store, port)
server.on('error', (err: NodeJS.ErrnoException) => {
  console.error('Не удалось открыть localhost:', err.code)
  process.exitCode = 1
  void store.close()
})
server.listen(port, '127.0.0.1', () =>
  console.log('GigaCode Investigation Cockpit · http://127.0.0.1:' + port),
)
for (const sig of ['SIGINT', 'SIGTERM'])
  process.on(sig, () => {
    server.close()
    server.closeAllConnections()
    void store.close()
  })
