<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { usePluginHost } from '../utils/host'

// 首页仪表板小组件：展示插件运行状态、四项核心指标与当前上传 / 最近动态，
// 点击「控制台」跳转到 115延迟上传 全页。
const props = defineProps({
  config: { type: Object, default: () => ({}) },
  allowRefresh: { type: Boolean, default: true },
  api: { type: Object, default: null },
  hostSdk: { type: Object, default: null },
  nativeHost: { type: Object, default: null },
  pluginId: { type: String, default: '' },
  sourcePluginId: { type: String, default: '' },
})

const host = usePluginHost(props)

const REFRESH_MS = 30000
const STALE_MS = 10000

const state = ref(null)
const loading = ref(true)
const refreshing = ref(false)
const errorText = ref('')

let loadToken = 0
let timer = null
let lastLoadedAt = 0
let mounted = false

const hasState = computed(() => state.value !== null && state.value !== undefined)
const statusTone = computed(() => state.value?.status_tone || 'neutral')
const statusLabel = computed(() => {
  if (state.value?.status_label) return state.value.status_label
  return loading.value ? '读取中' : '未知'
})

const subtitle = computed(() => {
  const data = state.value
  if (!data) return '本地目录延迟上传到 115 网盘'
  if (!data.enabled) return '插件未启用 · 请在插件设置中启用'
  const parts = []
  if (data.last_scan_text) parts.push(`最近扫描 ${data.last_scan_text}`)
  const count = data.mappings?.length || 0
  if (count) parts.push(`${count} 个目录`)
  if (data.settings?.delay_minutes) parts.push(`延迟 ${data.settings.delay_minutes} 分钟`)
  if (data.settings?.rapid_only) parts.push('仅秒传')
  return parts.join(' · ') || '等待首次扫描'
})

const metrics = computed(() => {
  const m = state.value?.metrics || {}
  const items = [
    {
      key: 'today',
      label: '今日成功',
      value: m.today_uploaded ?? 0,
      tone: 'success',
      note: m.today_uploaded_size || '按最近记录统计',
      hint: '',
    },
    {
      key: 'pending',
      label: '待上传',
      value: m.pending ?? 0,
      tone: 'info',
      note: m.pending_size || '暂无等待任务',
      hint: m.pending_size ? m.pending_note || '' : '',
    },
    {
      key: 'watching',
      label: '观察中',
      value: m.watching ?? 0,
      tone: 'warning',
      note: m.watching_size || '等待大小与时间稳定',
      hint: '',
    },
    {
      key: 'failed',
      label: '失败',
      value: m.failed ?? 0,
      tone: 'error',
      note: m.failed_size || '没有失败任务',
      hint: '',
    },
  ]
  return items.map(item => ({
    ...item,
    zero: Number(item.value) === 0,
    alert: item.tone === 'error' && Number(item.value) > 0,
  }))
})

const current = computed(() => {
  const data = state.value
  if (!data) return null
  if (Array.isArray(data.currents) && data.currents.length) return data.currents[0]
  return data.current || null
})

const currentPercent = computed(() => {
  const cur = current.value
  if (!cur || cur.percent == null) return null
  const value = Number(cur.percent)
  if (!Number.isFinite(value)) return null
  return Math.max(0, Math.min(100, value))
})

const currentFoot = computed(() => {
  const cur = current.value
  if (!cur) return ''
  if (cur.percent_text) return cur.percent_text
  return cur.phase_note || cur.elapsed || ''
})

const recent = computed(() => {
  const list = Array.isArray(state.value?.history) ? state.value.history : []
  return list.slice(0, 3).map((entry, index) => ({
    key: entry.key || `${entry.name || 'item'}-${index}`,
    name: entry.name || '未知文件',
    tone: entry.action_tone || 'neutral',
    label: entry.action_label || '记录',
    meta: [entry.size, entry.time].filter(Boolean).join(' · '),
  }))
})

const notice = computed(() => {
  if (errorText.value) {
    return { tone: 'err', title: '加载失败', text: errorText.value, retry: true }
  }
  if (state.value && !state.value.enabled) {
    return {
      tone: 'warn',
      title: '插件未启用',
      text: '请在插件设置中启用「115延迟上传」后查看监控数据',
    }
  }
  return null
})

