<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { usePluginHost } from '../utils/host'
import * as fmt from '../utils/format'

// 首页仪表板小组件：展示默认周期（日/周/月/年）的观影概览与 Top 3 海报，
// 点击海报或「完整报告」跳转到观影报告全页。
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

const PERIOD_OPTIONS = [
  { title: '日', value: 'day' },
  { title: '周', value: 'week' },
  { title: '月', value: 'month' },
  { title: '年', value: 'year' },
]
const PERIOD_NAMES = { day: '日', week: '周', month: '月', year: '年' }
const REFRESH_MS = 300000
const STALE_MS = 60000
const POSTER_GRADIENTS = [
  'linear-gradient(160deg,#3E4C59,#141A20)',
  'linear-gradient(160deg,#4E7A6A,#16241F)',
  'linear-gradient(160deg,#7B3A3A,#241414)',
  'linear-gradient(160deg,#5B6F8E,#17202E)',
  'linear-gradient(160deg,#6C5B8E,#1E1830)',
]

const meta = ref(null)
const overview = ref(null)
const ranking = ref(null)
const period = ref('')
const loading = ref(false)
const refreshing = ref(false)
const errorText = ref('')
const posters = reactive({})

let posterUrls = []
let loadToken = 0
let timer = null
let lastLoadedAt = 0
let mounted = false

const hasData = computed(() => overview.value?.ok === true)

const periodName = computed(() => {
  const value = overview.value?.period || period.value || meta.value?.default_period || 'month'
  return PERIOD_NAMES[value] || '月'
})

const subtitle = computed(() => {
  const parts = []
  const label = overview.value?.range?.label
  if (label) parts.push(label)
  const viewer = overview.value?.viewer || {}
  if (viewer.all_users) parts.push('全部用户')
  else if (viewer.name) parts.push(viewer.name)
  return parts.join(' · ') || 'Emby / Jellyfin 观影统计'
})

const kpis = computed(() => {
  const k = overview.value?.kpis
  if (!k) return []
  const duration = fmt.splitDuration(k.duration?.value)
  return [
    {
      key: 'duration',
      label: '观影时长',
      value: duration.value,
      unit: duration.unit,
      delta: fmt.deltaOf(k.duration?.value, k.duration?.prev),
      hint: '较上周期',
    },
    {
      key: 'plays',
      label: '播放次数',
      value: fmt.formatCount(k.plays?.value),
      unit: '次',
      delta: fmt.deltaOf(k.plays?.value, k.plays?.prev),
      hint: '较上周期',
    },
    {
      key: 'items',
      label: '观看内容',
      value: fmt.formatCount(k.items?.value),
      unit: '部 / 集',
      delta: fmt.deltaOf(k.items?.value, k.items?.prev),
      hint: '去重条目',
    },
    {
      key: 'active',
      label: '活跃天数',
      value: fmt.formatCount(k.active_days?.value),
      unit: '天',
      delta: null,
      hint: `共 ${k.active_days?.total_days ?? 0} 天`,
    },
  ]
})

const topItems = computed(() => {
  const movies = (ranking.value?.movies || []).map(item => ({ ...item, typeLabel: '电影' }))
  const tvs = (ranking.value?.tvs || []).map(item => ({ ...item, typeLabel: '剧集' }))
  return [...movies, ...tvs]
    .sort((a, b) => (b.duration || 0) - (a.duration || 0) || (b.plays || 0) - (a.plays || 0))
    .slice(0, 3)
    .map((item, index) => {
      const posterId = item.poster_item_id || item.item_id
      return {
        key: `${item.typeLabel}-${item.item_id || item.title}-${index}`,
        title: item.title,
        initial: (item.title || '?').slice(0, 1),
        rank: index + 1,
        typeLabel: item.typeLabel,
        posterId,
        poster: posters[posterId] || '',
        meta: `${fmt.formatCount(item.plays)} 次 · ${fmt.formatDuration(item.duration)}`,
        style: POSTER_GRADIENTS[index % POSTER_GRADIENTS.length],
      }
    })
})

