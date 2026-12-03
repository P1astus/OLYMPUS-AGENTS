// Custom service worker (vite-plugin-pwa injectManifest): precache + push notifications.
// Minimal local types so we don't need the "webworker" lib alongside "DOM".
import { createHandlerBoundToURL, precacheAndRoute, cleanupOutdatedCaches } from 'workbox-precaching'
import { NavigationRoute, registerRoute } from 'workbox-routing'

interface PushData {
  json(): unknown
  text(): string
}
interface SWClient {
  url: string
  focus(): Promise<unknown>
  navigate?(url: string): Promise<unknown>
}
interface SWScope {
  __WB_MANIFEST: Array<string | { url: string; revision: string | null }>
  location: Location
  registration: {
    showNotification(title: string, options?: Record<string, unknown>): Promise<void>
  }
  clients: {
    matchAll(opts: { type: 'window'; includeUncontrolled: boolean }): Promise<SWClient[]>
    openWindow(url: string): Promise<unknown>
    claim(): Promise<void>
  }
  skipWaiting(): Promise<void>
  addEventListener(type: string, listener: (event: never) => void): void
}
interface ExtEvent {
  waitUntil(p: Promise<unknown>): void
}
interface PushEvt extends ExtEvent {
  data: PushData | null
}
interface ClickEvt extends ExtEvent {
  notification: { close(): void; data?: { url?: string } }
}

const sw = self as unknown as SWScope

cleanupOutdatedCaches()
precacheAndRoute((self as unknown as Pick<SWScope, '__WB_MANIFEST'>).__WB_MANIFEST)
// SPA shell for navigations; never for the API.
registerRoute(new NavigationRoute(createHandlerBoundToURL('index.html'), { denylist: [/^\/api\//] }))

sw.addEventListener('install', () => {
  void sw.skipWaiting()
})
sw.addEventListener('activate', (e: ExtEvent) => {
  e.waitUntil(sw.clients.claim())
})

interface Payload {
  title?: string
  body?: string
  url?: string
}

sw.addEventListener('push', (event: PushEvt) => {
  let p: Payload = {}
  try {
    p = (event.data?.json() as Payload) ?? {}
  } catch {
    p = { body: event.data?.text() }
  }
  event.waitUntil(
    sw.registration.showNotification(p.title || 'Olympus', {
      body: p.body ?? '',
      icon: '/pwa-192.png',
      badge: '/pwa-192.png',
      data: { url: p.url || '/' },
    }),
  )
})

sw.addEventListener('notificationclick', (event: ClickEvt) => {
  event.notification.close()
  const target = new URL(event.notification.data?.url || '/', sw.location.origin).href
  event.waitUntil(
    (async () => {
      const wins = await sw.clients.matchAll({ type: 'window', includeUncontrolled: true })
      const win = wins.find((w) => w.url.startsWith(sw.location.origin))
      if (win) {
        await win.focus()
        if (win.navigate) {
          try {
            await win.navigate(target)
          } catch {
            /* ignore */
          }
        }
      } else {
        await sw.clients.openWindow(target)
      }
    })(),
  )
})
