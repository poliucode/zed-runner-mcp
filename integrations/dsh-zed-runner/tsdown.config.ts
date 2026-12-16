import { defineConfig } from 'tsdown'

export default defineConfig([
  {
    name: 'host',
    entry: { index: 'src/host/index.ts' },
    outDir: 'lib',
    platform: 'node',
    target: 'node22',
    format: 'esm',
    dts: false,
    sourcemap: false,
    clean: false,
    outputOptions: { entryFileNames: 'index.js' },
  },
  {
    name: 'client',
    entry: { client: 'src/client/index.ts' },
    outDir: 'lib',
    platform: 'browser',
    target: 'chrome120',
    format: 'iife',
    dts: false,
    sourcemap: false,
    clean: false,
    outputOptions: { entryFileNames: 'client.js' },
  },
])
