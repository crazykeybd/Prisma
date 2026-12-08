import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// https://vite.dev/config/
export default defineConfig({
  base: './',
  plugins: [react()],
  build: {
    // CentOS 7.9 ships Firefox 78 ESR as the system browser; keep the plot
    // workbench loadable there instead of emitting ES2021 syntax.
    target: ["firefox78"],
  },
})
