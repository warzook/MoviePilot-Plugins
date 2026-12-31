<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { usePluginHost } from './utils/host'
import * as fmt from './utils/format'

const props = defineProps({
  config: { type: Object, default: null },
  allowRefresh: { type: Boolean, default: true },
  api: { type: Object, default: null },
  hostSdk: { type: Object, default: null },
  nativeHost: { type: Object, default: null },
  pluginId: { type: String, default: '' },
  sourcePluginId: { type: String, default: '' },
})

const host = usePluginHost(props)

const PERIODS = [
  { title: '日', value: 'day' },
  { title: '周', value: 'week' },
  { title: '月', value: 'month' },
  { title: '年', value: 'year' },
]
const REFRESH_MS = 300000
const STALE_MS = 60000

const meta = ref(null)
const overview = ref(null)
const topItem = ref(null)
const period = ref('')
const loading = ref(true)
const errorText = ref('')

let loadToken = 0
let timer = null
let lastLoadedAt = 0

const ready = computed(() => meta.value?.enabled === true && meta.value?.data_source?.ok === true)
const rangeLabel = computed(() => overview.value?.range?.label || '')
const subtitle = computed(() => {
  const name = meta.value?.username || 'Trakt'
  return rangeLabel.value ? `${name} · ${rangeLabel.value}` : `${name} · 本期观影速览`
})

const kpis = computed(() => {
  const k = overview.value?.kpis
  if (!k) return []
  const duration = fmt.splitDuration(k.duration?.value)
  return [
    {
      key: 'duration',
      label: '估算时长',
      value: duration.value,
      unit: duration.unit,
      delta: fmt.deltaOf(k.duration?.value, k.duration?.prev),
    },
    {
      key: 'plays',
      label: '观看次数',
      value: fmt.formatCount(k.plays?.value),
      unit: '次',
      delta: fmt.deltaOf(k.plays?.value, k.plays?.prev),
    },
    {
      key: 'items',
      label: '观看内容',
      value: fmt.formatCount(k.items?.value),
      unit: '部 / 集',
      delta: fmt.deltaOf(k.items?.value, k.items?.prev),
    },
  ]
})

const donutModel = computed(() => {
  const types = overview.value?.types || []
  const values = types.map(item => Number(item.plays) || 0)
  const total = values.reduce((sum, value) => sum + value, 0)
  if (!types.length || total <= 0) return null
  const percents = fmt.percentages(values)
  const R = 44
  const C = 2 * Math.PI * R
  let offset = 0
  const segments = types.map((item, index) => {
    const length = C * (values[index] / total)
    const visible = Math.max(1, length - 3)
    const segment = {
      key: item.key || item.name,
      name: item.name,
      plays: values[index],
      percent: percents[index],
      color: fmt.SERIES_COLORS[index % fmt.SERIES_COLORS.length],
      dasharray: `${visible} ${C - visible}`,
      dashoffset: -offset,
    }
    offset += length
    return segment
  })
  return {
    R,
    segments,
    center: { value: fmt.formatCount(total), sub: '次观看' },
  }
})

const updatedText = computed(() => {
  const generated = overview.value?.generated_at
  if (!generated) return ''
  const text = fmt.relativeDateTime(generated, meta.value?.today || fmt.formatDate(new Date()))
  return text ? `${text} 更新` : ''
})

function pickTop(ranking) {
  const list = [...(ranking?.movies || []), ...(ranking?.tvs || [])]
  if (!list.length) return null
  return list.sort(
    (a, b) => (Number(b.plays) || 0) - (Number(a.plays) || 0) || (Number(b.duration) || 0) - (Number(a.duration) || 0),
  )[0]
}