const notice = computed(() => {
  if (errorText.value) {
    return { tone: 'err', title: '加载失败', text: errorText.value, retry: true }
  }
  if (meta.value && !meta.value.enabled) {
    return { tone: 'warn', title: '插件未启用', text: '请在插件设置中启用「观影报告」' }
  }
  if (meta.value && !meta.value.data_source?.ok) {
    return {
      tone: 'warn',
      title: '未检测到 Playback Report',
      text: meta.value.data_source?.error || '请先在 Emby / Jellyfin 安装 Playback Report 插件',
    }
  }
  if (overview.value && overview.value.ok === false && overview.value.linked === false) {
    return {
      tone: 'warn',
      title: '未绑定媒体服务器账号',
      text: overview.value.error || '请联系管理员配置用户映射',
    }
  }
  if (overview.value && overview.value.ok === false) {
    return { tone: 'err', title: '加载失败', text: overview.value.error || '加载观影数据失败', retry: true }
  }
  return null
})

function posterStyle(item) {
  if (item.poster) return { background: 'transparent' }
  return { background: item.style }
}

function onPosterError(item) {
  if (item.posterId) posters[item.posterId] = ''
}

function clearPosters() {
  posterUrls.forEach(url => {
    try {
      URL.revokeObjectURL(url)
    } catch {
      // ignore
    }
  })
  posterUrls = []
  Object.keys(posters).forEach(key => delete posters[key])
}

async function loadPosters(items) {
  const ids = [...new Set((items || []).map(item => item.poster_item_id || item.item_id).filter(Boolean))]
  for (const id of ids) {
    if (posters[id] !== undefined) continue
    try {
      const blob = await host.apiGet('poster', {
        params: { item_id: id },
        responseType: 'blob',
        timeout: 20000,
      })
      if (blob instanceof Blob) {
        const url = URL.createObjectURL(blob)
        posterUrls.push(url)
        posters[id] = url
      } else {
        posters[id] = ''
      }
    } catch {
      posters[id] = ''
    }
  }
}

// 数据高度变化后通知首页网格重新测高，避免卡片停留在骨架高度。
function nudgeGridResize() {
  if (typeof window === 'undefined') return
  nextTick(() => {
    if (typeof requestAnimationFrame === 'function') {
      requestAnimationFrame(() => window.dispatchEvent(new Event('resize')))
    } else {
      window.dispatchEvent(new Event('resize'))
    }
  })
}

async function fetchReport(options = {}) {
  const { silent = false } = options
  const token = ++loadToken
  if (!silent) loading.value = true
  errorText.value = ''
  try {
    const metaData = host.unwrap(await host.apiGet('meta'))
    if (token !== loadToken) return
    meta.value = metaData
    if (!period.value) period.value = metaData?.default_period || 'month'
    if (!metaData?.enabled || !metaData?.data_source?.ok) {
      overview.value = null
      ranking.value = null
      lastLoadedAt = Date.now()
      return
    }
    const params = {
      period: period.value,
      date: metaData.today || fmt.formatDate(new Date()),
    }
    const [overviewData, rankingData] = await Promise.all([
      host.apiGet('overview', { params }).then(host.unwrap),
      host.apiGet('ranking', { params: { ...params, limit: 3 } }).then(host.unwrap),
    ])
    if (token !== loadToken) return
    overview.value = overviewData
    ranking.value = rankingData
    lastLoadedAt = Date.now()
    if (overviewData?.ok && rankingData?.ok) {
      loadPosters([...(rankingData.movies || []), ...(rankingData.tvs || [])])
    }
  } catch (error) {
    if (token !== loadToken) return
    errorText.value = error?.message || '加载观影数据失败'
  } finally {
    if (token === loadToken) loading.value = false
    nudgeGridResize()
  }
}

function setPeriod(value) {
  if (period.value === value) return
  period.value = value
  clearPosters()
  void fetchReport()
}

async function reload(force = false) {
  if (force) {
    if (refreshing.value) return
    refreshing.value = true
    try {
      await host.apiPost('refresh')
      clearPosters()
    } catch {
      // 刷新接口失败时仍继续读取当前缓存
    } finally {
      refreshing.value = false
    }
  }
  await fetchReport({ silent: hasData.value })
}

