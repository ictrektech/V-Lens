import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'path'

export default defineConfig(({ mode }) => {
  // API URL: Use env var for local dev, fall back to Docker service name
  const env = loadEnv(mode, process.cwd(), '')
  const apiTarget = env.VITE_API_URL || 'http://backend:18080'

  // Public base path. Local/standalone builds use '/', while the VOS package
  // builds with '/app/com.ictrek.invoice-manager/' so assets and API calls stay
  // under the gateway prefix.
  const rawBase = process.env.VITE_BASE_PATH || '/'
  const base = rawBase.endsWith('/') ? rawBase : `${rawBase}/`

  return {
    base,
    plugins: [react()],
    resolve: {
      alias: {
        '@': path.resolve(__dirname, './src'),
      },
    },
    server: {
      host: '0.0.0.0',
      port: 15173,
      proxy: {
        '/api': {
          target: apiTarget,
          changeOrigin: true,
        },
        '/mcp': {
          target: apiTarget,
          changeOrigin: true,
        },
      },
    },
  }
})