function nudgeGridResize() {
  if (typeof window === 'undefined') return
  const run = () => window.dispatchEvent(new Event('resize'))
  if (typeof requestAnimationFrame === 'function') requestAnimationFrame(run)
  else run()
}

async function loadState({ silent = false, force = false } = {}) {
  const token = ++loadToken
  if (!silent) loading.value = true
  if (force) refreshing.value = true
  try {
    const data = host.unwrap(await host.apiGet('state', { timeout: 12000 }))
    if (token !== loadToken) return
    state.value = data && typeof data === 'object' ? data : null
    errorText.value = ''
    lastLoadedAt = Date.now()
  } catch (error) {
    if (token !== loadToken) return
    if (!silent || !hasState.value) errorText.value = error?.message || '读取运行状态失败'
  } finally {
    if (token === loadToken) {
      loading.value = false
      refreshing.value = false
      nudgeGridResize()
    }
  }
}

function reload(force = false) {
  if (force && refreshing.value) return
  if (loading.value && !hasState.value) return
  void loadState({ silent: hasState.value, force })
}

function openPage() {
  const path = `/plugin-app/${encodeURIComponent(host.pluginId.value)}/main`
  const fallback = () => {
    if (typeof window === 'undefined') return
    try {
      window.location.hash = `#${path}`
    } catch {
      // ignore
    }
  }
  const navigation = host.sdk?.navigation
  if (typeof navigation?.push === 'function') {
    try {
      const result = navigation.push({ path })
      if (result && typeof result.then === 'function') {
        result
          .then(res => {
            if (res && res.success === false) fallback()
          })
          .catch(fallback)
      } else if (result && result.success === false) {
        fallback()
      }
      return
    } catch {
      // 回退到 hash 路由
    }
  }
  fallback()
}

function startTimer() {
  stopTimer()
  if (!props.allowRefresh || timer) return
  timer = setInterval(() => {
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
    void loadState({ silent: hasState.value })
  }, REFRESH_MS)
}

function stopTimer() {
  if (timer) {
    clearInterval(timer)
    timer = null
  }
}

function onVisibilityChange() {
  if (typeof document === 'undefined' || document.visibilityState !== 'visible') return
  if (!props.allowRefresh || Date.now() - lastLoadedAt < STALE_MS) return
  void loadState({ silent: hasState.value })
}

watch(
  () => props.allowRefresh,
  enabled => {
    if (enabled) {
      if (mounted && Date.now() - lastLoadedAt >= STALE_MS) {
        void loadState({ silent: hasState.value })
      }
      startTimer()
    } else {
      stopTimer()
    }
  },
)

watch(
  () => props.config,
  () => {
    if (mounted && props.allowRefresh) void loadState({ silent: hasState.value })
  },
  { deep: true },
)

onMounted(async () => {
  await loadState()
  mounted = true
  startTimer()
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibilityChange)
  }
})

onBeforeUnmount(() => {
  loadToken += 1
  stopTimer()
  if (typeof document !== 'undefined') {
    document.removeEventListener('visibilitychange', onVisibilityChange)
  }
})
</script>

