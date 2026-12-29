import react from '@vitejs/plugin-react';
import { defineConfig } from 'vitest/config';

export default defineConfig({
  base: './',
  plugins: [react()],
  build: {
    cssCodeSplit: false,
    chunkSizeWarningLimit: 2000,
    rollupOptions: {
      output: {
        entryFileNames: 'assets/index.js',
        chunkFileNames: 'assets/chunks/[name]-[hash].js',
        manualChunks(id) {
          if (id.includes('/node_modules/elkjs/')) return 'vendor-elk';
          if (/[/]node_modules[/](?:react|react-dom|scheduler)[/]/.test(id)) return 'vendor-react';
          if (id.includes('/node_modules/@xyflow/')) return 'vendor-flow';
        },
        assetFileNames: (asset) => asset.names.some((name) => name.endsWith('.css')) ? 'assets/index.css' : 'assets/[name][extname]',
      },
    },
  },
  test: { environment: 'jsdom', testTimeout: 20000, css: { include: [/styles\.css\?raw$/] } },
});
