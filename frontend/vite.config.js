import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  build: {
    rollupOptions: {
      output: {
        // Long-lived vendor chunks: app deploys don't invalidate library caches
        manualChunks: {
          react: ['react', 'react-dom', 'react-router-dom'],
          mui: ['@mui/material', '@emotion/react', '@emotion/styled'],
          icons: ['@mui/icons-material'],
          query: ['@tanstack/react-query', 'axios', 'date-fns', 'react-hook-form'],
          charts: ['recharts'],
          dnd: ['@dnd-kit/core', '@dnd-kit/sortable', '@dnd-kit/utilities'],
        },
      },
    },
  },
  preview: { proxy: { '/api': { target: process.env.FAIRNEST_API_PROXY || 'http://localhost:8000', changeOrigin: true } } },
  server: {
    proxy: {
      '/api': {
        target: process.env.FAIRNEST_API_PROXY || 'http://localhost:8000',
        changeOrigin: true,
      },
    },
  },
})