<template>
  <VCard class="du-dash" :class="{ 'du-dark': host.isDark.value }">
    <div class="du-dash-body">
      <div class="du-dash-head">
        <div class="du-dash-brand">
          <span class="du-dash-icon" aria-hidden="true">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <path d="M12 16V8" />
              <path d="M8.5 11.5 12 8l3.5 3.5" />
              <path d="M7 18a4.5 4.5 0 0 1-.7-8.95A6 6 0 0 1 18 10.5a3.75 3.75 0 0 1 .25 7.5H7Z" />
            </svg>
          </span>
          <div class="du-dash-heading">
            <div class="du-dash-title-row">
              <div class="du-dash-title">115延迟上传</div>
              <span class="du-dash-status" :class="`tone-${statusTone}`">
                <span class="du-dash-status-dot"></span>
                {{ statusLabel }}
              </span>
            </div>
            <div class="du-dash-sub" :title="subtitle">{{ subtitle }}</div>
          </div>
        </div>
        <div class="du-dash-actions">
          <button
            type="button"
            class="du-dash-iconbtn"
            :class="{ spin: refreshing || (loading && !hasState) }"
            title="刷新状态"
            aria-label="刷新状态"
            :disabled="refreshing"
            @click="reload(true)"
          >
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <path d="M21 12a9 9 0 1 1-2.6-6.4" />
              <path d="M21 3v6h-6" />
            </svg>
          </button>
          <button type="button" class="du-dash-open" @click="openPage">
            <span>控制台</span>
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M9 6l6 6-6 6" />
            </svg>
          </button>
        </div>
      </div>

      <div v-if="loading && !hasState" class="du-dash-skeleton" aria-hidden="true">
        <div class="du-dash-skel-row">
          <span v-for="n in 4" :key="`k${n}`" class="du-dash-skel du-dash-skel--kpi"></span>
        </div>
        <span class="du-dash-skel du-dash-skel--list"></span>
      </div>

      <div v-else-if="notice" class="du-dash-notice" :class="`du-dash-notice--${notice.tone}`">
        <b>{{ notice.title }}</b>
        <span>{{ notice.text }}</span>
        <button v-if="notice.retry" type="button" class="du-dash-link" @click="reload()">重试</button>
      </div>

      <template v-else>
        <div class="du-dash-kpis">
          <div
            v-for="item in metrics"
            :key="item.key"
            class="du-dash-kpi"
            :class="[`tone-${item.tone}`, { 'is-zero': item.zero, 'is-alert': item.alert }]"
          >
            <div class="du-dash-kpi-head">
              <span class="du-dash-kpi-icon" aria-hidden="true">
                <svg v-if="item.tone === 'success'" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M20 6 9 17l-5-5" />
                </svg>
                <svg v-else-if="item.tone === 'info'" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                  <circle cx="12" cy="12" r="9" />
                  <path d="M12 7v5l3.2 2" />
                </svg>
                <svg v-else-if="item.tone === 'warning'" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M2 12s3.6-6.5 10-6.5S22 12 22 12s-3.6 6.5-10 6.5S2 12 2 12Z" />
                  <circle cx="12" cy="12" r="2.6" />
                </svg>
                <svg v-else width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M10.3 3.9 2.6 17a2 2 0 0 0 1.7 3h15.4a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z" />
                  <path d="M12 9v4" />
                  <path d="M12 17h.01" />
                </svg>
              </span>
              <span class="du-dash-kpi-label">{{ item.label }}</span>
            </div>
            <span class="du-dash-kpi-value">{{ item.value }}</span>
            <span class="du-dash-kpi-note" :title="item.note">{{ item.note }}</span>
            <span v-if="item.hint" class="du-dash-kpi-hint" :title="item.hint">
              <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <circle cx="12" cy="12" r="9" />
                <path d="M12 7v5l3.2 2" />
              </svg>
              <span>{{ item.hint }}</span>
            </span>
          </div>
        </div>

        <div class="du-dash-activity">
          <template v-if="current">
            <div class="du-dash-act-head">
              <span class="du-dash-act-title">正在上传</span>
              <span class="du-dash-chip" :class="`tone-${current.phase_tone || 'info'}`">
                {{ current.phase_label || '上传中' }}
              </span>
            </div>
            <div class="du-dash-upload">
              <div class="du-dash-upload-top">
                <span class="du-dash-upload-name" :title="current.name">{{ current.name }}</span>
                <span class="du-dash-upload-meta">{{ currentFoot }}</span>
              </div>
              <div
                class="du-dash-progress"
                :class="{ 'du-dash-progress--determinate': currentPercent != null }"
                role="progressbar"
                aria-label="上传进度"
                :aria-valuemin="currentPercent != null ? 0 : undefined"
                :aria-valuemax="currentPercent != null ? 100 : undefined"
                :aria-valuenow="currentPercent != null ? currentPercent : undefined"
              >
                <span
                  class="du-dash-progress-bar"
                  :style="currentPercent != null ? { width: `${currentPercent}%` } : {}"
                ></span>
              </div>
              <div class="du-dash-upload-foot">
                <span class="du-dash-upload-dest" :title="current.dest">{{ current.dest }}</span>
                <span v-if="current.size_text" class="du-dash-upload-size">{{ current.size_text }}</span>
              </div>
            </div>
          </template>
          <template v-else>
            <div class="du-dash-act-head">
              <span class="du-dash-act-title">最近动态</span>
              <span class="du-dash-act-sub">
                {{ recent.length ? `共 ${state?.history_total ?? recent.length} 条记录` : '暂无记录' }}
              </span>
            </div>
            <ul v-if="recent.length" class="du-dash-recent">
              <li v-for="item in recent" :key="item.key" class="du-dash-recent-item">
                <span class="du-dash-recent-dot" :class="`tone-${item.tone}`"></span>
                <span class="du-dash-recent-name" :title="item.name">{{ item.name }}</span>
                <span class="du-dash-recent-label" :class="`tone-${item.tone}`">{{ item.label }}</span>
                <span class="du-dash-recent-meta">{{ item.meta }}</span>
              </li>
            </ul>
            <div v-else class="du-dash-empty">暂无上传记录，等待下一轮扫描</div>
          </template>
        </div>
      </template>
    </div>
  </VCard>