async function load(options = {}) {
  const { silent = false, refreshMeta = false } = options
  const token = ++loadToken
  if (!silent) loading.value = true
  errorText.value = ''
  try {
    let currentMeta = meta.value
    if (!currentMeta || refreshMeta) {
      currentMeta = host.unwrap(await host.apiGet('meta'))
      if (token !== loadToken) return
      meta.value = currentMeta
      if (!period.value) period.value = currentMeta.default_period || 'month'
    }
    if (!(currentMeta?.enabled && currentMeta?.data_source?.ok)) {
      overview.value = null
      topItem.value = null
      lastLoadedAt = Date.now()
      return
    }
    const params = { period: period.value, date: currentMeta.today || '' }
    const [ov, ranking] = await Promise.all([
      host.apiGet('overview', { params }).then(host.unwrap),
      host.apiGet('ranking', { params: { ...params, limit: 1 } })
        .then(host.unwrap)
        .catch(() => null),
    ])
    if (token !== loadToken) return
    if (ov?.ok) {
      overview.value = ov
      topItem.value = pickTop(ranking)
      lastLoadedAt = Date.now()
    } else {
      errorText.value = ov?.error || '加载观影数据失败'
    }
  } catch (error) {
    if (token !== loadToken) return
    errorText.value = error?.message || '加载观影数据失败'
  } finally {
    if (token === loadToken) loading.value = false
  }
}

function reload() {
  if (loading.value) return
  void load({ refreshMeta: true })
}

function setPeriod(value) {
  if (period.value === value) return
  period.value = value
  void load()
}

