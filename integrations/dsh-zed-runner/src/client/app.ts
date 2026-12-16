import type * as React from 'react'
import { PLUGIN_ID, TAB_KIND, asRecord } from '../shared/types.ts'
import { en, namespace, zh, type LocaleKey } from './locales.ts'
import { createRunnerTabBody, frameClass, type RunnerTabProps } from './panel-tab.ts'

const slotName = 'sidebar.right.pane.tab'
type Dispose = () => void
type Translate = (key: LocaleKey) => string

interface Store<T> {
  getSnapshot(): T
  subscribe(listener: () => void): Dispose
}

interface WorkspaceController {
  list: Store<{ items: readonly { path?: string; sessionIds?: readonly string[] }[] }>
}

interface SessionController {
  list: Store<{ byId: Record<string, { cwd?: string } | undefined> }>
  using(
    sessionId: string, options: { source: 'controllerOperation' },
    operation: (ref: {
      binding: { session: { prompt(input: { type: 'text'; text: string }[], mode: 'queue'): Promise<unknown> } }
    }) => Promise<unknown>,
  ): Promise<unknown>
}

interface Shortcut {
  id: string
  label: () => string
  defaults: Record<string, { code: string; modifiers: string[] }>
  regions: string[]
  modals: string[]
  resolve(input: { target: Element | null }):
    { status: 'blocked'; reason: string } | { status: 'handled'; run: () => void }
}

export interface ClientContext {
  effect(register: () => Dispose, label?: string): unknown
  inject?(keys: string[], register: (ctx: ClientContext) => void): unknown
  get(key: 'workspaces', strict: false): WorkspaceController | undefined
  get(key: 'sessions', strict: false): SessionController | undefined
  locale: {
    register(namespace: string, dictionaries: { en: typeof en; zh: typeof zh }): Dispose
    bind(namespace: string): Translate
  }
  sidebarRightTabs: {
    register(definition: {
      id: string
      kind: string
      multiple: boolean
      keepMounted: boolean
      priority: 'extension'
      title(): string
      guide: { id: string; order: number; title(): string; description(): string; icon: React.ComponentType }[]
    }): Dispose
  }
  sidebarRight: {
    commandTarget(element: Element | null): object | undefined
    openTabFromTarget(kind: string, target: object): void
  }
  slots: {
    inject(name: string, register: () => Dispose): Dispose
    register(options: {
      name: string
      key: string
      locale: string
      inject(sessionId: string): RunnerTabProps
    }, component: React.ComponentType<RunnerTabProps>): Dispose
  }
  shortcuts?: { register(shortcut: Shortcut): Dispose }
}

export function sessionProps(ctx: ClientContext, sessionId: string, t: Translate): RunnerTabProps {
  return {
    sessionId,
    getWorkspacePath: () =>
      ctx.get('workspaces', false)?.list.getSnapshot().items.find((item) => item.sessionIds?.includes(sessionId))?.path ||
      ctx.get('sessions', false)?.list.getSnapshot().byId[sessionId]?.cwd,
    subscribeWorkspace: (listener) => {
      const workspaces = ctx.get('workspaces', false)?.list.subscribe(listener)
      const sessions = ctx.get('sessions', false)?.list.subscribe(listener)
      return () => { workspaces?.(); sessions?.() }
    },
    async sendToSession(text) {
      const sessions = ctx.get('sessions', false)
      if (!sessions) throw new Error(t('message.rejected'))
      const result = asRecord(await sessions.using(sessionId, { source: 'controllerOperation' }, (ref) =>
        ref.binding.session.prompt([{ type: 'text', text }], 'queue')))
      if (result?.ok === false) {
        const error = result.error
        const message = typeof error === 'string' ? error : asRecord(error)?.message
        throw new Error(typeof message === 'string' && message ? message : t('message.rejected'))
      }
    },
    messageRejected: () => t('message.rejected'),
  }
}

export function makeFactory() {
  return (require: (id: 'react') => typeof import('react')) => {
    const React = require('react')
    const RunnerTabBody = createRunnerTabBody({ React })
    function GuideIcon(): React.ReactElement {
      return React.createElement('svg', {
        width: 20, height: 20, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor',
        strokeWidth: 1.7, strokeLinecap: 'round', strokeLinejoin: 'round', 'aria-hidden': true,
      },
      React.createElement('rect', { x: 3, y: 4, width: 18, height: 13, rx: 2 }),
      React.createElement('path', { d: 'M8 21h8m-4-4v4M7 11h3l2-3 2 5 2-2h1' }))
    }

    return {
      name: PLUGIN_ID,
      inject: ['locale', 'slots', 'sidebarRightTabs', 'sidebarRight'],
      apply(ctx: ClientContext): void {
        const t = ctx.locale.bind(namespace)
        ctx.effect(() => ctx.locale.register(namespace, { zh, en }), 'Zed Runner copy')
        ctx.effect(() => ctx.sidebarRightTabs.register({
          id: PLUGIN_ID,
          kind: TAB_KIND,
          multiple: false,
          keepMounted: true,
          priority: 'extension',
          title: () => t('tab.title'),
          guide: [{
            id: 'open',
            order: 35,
            title: () => t('guide.title'),
            description: () => t('guide.description'),
            icon: GuideIcon,
          }],
        }), 'Zed Runner tab')

        ctx.effect(() => {
          const style = document.createElement('style')
          style.textContent = `.${frameClass} { width: 100%; height: 100%; border: 0; display: block; }`
          document.head.append(style)
          return () => style.remove()
        }, 'Zed Runner iframe stylesheet')

        ctx.effect(() => ctx.slots.inject(slotName, () => ctx.slots.register({
          name: slotName, key: PLUGIN_ID, locale: namespace,
          inject: (sessionId) => sessionProps(ctx, sessionId, t),
        }, RunnerTabBody)), 'Zed Runner tab body')

        ctx.inject?.(['shortcuts'], (scope) => {
          const shortcuts = scope.shortcuts
          if (!shortcuts) return
          const binding = { code: 'KeyU', modifiers: ['primary', 'shift'] }
          scope.effect(() => shortcuts.register({
            id: 'zed-runner.open',
            label: () => t('guide.title'),
            defaults: {
              'web:macos': binding,
              'web:windows': binding,
              'web:linux': binding,
            },
            regions: ['page', 'editable', 'terminal'],
            modals: [],
            resolve: ({ target: element }) => {
              const target = scope.sidebarRight.commandTarget(element)
              if (target === undefined) return { status: 'blocked', reason: t('shortcut.error') }
              return { status: 'handled', run: () => scope.sidebarRight.openTabFromTarget(TAB_KIND, target) }
            },
          }), 'Zed Runner shortcut')
        })
      },
    }
  }
}