</template>

<style scoped>
/* 亮色主题变量：主题色与观影报告一致为 #00c8c8 */
.du-dash {
  --accent: #00c8c8;
  --accent-strong: #00a8a8;
  --accent-soft: rgba(0, 200, 200, 0.12);
  --text: #0f2e2a;
  --text-2: #4d6b66;
  --text-3: #8aa19c;
  --border: rgba(15, 82, 74, 0.1);
  --chip: rgba(15, 82, 74, 0.045);
  --tone-success: #16a34a;
  --tone-success-strong: #15803d;
  --tone-success-soft: rgba(22, 163, 74, 0.13);
  --tone-success-faint: rgba(22, 163, 74, 0.05);
  --tone-success-strong-soft: rgba(22, 163, 74, 0.22);
  --tone-success-line: rgba(22, 163, 74, 0.26);
  --tone-success-line-strong: rgba(22, 163, 74, 0.5);
  --tone-success-bar: linear-gradient(180deg, #34d399, #16a34a);
  --tone-info: #00a8a8;
  --tone-info-strong: #008b8b;
  --tone-info-soft: rgba(0, 200, 200, 0.13);
  --tone-info-faint: rgba(0, 200, 200, 0.055);
  --tone-info-strong-soft: rgba(0, 200, 200, 0.22);
  --tone-info-line: rgba(0, 200, 200, 0.28);
  --tone-info-line-strong: rgba(0, 200, 200, 0.55);
  --tone-info-bar: linear-gradient(180deg, #33dede, #00a8a8);
  --tone-warning: #d97706;
  --tone-warning-strong: #b45309;
  --tone-warning-soft: rgba(217, 119, 6, 0.13);
  --tone-warning-faint: rgba(217, 119, 6, 0.05);
  --tone-warning-strong-soft: rgba(217, 119, 6, 0.22);
  --tone-warning-line: rgba(217, 119, 6, 0.28);
  --tone-warning-line-strong: rgba(217, 119, 6, 0.52);
  --tone-warning-bar: linear-gradient(180deg, #fbbf24, #d97706);
  --tone-error: #dc2626;
  --tone-error-strong: #b91c1c;
  --tone-error-soft: rgba(220, 38, 38, 0.11);
  --tone-error-faint: rgba(220, 38, 38, 0.045);
  --tone-error-strong-soft: rgba(220, 38, 38, 0.2);
  --tone-error-line: rgba(220, 38, 38, 0.26);
  --tone-error-line-strong: rgba(220, 38, 38, 0.5);
  --tone-error-bar: linear-gradient(180deg, #f87171, #dc2626);
  --tone-neutral: #64748b;
  --tone-neutral-soft: rgba(100, 116, 139, 0.12);
  --tone-rapid: #0891b2;
  --tone-rapid-soft: rgba(8, 145, 178, 0.12);
  position: relative;
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, 'PingFang SC', 'HarmonyOS Sans SC',
    'Microsoft YaHei', 'Segoe UI', Roboto, sans-serif;
  font-size: 13px;
  line-height: 1.45;
  container-type: inline-size;
  -webkit-font-smoothing: antialiased;
}

/* 暗色主题：透明玻璃叠加，与插件详情页保持一致 */
.du-dash.du-dark {
  --accent-strong: #33dede;
  --accent-soft: rgba(0, 200, 200, 0.16);
  --text: #eef7f5;
  --text-2: rgba(238, 247, 245, 0.74);
  --text-3: rgba(238, 247, 245, 0.48);
  --border: rgba(255, 255, 255, 0.1);
  --chip: rgba(255, 255, 255, 0.06);
  --tone-success: #4ade9c;
  --tone-success-strong: #6ee7b7;
  --tone-success-soft: rgba(74, 222, 156, 0.16);
  --tone-success-faint: rgba(74, 222, 156, 0.06);
  --tone-success-strong-soft: rgba(74, 222, 156, 0.26);
  --tone-success-line: rgba(74, 222, 156, 0.3);
  --tone-success-line-strong: rgba(74, 222, 156, 0.55);
  --tone-success-bar: linear-gradient(180deg, #86efac, #4ade9c);
  --tone-info: #33dede;
  --tone-info-strong: #7ff0ec;
  --tone-info-soft: rgba(0, 200, 200, 0.16);
  --tone-info-faint: rgba(0, 200, 200, 0.06);
  --tone-info-strong-soft: rgba(0, 200, 200, 0.26);
  --tone-info-line: rgba(0, 200, 200, 0.3);
  --tone-info-line-strong: rgba(0, 200, 200, 0.55);
  --tone-info-bar: linear-gradient(180deg, #7ff0ec, #33dede);
  --tone-warning: #fbbf24;
  --tone-warning-strong: #fcd34d;
  --tone-warning-soft: rgba(251, 191, 36, 0.16);
  --tone-warning-faint: rgba(251, 191, 36, 0.06);
  --tone-warning-strong-soft: rgba(251, 191, 36, 0.26);
  --tone-warning-line: rgba(251, 191, 36, 0.32);
  --tone-warning-line-strong: rgba(251, 191, 36, 0.55);
  --tone-warning-bar: linear-gradient(180deg, #fde68a, #fbbf24);
  --tone-error: #f87171;
  --tone-error-strong: #fca5a5;
  --tone-error-soft: rgba(248, 113, 113, 0.14);
  --tone-error-faint: rgba(248, 113, 113, 0.055);
  --tone-error-strong-soft: rgba(248, 113, 113, 0.24);
  --tone-error-line: rgba(248, 113, 113, 0.32);
  --tone-error-line-strong: rgba(248, 113, 113, 0.55);
  --tone-error-bar: linear-gradient(180deg, #fca5a5, #f87171);
  --tone-neutral: rgba(238, 247, 245, 0.62);
  --tone-neutral-soft: rgba(255, 255, 255, 0.1);
  --tone-rapid: #33dede;
  --tone-rapid-soft: rgba(0, 200, 200, 0.16);
}

.du-dash *,
.du-dash *::before,
.du-dash *::after {
  box-sizing: border-box;
}

.du-dash-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 16px 18px 18px;
}

.du-dash-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.du-dash-brand {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}
.du-dash-icon {
  width: 34px;
  height: 34px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 11px;
  background: var(--accent-soft);
  color: var(--accent-strong);
}
.du-dash-heading {
  min-width: 0;
}
.du-dash-title-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}
.du-dash-title {
  font-size: 15px;
  font-weight: 700;
  letter-spacing: -0.2px;
  line-height: 1.2;
}
.du-dash-status {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  color: var(--tone-neutral);
  background: var(--tone-neutral-soft);
  white-space: nowrap;
}
.du-dash-status-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}
.du-dash-sub {
  margin-top: 2px;
  font-size: 12px;
  color: var(--text-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.du-dash-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-left: auto;
}
.du-dash-iconbtn {
  width: 30px;
  height: 30px;
  display: grid;
  place-items: center;
  border: 1px solid var(--border);
  background: transparent;
  color: var(--text-2);
  border-radius: 9px;
  cursor: pointer;
  transition: color 0.18s ease, border-color 0.18s ease;
}
.du-dash-iconbtn:hover:not(:disabled) {
  color: var(--accent-strong);
  border-color: color-mix(in srgb, var(--accent) 45%, var(--border));
}
.du-dash-iconbtn:disabled {
  cursor: default;
  opacity: 0.6;
}
.du-dash-iconbtn.spin svg {
  animation: du-dash-spin 0.7s linear infinite;
}
@keyframes du-dash-spin {
  to {
    transform: rotate(360deg);
  }
}
.du-dash-open {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  height: 30px;
  padding: 0 10px;
  border-radius: 9px;
  border: 1px solid var(--border);
  background: transparent;
  color: var(--text-2);
  font: inherit;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: background 0.18s ease, color 0.18s ease, border-color 0.18s ease;
}
.du-dash-open:hover {
  color: #fff;
  background: var(--accent);
  border-color: var(--accent);
}

.du-dash-kpis {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}
.du-dash-kpi {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
  padding: 12px 13px 12px 17px;
  border-radius: 14px;
  background: var(--chip);
  border: 1px solid transparent;
}
.du-dash-kpi::before {
  content: '';
  position: absolute;
  left: 6px;
  top: 12px;
  bottom: 12px;
  width: 3px;
  border-radius: 99px;
  background: var(--tone-bar, var(--tone));
}
.du-dash-kpi-head {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}
.du-dash-kpi-icon {
  width: 23px;
  height: 23px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 8px;
  background: var(--tone-soft);
  color: var(--tone-strong, var(--tone));
}
.du-dash-kpi-icon svg {
  display: block;
}
.du-dash-kpi-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.du-dash-kpi-value {
  font-size: 23px;
  font-weight: 700;
  letter-spacing: -0.5px;
  line-height: 1.1;
  color: var(--tone-strong, var(--tone));
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.du-dash-kpi-note {
  font-size: 11px;
  color: var(--text-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.du-dash-kpi-hint {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
  font-size: 10.5px;
  font-weight: 500;
  color: var(--tone);
  opacity: 0.9;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.du-dash-kpi-hint svg {
  flex: none;
}
.du-dash-kpi-hint span {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}
.du-dash-kpi.is-zero::before {
  opacity: 0.35;
}
.du-dash-kpi.is-zero .du-dash-kpi-icon {
  opacity: 0.6;
}
.du-dash-kpi.is-zero .du-dash-kpi-value {
  color: var(--tone);
  opacity: 0.5;
}
.du-dash-kpi.is-alert {
  background: var(--tone-soft);
  border-color: var(--tone-line-strong);
}

.du-dash-activity {
  display: flex;
  flex-direction: column;
  gap: 9px;
  min-width: 0;
}
.du-dash-act-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.du-dash-act-title {
  font-size: 13px;
  font-weight: 650;
  white-space: nowrap;
}
.du-dash-act-sub {
  min-width: 0;
  font-size: 11.5px;
  color: var(--text-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.du-dash-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  color: var(--tone-info);
  background: var(--tone-info-soft);
  white-space: nowrap;
}

.du-dash-upload {
  display: flex;
  flex-direction: column;
  gap: 7px;
  padding: 10px 12px;
  border-radius: 12px;
  background: var(--chip);
}
.du-dash-upload-top {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  min-width: 0;
}
.du-dash-upload-name {
  min-width: 0;
  font-size: 12.5px;
  font-weight: 600;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.du-dash-upload-meta {
  flex: none;
  font-size: 11px;
  color: var(--text-2);
  white-space: nowrap;
}
.du-dash-progress {
  position: relative;
  height: 6px;
  border-radius: 999px;
  background: var(--border);
  overflow: hidden;
}
.du-dash-progress-bar {
  display: block;
  width: 34%;
  height: 100%;
  border-radius: inherit;
  background: linear-gradient(90deg, #33dede, #00c8c8);
  animation: du-dash-indeterminate 1.4s ease-in-out infinite;
}
.du-dash-progress--determinate .du-dash-progress-bar {
  width: auto;
  animation: none;
}
@keyframes du-dash-indeterminate {
  0% {
    transform: translateX(-100%);
  }
  100% {
    transform: translateX(300%);
  }
}
.du-dash-upload-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  min-width: 0;
}
.du-dash-upload-dest {
  min-width: 0;
  font-size: 11px;
  color: var(--text-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.du-dash-upload-size {
  flex: none;
  font-size: 11px;
  color: var(--text-3);
  font-variant-numeric: tabular-nums;
}

.du-dash-recent {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin: 0;
  padding: 0;
  list-style: none;
}
.du-dash-recent-item {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  padding: 7px 10px;
  border-radius: 10px;
  background: var(--chip);
}
.du-dash-recent-dot {
  width: 6px;
  height: 6px;
  flex: none;
  border-radius: 50%;
  background: var(--tone-neutral);
}
.du-dash-recent-name {
  min-width: 0;
  flex: 1;
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.du-dash-recent-label {
  flex: none;
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 600;
  color: var(--tone-neutral);
  background: var(--tone-neutral-soft);
  white-space: nowrap;
}
.du-dash-recent-meta {
  flex: none;
  font-size: 11px;
  color: var(--text-3);
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.tone-success {
  --tone: var(--tone-success);
  --tone-strong: var(--tone-success-strong);
  --tone-soft: var(--tone-success-soft);
  --tone-line-strong: var(--tone-success-line-strong);
  --tone-bar: var(--tone-success-bar);
}
.tone-info {
  --tone: var(--tone-info);
  --tone-strong: var(--tone-info-strong);
  --tone-soft: var(--tone-info-soft);
  --tone-line-strong: var(--tone-info-line-strong);
  --tone-bar: var(--tone-info-bar);
}
.tone-warning {
  --tone: var(--tone-warning);
  --tone-strong: var(--tone-warning-strong);
  --tone-soft: var(--tone-warning-soft);
  --tone-line-strong: var(--tone-warning-line-strong);
  --tone-bar: var(--tone-warning-bar);
}
.tone-error {
  --tone: var(--tone-error);
  --tone-strong: var(--tone-error-strong);
  --tone-soft: var(--tone-error-soft);
  --tone-line-strong: var(--tone-error-line-strong);
  --tone-bar: var(--tone-error-bar);
}
.tone-rapid {
  --tone: var(--tone-rapid);
  --tone-soft: var(--tone-rapid-soft);
}
.tone-neutral {
  --tone: var(--tone-neutral);
  --tone-soft: var(--tone-neutral-soft);
}

.du-dash-status[class*='tone-'] {
  color: var(--tone);
  background: var(--tone-soft);
}
.du-dash-chip[class*='tone-'] {
  color: var(--tone);
  background: var(--tone-soft);
}
.du-dash-recent-dot[class*='tone-'] {
  background: var(--tone);
}
.du-dash-recent-label[class*='tone-'] {
  color: var(--tone);
  background: var(--tone-soft);
}

.du-dash-empty {
  padding: 16px 12px;
  border-radius: 12px;
  background: var(--chip);
  color: var(--text-3);
  font-size: 12.5px;
  text-align: center;
}

.du-dash-notice {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 8px;
  padding: 12px 14px;
  border-radius: 12px;
  border: 1px solid var(--border);
  background: var(--chip);
  color: var(--text-2);
  font-size: 12.5px;
}
.du-dash-notice b {
  color: var(--text);
  font-weight: 650;
}
.du-dash-notice--warn {
  border-color: rgba(255, 176, 32, 0.45);
  background: color-mix(in srgb, #ffb020 10%, transparent);
}
.du-dash-notice--err {
  border-color: rgba(255, 107, 107, 0.45);
  background: color-mix(in srgb, #ff6b6b 10%, transparent);
}
.du-dash-link {
  border: 0;
  padding: 0;
  background: transparent;
  color: var(--accent-strong);
  font: inherit;
  font-weight: 600;
  cursor: pointer;
}

.du-dash-skeleton {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.du-dash-skel-row {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
}
.du-dash-skel {
  position: relative;
  display: block;
  border-radius: 12px;
  overflow: hidden;
  background: var(--chip);
}
.du-dash-skel--kpi {
  height: 104px;
}
.du-dash-skel--list {
  height: 76px;
}
.du-dash-skel::after {
  content: '';
  position: absolute;
  inset: 0;
  background: linear-gradient(90deg, transparent, rgba(255, 255, 255, 0.28), transparent);
  transform: translateX(-100%);
  animation: du-dash-shimmer 1.3s ease infinite;
}
@keyframes du-dash-shimmer {
  to {
    transform: translateX(100%);
  }
}

@container (max-width: 420px) {
  .du-dash-body {
    padding: 14px 14px 16px;
  }
  .du-dash-kpis {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .du-dash-skel-row {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .du-dash-recent-meta {
    display: none;
  }
}

@media (prefers-reduced-motion: reduce) {
  .du-dash-iconbtn.spin svg,
  .du-dash-progress-bar,
  .du-dash-skel::after {
    animation: none;
  }
}
</style>