function startTimer() {
  stopTimer()
  if (!props.allowRefresh || timer) return
  timer = setInterval(() => {
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
    void load({ silent: true, refreshMeta: true })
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
  void load({ silent: true, refreshMeta: true })
}

function openSettings() {
  host.openSettings()
}

watch(
  () => props.allowRefresh,
  active => {
    if (active) {
      if (lastLoadedAt && Date.now() - lastLoadedAt >= STALE_MS) {
        void load({ silent: true, refreshMeta: true })
      }
      startTimer()
    } else {
      stopTimer()
    }
  },
)

onMounted(() => {
  void load()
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
  <section class="wr-dash" :class="{ 'wr-dark': host.isDark.value }" aria-label="Trakt 观影报告">
    <header class="wr-dash-head">
      <div class="wr-dash-title">
        <span class="wr-dash-badge" aria-hidden="true">
          <svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor">
            <path d="M7 4.5v15a1 1 0 0 0 1.53.85l11.2-7.5a1 1 0 0 0 0-1.7L8.53 3.65A1 1 0 0 0 7 4.5z" />
          </svg>
        </span>
        <div class="wr-dash-heading">
          <h3>Trakt 观影报告</h3>
          <p>{{ subtitle }}</p>
        </div>
      </div>
      <div class="wr-dash-tools">
        <div v-if="ready && overview" class="wr-dash-seg" role="tablist" aria-label="统计周期">
          <button
            v-for="item in PERIODS"
            :key="item.value"
            type="button"
            role="tab"
            :aria-selected="period === item.value"
            :class="{ active: period === item.value }"
            @click="setPeriod(item.value)"
          >
            {{ item.title }}
          </button>
        </div>
        <button
          type="button"
          class="wr-dash-refresh"
          :class="{ spin: loading }"
          aria-label="刷新观影数据"
          title="刷新"
          :disabled="loading"
          @click="reload"
        >
          <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M20 11a8 8 0 1 0-2.34 5.66" />
            <path d="M20 4v7h-7" />
          </svg>
        </button>
      </div>
    </header>

    <div v-if="loading && !overview && !errorText && !meta" class="wr-dash-skeleton" aria-hidden="true">
      <div class="wr-dash-sk wr-dash-sk--ring"></div>
      <div class="wr-dash-sk-list">
        <span v-for="n in 3" :key="n" class="wr-dash-sk wr-dash-sk--line"></span>
        <div class="wr-dash-sk-kpis">
          <span v-for="n in 3" :key="n" class="wr-dash-sk wr-dash-sk--tile"></span>
        </div>
      </div>
    </div>

    <div v-else-if="meta && !ready" class="wr-dash-empty">
      <span class="wr-dash-empty-icon" aria-hidden="true">
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <path d="M12 9v4" />
          <path d="M12 17h.01" />
          <path d="M10.3 3.8 2.4 17.5A2 2 0 0 0 4.1 20.5h15.8a2 2 0 0 0 1.7-3L13.7 3.8a2 2 0 0 0-3.4 0z" />
        </svg>
      </span>
      <div class="wr-dash-empty-text">
        <strong>观影数据尚未就绪</strong>
        <span>{{ meta?.data_source?.error || '请先在插件设置中填写 Trakt 用户名与 Client ID 并启用插件' }}</span>
      </div>
      <button type="button" class="wr-dash-link" @click="openSettings">打开设置</button>
    </div>

    <div v-else-if="errorText && !overview" class="wr-dash-empty wr-dash-empty--err">
      <span class="wr-dash-empty-icon" aria-hidden="true">
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <circle cx="12" cy="12" r="9" />
          <path d="M12 8v4" />
          <path d="M12 16h.01" />
        </svg>
      </span>
      <div class="wr-dash-empty-text">
        <strong>加载观影数据失败</strong>
        <span>{{ errorText }}</span>
      </div>
      <button type="button" class="wr-dash-link" @click="reload">重试</button>
    </div>

    <template v-else>
      <div class="wr-dash-body">
        <div class="wr-dash-dist">
          <template v-if="donutModel">
            <svg class="wr-dash-donut" viewBox="0 0 120 120" role="img" aria-label="内容类型分布">
              <circle cx="60" cy="60" :r="donutModel.R" fill="none" stroke="currentColor" stroke-opacity="0.08" stroke-width="13" />
              <circle
                v-for="segment in donutModel.segments"
                :key="segment.key"
                cx="60"
                cy="60"
                :r="donutModel.R"
                fill="none"
                :stroke="segment.color"
                stroke-width="13"
                :stroke-dasharray="segment.dasharray"
                :stroke-dashoffset="segment.dashoffset"
                transform="rotate(-90 60 60)"
                stroke-linecap="round"
              />
              <text x="60" y="58" text-anchor="middle" font-size="21" font-weight="700" fill="currentColor">
                {{ donutModel.center.value }}
              </text>
              <text x="60" y="73" text-anchor="middle" font-size="9.5" fill="currentColor" fill-opacity="0.6">
                {{ donutModel.center.sub }}
              </text>
            </svg>
            <ul class="wr-dash-legend">
              <li v-for="segment in donutModel.segments" :key="segment.key">
                <span class="wr-dash-legend-name">
                  <i :style="{ background: segment.color }"></i>{{ segment.name }}
                </span>
                <span class="wr-dash-legend-val">
                  {{ fmt.formatCount(segment.plays) }} 次
                  <em>{{ segment.percent }}%</em>
                </span>
              </li>
            </ul>
          </template>
          <template v-else>
            <svg class="wr-dash-donut" viewBox="0 0 120 120" role="img" aria-label="本期暂无观看记录">
              <circle cx="60" cy="60" :r="44" fill="none" stroke="currentColor" stroke-opacity="0.08" stroke-width="13" />
              <text x="60" y="58" text-anchor="middle" font-size="21" font-weight="700" fill="currentColor">0</text>
              <text x="60" y="73" text-anchor="middle" font-size="9.5" fill="currentColor" fill-opacity="0.6">次观看</text>
            </svg>
            <p class="wr-dash-nodata">{{ loading ? '正在载入观影数据…' : '本期暂无观看记录' }}</p>
          </template>
        </div>

        <div class="wr-dash-kpis">
          <div v-for="item in kpis" :key="item.key" class="wr-dash-kpi">
            <div class="wr-dash-kpi-label">{{ item.label }}</div>
            <div class="wr-dash-kpi-value">
              <strong>{{ item.value }}</strong><em>{{ item.unit }}</em>
            </div>
            <span v-if="item.delta.text" class="wr-dash-delta" :class="{ up: item.delta.tone === 'up' }">
              {{ item.delta.text }}
            </span>
          </div>
          <template v-if="!kpis.length">
            <div v-for="n in 3" :key="n" class="wr-dash-kpi wr-dash-kpi--placeholder" aria-hidden="true"></div>
          </template>
        </div>
      </div>

      <footer class="wr-dash-foot">
        <span v-if="topItem" class="wr-dash-top">
          看得最多 <b>《{{ topItem.title }}》</b>
          <i>· {{ fmt.formatCount(topItem.plays) }} 次</i>
        </span>
        <span v-else-if="ready" class="wr-dash-top wr-dash-top--muted">暂无观影记录</span>
        <span class="wr-dash-updated">
          <template v-if="errorText">更新失败</template>
          <template v-else>{{ updatedText }}</template>
        </span>
      </footer>
    </template>
  </section>
</template>

<style scoped>
.wr-dash {
  --accent: #ed1c24;
  --accent-fill: #c9141b;
  --accent-strong: #c9141b;
  --accent-soft: rgba(237, 28, 36, 0.09);
  --accent-glow: rgba(237, 28, 36, 0.28);
  --bg: #f4f6f8;
  --card: #ffffff;
  --surface-2: #f2f5f8;
  --text: #10212b;
  --text-2: #4c5c69;
  --text-3: #5e6c79;
  --border: #e3e9ee;
  --avg: #c77800;
  --series-3: #6c5ce7;
  --shadow: 0 1px 2px rgba(16, 33, 43, 0.04), 0 12px 30px -20px rgba(16, 33, 43, 0.28);
  container-type: inline-size;
  display: flex;
  flex-direction: column;
  box-sizing: border-box;
  width: 100%;
  height: 100%;
  min-width: 0;
  padding: 16px 18px 12px;
  border: 1px solid var(--border);
  border-radius: 16px;
  background: var(--card);
  box-shadow: var(--shadow);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, 'PingFang SC', 'HarmonyOS Sans SC',
    'Microsoft YaHei', 'Segoe UI', Roboto, sans-serif;
  font-size: 13px;
  line-height: 1.45;
  -webkit-font-smoothing: antialiased;
}
.wr-dash.wr-dark {
  --card: rgba(255, 255, 255, 0.055);
  --surface-2: rgba(255, 255, 255, 0.085);
  --text: #eef5f4;
  --text-2: rgba(238, 245, 244, 0.78);
  --text-3: rgba(238, 245, 244, 0.62);
  --border: rgba(255, 255, 255, 0.1);
  --accent: #ff5a60;
  --accent-fill: #ff5a60;
  --accent-strong: #ff5a60;
  --accent-soft: rgba(237, 28, 36, 0.2);
  --accent-glow: rgba(255, 90, 96, 0.3);
  --avg: #ffb84d;
  --series-3: #a79bff;
  --shadow: none;
  /* 宿主玻璃主题：直接沿用宿主的卡片材质（渐变底色、描边、内棱、圆角），
     与仪表盘其他卡片保持同一块玻璃；非玻璃主题下这些变量未定义，回退到低透明度白色叠层 */
  background: var(--glass-v3-card-background, var(--card));
  border-color: var(--glass-border, var(--border));
  border-radius: var(--app-theme-surface-radius, 16px);
  /* 复用宿主的卡片内棱阴影；非玻璃主题下 --glass-v3-rim 未定义则退化为 0（无阴影） */
  box-shadow:
    inset 1px 1px 3px rgba(255, 255, 255, calc(var(--glass-v3-rim, 0) * 0.3)),
    inset -1px -1px 3px rgba(255, 255, 255, calc(var(--glass-v3-rim, 0) * 0.22)),
    inset 0 0 5px rgba(255, 255, 255, calc(var(--glass-v3-rim, 0) * 0.1)),
    var(--glass-v3-shadow, var(--shadow));
  -webkit-backdrop-filter: var(--glass-dashboard-backdrop-filter, blur(14px));
  backdrop-filter: var(--glass-dashboard-backdrop-filter, blur(14px));
}
.wr-dash *,
.wr-dash *::before,
.wr-dash *::after {
  box-sizing: border-box;
}
.wr-dash :focus-visible {
  outline: 2px solid var(--accent-strong);
  outline-offset: 2px;
}

.wr-dash-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
.wr-dash-title {
  display: flex;
  align-items: center;
  gap: 9px;
  min-width: 0;
}
.wr-dash-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  flex: none;
  border-radius: 8px;
  background: var(--accent-soft);
  color: var(--accent-strong);
}
.wr-dash-heading {
  min-width: 0;
}
.wr-dash-heading h3 {
  margin: 0;
  font-size: 14.5px;
  font-weight: 700;
  letter-spacing: 0.005em;
  line-height: 1.25;
  white-space: nowrap;
}
.wr-dash-heading p {
  margin: 2px 0 0;
  color: var(--text-3);
  font-size: 11.5px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 30ch;
}
.wr-dash-tools {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: none;
}
.wr-dash-seg {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 2px;
  border-radius: 9px;
  background: var(--surface-2);
  border: 1px solid var(--border);
}
.wr-dash-seg button {
  border: 0;
  background: transparent;
  color: var(--text-2);
  font: inherit;
  font-size: 11.5px;
  font-weight: 600;
  line-height: 1;
  padding: 5px 8px;
  border-radius: 7px;
  cursor: pointer;
  transition: background-color 0.16s ease, color 0.16s ease;
}
.wr-dash-seg button:hover {
  color: var(--text);
  background: var(--surface-2);
}
.wr-dash-seg button.active {
  background: var(--accent-fill);
  color: #ffffff;
  box-shadow: 0 2px 8px var(--accent-glow);
}
.wr-dash-refresh {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 27px;
  height: 27px;
  flex: none;
  padding: 0;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--surface-2);
  color: var(--text-2);
  cursor: pointer;
  transition: color 0.16s ease, background-color 0.16s ease;
}
.wr-dash-refresh:hover:not(:disabled) {
  color: var(--accent-strong);
  background: var(--accent-soft);
}
.wr-dash-refresh:disabled {
  cursor: default;
  opacity: 0.7;
}
.wr-dash-refresh.spin svg {
  animation: wr-dash-spin 0.9s linear infinite;
}
@keyframes wr-dash-spin {
  to {
    transform: rotate(360deg);
  }
}

.wr-dash-body {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
}
.wr-dash-dist {
  display: flex;
  align-items: center;
  gap: 14px;
  min-width: 0;
}
.wr-dash-donut {
  width: 116px;
  height: 116px;
  flex: none;
}
.wr-dash-legend {
  display: flex;
  flex-direction: column;
  gap: 8px;
  flex: 1;
  min-width: 0;
  margin: 0;
  padding: 0;
  list-style: none;
}
.wr-dash-legend li {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  font-size: 12px;
  min-width: 0;
}
.wr-dash-legend-name {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  color: var(--text-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.wr-dash-legend-name i {
  width: 9px;
  height: 9px;
  flex: none;
  border-radius: 3px;
}
.wr-dash-legend-val {
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  flex: none;
  font-weight: 650;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.wr-dash-legend-val em {
  font-style: normal;
  font-weight: 500;
  color: var(--text-3);
  font-size: 11px;
}
.wr-dash-nodata {
  margin: 0;
  color: var(--text-3);
  font-size: 12px;
}

.wr-dash-kpis {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 9px;
}
.wr-dash-kpi {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  padding: 9px 11px 8px;
  border-radius: 11px;
  background: var(--surface-2);
  border: 1px solid transparent;
}
.wr-dash-kpi-label {
  color: var(--text-3);
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.01em;
  white-space: nowrap;
}
.wr-dash-kpi-value {
  display: flex;
  align-items: baseline;
  gap: 4px;
  min-width: 0;
  white-space: nowrap;
}
.wr-dash-kpi-value strong {
  font-size: 20px;
  font-weight: 700;
  letter-spacing: -0.02em;
  line-height: 1.2;
  font-variant-numeric: tabular-nums;
}
.wr-dash-kpi-value em {
  font-style: normal;
  color: var(--text-2);
  font-size: 11px;
  font-weight: 500;
}
.wr-dash-delta {
  align-self: flex-start;
  margin-top: 2px;
  padding: 1px 6px;
  border-radius: 6px;
  background: var(--surface-2);
  color: var(--text-3);
  font-size: 10.5px;
  font-weight: 650;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.wr-dash-kpi .wr-dash-delta {
  background: var(--card);
}
.wr-dash-delta.up {
  background: var(--accent-soft);
  color: var(--accent-strong);
}
.wr-dash-kpi .wr-dash-delta.up {
  background: var(--accent-soft);
}
.wr-dash-kpi--placeholder {
  height: 68px;
}

.wr-dash-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 11px;
  padding-top: 10px;
  border-top: 1px solid var(--border);
  color: var(--text-3);
  font-size: 11.5px;
  min-height: 24px;
}
.wr-dash-top {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-2);
}
.wr-dash-top b {
  color: var(--text);
  font-weight: 650;
}
.wr-dash-top i {
  font-style: normal;
  color: var(--text-3);
}
.wr-dash-top--muted {
  color: var(--text-3);
}
.wr-dash-updated {
  flex: none;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.wr-dash-empty {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  min-height: 150px;
  padding: 14px;
  border-radius: 12px;
  background: var(--surface-2);
  color: var(--text-2);
}
.wr-dash-empty--err .wr-dash-empty-icon {
  color: var(--accent-strong);
  background: var(--accent-soft);
}
.wr-dash-empty-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  flex: none;
  border-radius: 10px;
  background: var(--card);
  color: var(--text-2);
}
.wr-dash-empty-text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  flex: 1;
  min-width: 0;
  font-size: 12px;
}
.wr-dash-empty-text strong {
  color: var(--text);
  font-size: 13px;
  font-weight: 650;
}
.wr-dash-empty-text span {
  color: var(--text-3);
  overflow-wrap: anywhere;
}
.wr-dash-link {
  border: 1px solid var(--border);
  background: var(--card);
  color: var(--accent-strong);
  font: inherit;
  font-size: 12px;
  font-weight: 650;
  line-height: 1;
  padding: 7px 11px;
  border-radius: 8px;
  cursor: pointer;
}
.wr-dash-link:hover {
  background: var(--accent-soft);
}

.wr-dash-skeleton {
  display: flex;
  align-items: center;
  gap: 14px;
  min-height: 178px;
}
.wr-dash-sk {
  display: block;
  border-radius: 10px;
  background: var(--surface-2);
  animation: wr-dash-pulse 1.4s ease-in-out infinite;
}
.wr-dash-sk--ring {
  width: 116px;
  height: 116px;
  flex: none;
  border-radius: 50%;
}
.wr-dash-sk-list {
  display: flex;
  flex-direction: column;
  gap: 9px;
  flex: 1;
  min-width: 0;
}
.wr-dash-sk--line {
  height: 12px;
  width: 100%;
}
.wr-dash-sk--line:nth-child(2) {
  width: 72%;
}
.wr-dash-sk-kpis {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
  margin-top: 6px;
}
.wr-dash-sk--tile {
  height: 56px;
}
@keyframes wr-dash-pulse {
  0%,
  100% {
    opacity: 0.55;
  }
  50% {
    opacity: 1;
  }
}

@container (max-width: 400px) {
  .wr-dash {
    padding: 14px 14px 10px;
  }
  .wr-dash-donut {
    width: 100px;
    height: 100px;
  }
  .wr-dash-kpi {
    padding: 8px 9px 7px;
  }
  .wr-dash-kpi-value strong {
    font-size: 18px;
  }
  .wr-dash-heading p {
    max-width: 22ch;
  }
}

@media (prefers-reduced-motion: reduce) {
  .wr-dash-refresh.spin svg,
  .wr-dash-sk {
    animation: none;
  }
}
</style>
