import { defineConfig } from 'vite'
import { resolve } from 'node:path'
export default defineConfig({
  esbuild: { jsx: 'automatic' },
  resolve: { alias: [{ find: /^\.\/digest\.ts$/, replacement: resolve('src/opaque.ts') }] },
  build: { assetsInlineLimit: 100000, chunkSizeWarningLimit: 1100 },
  server: { host: '127.0.0.1' },
})