function startTimer() {
  stopTimer()
  if (!props.allowRefresh || timer) return
  timer = setInterval(() => {
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
    void fetchReport({ silent: hasData.value })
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
  void fetchReport({ silent: hasData.value })
}

function openReport() {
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

watch(
  () => props.allowRefresh,
  enabled => {
    if (enabled) {
      if (mounted && Date.now() - lastLoadedAt >= STALE_MS) {
        fetchReport({ silent: hasData.value })
      }
      startTimer()
    } else {
      stopTimer()
    }
  },
)

// 首页会按 attrs.refresh 定时重新拉取插件仪表板配置，config 变化时刷新数据。
watch(
  () => props.config,
  () => {
    if (mounted && props.allowRefresh) fetchReport({ silent: hasData.value })
  },
  { deep: true },
)

onMounted(async () => {
  await fetchReport()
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
  clearPosters()
})
</script>

<template>
  <VCard class="wr-dash" :class="{ 'wr-dark': host.isDark.value }">
    <div class="wr-dash-body">
      <div class="wr-dash-head">
        <div class="wr-dash-brand">
          <span class="wr-dash-icon" aria-hidden="true">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <path d="M4 20V10" />
              <path d="M10 20V4" />
              <path d="M16 20v-7" />
              <path d="M22 20H2" />
            </svg>
          </span>
          <div class="wr-dash-heading">
            <div class="wr-dash-title">观影报告</div>
            <div class="wr-dash-sub">{{ subtitle }}</div>
          </div>
        </div>
        <div class="wr-dash-actions">
          <div v-if="hasData" class="wr-dash-seg" role="tablist" aria-label="统计周期">
            <button
              v-for="item in PERIOD_OPTIONS"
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
            class="wr-dash-iconbtn"
            :class="{ spin: refreshing || (loading && hasData) }"
            title="刷新数据"
            aria-label="刷新数据"
            :disabled="refreshing"
            @click="reload(true)"
          >
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <path d="M21 12a9 9 0 1 1-2.6-6.4" />
              <path d="M21 3v6h-6" />
            </svg>
          </button>
          <button type="button" class="wr-dash-open" @click="openReport">
            <span>完整报告</span>
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M9 6l6 6-6 6" />
            </svg>
          </button>
        </div>
      </div>

      <div v-if="loading && !hasData" class="wr-dash-skeleton" aria-hidden="true">
        <div class="wr-dash-skel-row">
          <span v-for="n in 4" :key="`k${n}`" class="wr-dash-skel wr-dash-skel--kpi"></span>
        </div>
        <div class="wr-dash-skel-row wr-dash-skel-row--posters">
          <span v-for="n in 3" :key="`p${n}`" class="wr-dash-skel wr-dash-skel--poster"></span>
        </div>
      </div>

      <div v-else-if="notice" class="wr-dash-notice" :class="`wr-dash-notice--${notice.tone}`">
        <b>{{ notice.title }}</b>
        <span>{{ notice.text }}</span>
        <button v-if="notice.retry" type="button" class="wr-dash-link" @click="reload()">重试</button>
      </div>

      <template v-else>
        <div class="wr-dash-kpis">
          <div v-for="item in kpis" :key="item.key" class="wr-dash-kpi">
            <span class="wr-dash-kpi-label">{{ item.label }}</span>
            <span class="wr-dash-kpi-value">
              <strong>{{ item.value }}</strong>
              <em v-if="item.unit">{{ item.unit }}</em>
            </span>
            <span class="wr-dash-kpi-foot">
              <i v-if="item.delta && item.delta.text" :class="`tone-${item.delta.tone}`">{{ item.delta.text }}</i>
              <span>{{ item.hint }}</span>
            </span>
          </div>
        </div>

        <div class="wr-dash-top">
          <div class="wr-dash-top-head">
            <span class="wr-dash-top-title">本{{ periodName }} Top 3</span>
            <span class="wr-dash-top-sub">电影 / 剧集合并 · 按观看时长</span>
          </div>
          <div v-if="topItems.length" class="wr-dash-posters">
            <button
              v-for="item in topItems"
              :key="item.key"
              type="button"
              class="wr-dash-poster"
              :title="`${item.title} · ${item.meta}`"
              @click="openReport"
            >
              <span class="wr-dash-poster-frame" :style="posterStyle(item)">
                <img
                  v-if="item.poster"
                  :src="item.poster"
                  :alt="item.title"
                  loading="lazy"
                  @error="onPosterError(item)"
                />
                <span v-else class="wr-dash-poster-fallback">{{ item.initial }}</span>
                <span class="wr-dash-poster-rank" :class="{ 'is-top': item.rank === 1 }">{{ item.rank }}</span>
                <span class="wr-dash-poster-type">{{ item.typeLabel }}</span>
              </span>
              <span class="wr-dash-poster-title">{{ item.title }}</span>
              <span class="wr-dash-poster-meta">{{ item.meta }}</span>
            </button>
          </div>
          <div v-else class="wr-dash-empty">本{{ periodName }}暂无观看记录</div>
        </div>
      </template>
    </div>
  </VCard>
</template>

<style scoped>
.wr-dash {
  --accent: #00c8c8;
  --accent-strong: #00a8a8;
  --accent-soft: rgba(0, 200, 200, 0.12);
  --text: #10212b;
  --text-2: #5b6b78;
  --text-3: #8a99a6;
  --border: #e3e9ee;
  --chip: #f1f5f7;
  position: relative;
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, 'PingFang SC', 'HarmonyOS Sans SC',
    'Microsoft YaHei', 'Segoe UI', Roboto, sans-serif;
  font-size: 13px;
  line-height: 1.45;
  container-type: inline-size;
  -webkit-font-smoothing: antialiased;
}
.wr-dash.wr-dark {
  --accent-strong: #2fe0e0;
  --accent-soft: rgba(0, 200, 200, 0.16);
  --text: #eef7f5;
  --text-2: rgba(238, 247, 245, 0.74);
  --text-3: rgba(238, 247, 245, 0.48);
  --border: rgba(255, 255, 255, 0.1);
  --chip: rgba(255, 255, 255, 0.08);
}
.wr-dash *,
.wr-dash *::before,
.wr-dash *::after {
  box-sizing: border-box;
}

.wr-dash-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 16px 18px 18px;
}

.wr-dash-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.wr-dash-brand {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}
.wr-dash-icon {
  width: 34px;
  height: 34px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 11px;
  background: var(--accent-soft);
  color: var(--accent-strong);
}
.wr-dash-heading {
  min-width: 0;
}
.wr-dash-title {
  font-size: 15px;
  font-weight: 700;
  letter-spacing: -0.2px;
  line-height: 1.2;
}
.wr-dash-sub {
  margin-top: 2px;
  font-size: 12px;
  color: var(--text-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.wr-dash-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-left: auto;
}
.wr-dash-seg {
  display: inline-flex;
  padding: 2px;
  gap: 2px;
  border: 1px solid var(--border);
  border-radius: 9px;
}
.wr-dash-seg button {
  min-width: 26px;
  height: 24px;
  padding: 0 8px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: var(--text-2);
  font: inherit;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: background 0.18s ease, color 0.18s ease;
}
.wr-dash-seg button:hover {
  color: var(--text);
}
.wr-dash-seg button.active {
  background: var(--accent);
  color: #fff;
  box-shadow: 0 2px 8px rgba(0, 200, 200, 0.3);
}
.wr-dash-iconbtn {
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
.wr-dash-iconbtn:hover:not(:disabled) {
  color: var(--accent-strong);
  border-color: color-mix(in srgb, var(--accent) 45%, var(--border));
}
.wr-dash-iconbtn:disabled {
  cursor: default;
  opacity: 0.6;
}
.wr-dash-iconbtn.spin svg {
  animation: wr-dash-spin 0.7s linear infinite;
}
@keyframes wr-dash-spin {
  to {
    transform: rotate(360deg);
  }
}
.wr-dash-open {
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
.wr-dash-open:hover {
  color: #fff;
  background: var(--accent);
  border-color: var(--accent);
}

.wr-dash-kpis {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
}
.wr-dash-kpi {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  padding: 10px 12px;
  border-radius: 12px;
  background: var(--chip);
}
.wr-dash-kpi-label {
  font-size: 11.5px;
  color: var(--text-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.wr-dash-kpi-value {
  display: flex;
  align-items: baseline;
  gap: 4px;
  min-width: 0;
}
.wr-dash-kpi-value strong {
  font-size: 19px;
  font-weight: 700;
  letter-spacing: -0.4px;
  line-height: 1.15;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.wr-dash-kpi-value em {
  flex: none;
  font-style: normal;
  font-size: 11px;
  color: var(--text-3);
}
.wr-dash-kpi-foot {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  font-size: 11px;
  color: var(--text-3);
  white-space: nowrap;
  overflow: hidden;
}
.wr-dash-kpi-foot i {
  font-style: normal;
  font-weight: 600;
  padding: 0 5px;
  border-radius: 5px;
  background: var(--accent-soft);
  color: var(--accent-strong);
}
.wr-dash-kpi-foot i.tone-down {
  background: color-mix(in srgb, #ff6b9a 14%, transparent);
  color: #d94f7d;
}
.wr-dash-kpi-foot i.tone-flat {
  background: transparent;
  color: var(--text-3);
  padding: 0;
}

.wr-dash-top {
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-width: 0;
}
.wr-dash-top-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
}
.wr-dash-top-title {
  font-size: 13px;
  font-weight: 650;
  white-space: nowrap;
}
.wr-dash-top-sub {
  min-width: 0;
  font-size: 11.5px;
  color: var(--text-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.wr-dash-posters {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
}
.wr-dash-poster {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
  padding: 0;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
}
.wr-dash-poster-frame {
  position: relative;
  display: block;
  width: 100%;
  aspect-ratio: 2 / 3;
  border-radius: 12px;
  overflow: hidden;
  background: linear-gradient(160deg, #3e4c59, #141a20);
  box-shadow: 0 6px 16px -8px rgba(16, 33, 43, 0.45);
}
.wr-dash-poster-frame img {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
  transition: transform 0.25s ease;
}
.wr-dash-poster:hover .wr-dash-poster-frame img {
  transform: scale(1.04);
}
.wr-dash-poster-fallback {
  position: absolute;
  inset: 0;
  display: grid;
  place-items: center;
  font-size: 28px;
  font-weight: 700;
  color: rgba(255, 255, 255, 0.82);
}
.wr-dash-poster-rank {
  position: absolute;
  top: 7px;
  left: 7px;
  width: 22px;
  height: 22px;
  display: grid;
  place-items: center;
  border-radius: 8px;
  font-size: 12px;
  font-weight: 700;
  color: #fff;
  background: rgba(11, 18, 26, 0.62);
  backdrop-filter: blur(6px);
}
.wr-dash-poster-rank.is-top {
  background: var(--accent);
  box-shadow: 0 2px 8px rgba(0, 200, 200, 0.4);
}
.wr-dash-poster-type {
  position: absolute;
  right: 6px;
  bottom: 6px;
  padding: 2px 6px;
  border-radius: 6px;
  font-size: 10.5px;
  font-weight: 600;
  color: #fff;
  background: rgba(11, 18, 26, 0.6);
  backdrop-filter: blur(6px);
}
.wr-dash-poster-title {
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.3;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.wr-dash-poster-meta {
  font-size: 11px;
  color: var(--text-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  font-variant-numeric: tabular-nums;
}

.wr-dash-empty {
  padding: 20px 12px;
  border-radius: 12px;
  background: var(--chip);
  color: var(--text-3);
  font-size: 12.5px;
  text-align: center;
}

.wr-dash-notice {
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
.wr-dash-notice b {
  color: var(--text);
  font-weight: 650;
}
.wr-dash-notice--warn {
  border-color: rgba(255, 176, 32, 0.45);
  background: color-mix(in srgb, #ffb020 10%, transparent);
}
.wr-dash-notice--err {
  border-color: rgba(255, 107, 107, 0.45);
  background: color-mix(in srgb, #ff6b6b 10%, transparent);
}
.wr-dash-link {
  border: 0;
  padding: 0;
  background: transparent;
  color: var(--accent-strong);
  font: inherit;
  font-weight: 600;
  cursor: pointer;
}

.wr-dash-skeleton {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.wr-dash-skel-row {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
}
.wr-dash-skel-row--posters {
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
}
.wr-dash-skel {
  position: relative;
  display: block;
  border-radius: 12px;
  overflow: hidden;
  background: var(--chip);
}
.wr-dash-skel--kpi {
  height: 64px;
}
.wr-dash-skel--poster {
  aspect-ratio: 2 / 3;
}
.wr-dash-skel::after {
  content: '';
  position: absolute;
  inset: 0;
  background: linear-gradient(90deg, transparent, rgba(255, 255, 255, 0.28), transparent);
  transform: translateX(-100%);
  animation: wr-dash-shimmer 1.3s ease infinite;
}
@keyframes wr-dash-shimmer {
  to {
    transform: translateX(100%);
  }
}

@container (max-width: 460px) {
  .wr-dash-body {
    padding: 14px 14px 16px;
  }
  .wr-dash-kpis {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .wr-dash-skel-row {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .wr-dash-top-sub {
    display: none;
  }
}

@media (prefers-reduced-motion: reduce) {
  .wr-dash-iconbtn.spin svg,
  .wr-dash-skel::after {
    animation: none;
  }
  .wr-dash-poster-frame img {
    transition: none;
  }
}
</style>
