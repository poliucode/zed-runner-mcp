import { PLUGIN_ID } from '../shared/types.ts'
import { makeFactory } from './app.ts'

declare global {
  interface Window {
    __ModuleLoader__: { load(module: { id: string; factory: ReturnType<typeof makeFactory> }): void }
  }
}

window.__ModuleLoader__.load({ id: PLUGIN_ID, factory: makeFactory() })
