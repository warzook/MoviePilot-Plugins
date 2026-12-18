import { computed, inject, onBeforeUnmount, ref } from 'vue'

const NATIVE_KEY = 'moviepilot:native'
const SDK_KEY = 'moviepilot:sdk'
const TOAST_KEY = 'moviepilot:toast'
const DEFAULT_PLUGIN_ID = 'DelayedUpload115'

function safeInject(key) {
  try {
    return inject(key, null)
  } catch {
    return null
  }
}

function detectAppRuntime(native) {
  if (native?.device) return true
  if (typeof window === 'undefined') return false
  try {
    const protocol = window.location?.protocol || ''
    const hostname = window.location?.hostname || ''
    return protocol === 'mp-plugin:' || hostname === 'plugin-shell.moviepilot.local'
  } catch {
    return false
  }
}

function detectThemeDark() {
  if (typeof document === 'undefined') return false
  try {
    const scheme = document.documentElement.getAttribute('data-glass-color-scheme')
    if (scheme === 'dark') return true
    if (scheme === 'light') return false
    const appEl = document.querySelector('.v-application')
    if (appEl?.classList.contains('v-theme--dark')) return true
    if (appEl?.classList.contains('v-theme--light')) return false
    if (document.documentElement.classList.contains('dark')) return true
    const bg = window.getComputedStyle(appEl || document.body).backgroundColor || ''
    const match = bg.match(/^rgba?\(([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)(?:[,\s/]+([\d.]+))?/)
    if (match && (match[4] === undefined || Number(match[4]) > 0.5)) {
      const lum =
        (0.2126 * Number(match[1]) + 0.7152 * Number(match[2]) + 0.0722 * Number(match[3])) / 255
      return lum < 0.52
    }
  } catch {
    // 忽略主题探测异常
  }
  return Boolean(window.matchMedia?.('(prefers-color-scheme: dark)')?.matches)
}

export function unwrapEnvelope(payload) {
  let data = payload
  if (data && typeof data === 'object' && 'data' in data && typeof data.success === 'boolean') {
    if (data.success === false) {
      throw new Error(data.message || '操作失败')
    }
    data = data.data
  }
  return data
}

export function usePluginHost(props) {
  const sdk = props.hostSdk ?? safeInject(SDK_KEY)
  const native =
    props.nativeHost ?? sdk?.native ?? safeInject(NATIVE_KEY) ?? null
  const toast = sdk?.ui?.toast ?? safeInject(TOAST_KEY)

  const pluginId = computed(() => props.pluginId || sdk?.context?.pluginId || DEFAULT_PLUGIN_ID)
  const isAppRuntime = computed(() => detectAppRuntime(native))
  const isDark = ref(detectThemeDark())

  const cleanups = []

  const syncTheme = () => {
    isDark.value = detectThemeDark()
  }

  if (typeof window !== 'undefined') {
    const media = window.matchMedia?.('(prefers-color-scheme: dark)')
    media?.addEventListener?.('change', syncTheme)
    cleanups.push(() => media?.removeEventListener?.('change', syncTheme))

    if (typeof MutationObserver === 'function' && typeof document !== 'undefined') {
      const observer = new MutationObserver(syncTheme)
      observer.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ['class', 'data-theme', 'data-glass-color-scheme'],
      })
      cleanups.push(() => observer.disconnect())
    }
  }

  onBeforeUnmount(() => {
    for (const cleanup of cleanups.splice(0)) {
      try {
        cleanup()
      } catch {
        // ignore
      }
    }
  })

  function endpoint(path) {
    const clean = String(path || '').replace(/^\/+/, '')
    return `plugin/${encodeURIComponent(pluginId.value)}/${clean}`
  }

  function apiClient() {
    return props.api ?? sdk?.api ?? null
  }

  async function request(method, path, data, options = {}) {
    const client = apiClient()
    const fn = client?.[method]
    if (typeof fn !== 'function') throw new Error('宿主 API 不可用')
    const config = { feedback: 'silent', timeout: 15000, ...options }
    return method === 'get' || method === 'delete'
      ? fn.call(client, endpoint(path), config)
      : fn.call(client, endpoint(path), data ?? {}, config)
  }

  function apiGet(path, options = {}) {
    return request('get', path, null, options)
  }

  function apiPost(path, data = {}, options = {}) {
    return request('post', path, data, options)
  }

  function notify(type, message) {
    if (!message) return
    try {
      const fn = toast?.[type]
      if (typeof fn === 'function') {
        fn.call(toast, message)
        return
      }
      if (type === 'warning') {
        if (typeof toast?.warning === 'function') toast.warning(message)
        else if (typeof toast?.info === 'function') toast.info(message)
      } else if (typeof toast?.info === 'function') {
        toast.info(message)
      }
    } catch {
      // ignore toast failure, 页面内仍显示横幅
    }
  }

  function haptic(style = 'light') {
    try {
      Promise.resolve(native?.device?.haptic?.(style)).catch(() => {})
    } catch {
      // ignore
    }
  }

  return {
    sdk,
    native,
    pluginId,
    isAppRuntime,
    isDark,
    apiGet,
    apiPost,
    notify,
    haptic,
    unwrap: unwrapEnvelope,
  }
}
