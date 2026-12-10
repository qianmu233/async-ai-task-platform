import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

const target = process.env.DEMO_BACKEND_URL || 'http://127.0.0.1:18080'
const proxy = Object.fromEntries(["/api"].map(path => [path, { target }]))

const status = {
  name: 'local-demo-status',
  configurePreviewServer(server) {
    server.middlewares.use('/__demo_status', (_request, response) => {
      response.setHeader('Content-Type', 'application/json')
      response.setHeader('Cache-Control', 'no-store')
      response.end(JSON.stringify({ app: 'async-task-console', backend: new URL(target).origin }))
    })
  },
}

export default defineConfig({
  plugins: [react(), tailwindcss(), status],
  resolve: { alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) } },
  server: { host: '127.0.0.1', port: 5173, strictPort: true, proxy },
  preview: { host: '127.0.0.1', port: 5173, strictPort: true, proxy },
})
