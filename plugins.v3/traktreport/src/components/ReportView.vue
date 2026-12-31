<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { usePluginHost } from '../utils/host'
import * as fmt from '../utils/format'

const props = defineProps({
  api: { type: Object, default: null },
  hostSdk: { type: Object, default: null },
  nativeHost: { type: Object, default: null },
  pluginId: { type: String, default: '' },
  sourcePluginId: { type: String, default: '' },
  showSwitch: { type: Boolean, default: true },
  showClose: { type: Boolean, default: false },
  navKey: { type: String, default: 'main' },
  layout: { type: String, default: 'dialog' },
})

const emit = defineEmits(['action', 'close', 'switch', 'layout'])

const host = usePluginHost(props)

const showSettings = computed(() => props.showSwitch)

const ACCENT = fmt.ACCENT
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
const loading = ref(false)
const refreshing = ref(false)
const errorText = ref('')
const period = ref('month')
const metric = ref('count')
const date = ref('')
const selectedUser = ref('all')
const posters = reactive({})

let posterUrls = []
let postersAlive = true
let loadToken = 0
let initialized = false

const isAdmin = computed(() => meta.value?.is_admin === true)
const users = computed(() => meta.value?.users || [])
const dataSourceOk = computed(() => meta.value?.data_source?.ok === true)
const rangeLabel = computed(() => overview.value?.range?.label || '')
const viewer = computed(() => overview.value?.viewer || {})

const kpis = computed(() => {
  const k = overview.value?.kpis
  if (!k) return []
  const duration = fmt.splitDuration(k.duration?.value)
  const avg = fmt.splitDuration(k.avg_per_day?.value)
  return [
    {
      key: 'duration',
      label: '估算时长',
      value: duration.value,
      unit: duration.unit,
      delta: fmt.deltaOf(k.duration?.value, k.duration?.prev),
      hint: '按片长估算',
    },
    {
      key: 'plays',
      label: '观看次数',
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
    {
      key: 'avg',
      label: '日均估算',
      value: avg.value,
      unit: avg.unit,
      delta: fmt.deltaOf(k.avg_per_day?.value, k.avg_per_day?.prev),
      hint: '较上周期',
    },
  ]
})

const trendTitle = computed(() => {
  const p = overview.value?.period || period.value
  const prefix = { day: '全天', week: '本周', month: '本月', year: '年度' }[p] || ''
  return `${prefix}${metric.value === 'count' ? '播放趋势' : '观看趋势'}`
})

const trendSub = computed(() => {
  const p = overview.value?.period || period.value
  const gran = p === 'day' ? '按小时' : p === 'year' ? '按月' : '按天'
  return `${gran}统计${metric.value === 'count' ? '观看次数（次）' : '估算时长'}`
})

const trendModel = computed(() => {
  const t = overview.value?.trend
  if (!t || !Array.isArray(t.labels) || !t.labels.length) return null
  const isCount = metric.value === 'count'
  const values = (isCount ? t.count : t.duration) || []
  const scale = fmt.trendScale(values, metric.value)
  const W = 720
  const H = 248
  const padL = 44
  const padR = 10
  const padT = 18
  const padB = 30
  const iw = W - padL - padR
  const ih = H - padT - padB
  const max = Math.max(...values, 1) * 1.15
  const n = values.length
  const step = iw / n
  const barW = Math.max(4, Math.min(26, step * 0.58))
  const avg = values.reduce((a, b) => a + b, 0) / n
  const baseY = padT + ih
  const bars = values.map((v, i) => {
    const h = Math.max(1, (v / max) * ih)
    const x = padL + i * step + (step - barW) / 2
    return {
      x,
      y: baseY - h,
      w: barW,
      h,
      zero: v === 0,
      label: t.labels[i],
      tip: isCount ? `${fmt.formatCount(v)} 次` : fmt.formatDuration(v),
    }
  })
  const grid = [0, 1, 2, 3, 4].map(g => {
    const y = baseY - (ih * g) / 4
    return { y, isBase: g === 0, label: scale.axis((max * g) / 4) }
  })
  const skip = n > 20 ? 3 : n > 12 ? 2 : 1
  const xLabels = []
  for (let j = 0; j < n; j += 1) {
    if (j % skip !== 0 && j !== n - 1) continue
    xLabels.push({ x: padL + j * step + step / 2, text: t.labels[j] })
  }
  return {
    W,
    H,
    padL,
    baseY,
    bars,
    grid,
    xLabels,
    hasAvg: avg > 0,
    avgY: baseY - (avg / max) * ih,
  }
})

function barPath(bar) {
  const model = trendModel.value
  if (!model) return ''
  const baseY = model.baseY
  const r = Math.min(4, bar.w / 2, bar.h)
  return (
    `M${bar.x},${baseY} L${bar.x},${bar.y + r} Q${bar.x},${bar.y} ${bar.x + r},${bar.y} ` +
    `L${bar.x + bar.w - r},${bar.y} Q${bar.x + bar.w},${bar.y} ${bar.x + bar.w},${bar.y + r} ` +
    `L${bar.x + bar.w},${baseY} Z`
  )
}

const donutModel = computed(() => {
  const types = overview.value?.types || []
  const total = types.reduce((sum, item) => sum + (Number(item.duration) || 0), 0)
  if (!types.length || total <= 0) return null
  const R = 62
  const C = 2 * Math.PI * R
  let offset = 0
  const segments = types.map((item, idx) => {
    const frac = (Number(item.duration) || 0) / total
    const len = C * frac
    const visible = Math.max(0, len - 2.5)
    const segment = {
      key: item.key || item.name,
      name: item.name,
      percent: Math.round(frac * 100),
      duration: item.duration,
      plays: item.plays,
      color: fmt.SERIES_COLORS[idx % fmt.SERIES_COLORS.length],
      dasharray: `${visible} ${C - visible}`,
      dashoffset: -offset,
    }
    offset += len
    return segment
  })
  return { R, segments, totalLabel: fmt.compactDuration(total) }
})

const heatModel = computed(() => {
  const heat = overview.value?.heatmap?.[metric.value]
  if (!Array.isArray(heat) || heat.length !== 7) return null
  const isCount = metric.value === 'count'
  const days = ['一', '二', '三', '四', '五', '六', '日']
  const cell = 24
  const gap = 4
  const left = 30
  const top = 6
  const bottom = 22
  const W = left + 24 * (cell + gap) + 6
  const H = top + 7 * (cell + gap) + bottom
  let max = 0
  heat.forEach(row => {
    ;(row || []).forEach(v => {
      if (v > max) max = v
    })
  })
  const cells = []
  for (let d = 0; d < 7; d += 1) {
    for (let h = 0; h < 24; h += 1) {
      const v = Number(heat[d]?.[h]) || 0
      cells.push({
        key: `${d}-${h}`,
        x: left + h * (cell + gap),
        y: top + d * (cell + gap),
        w: cell,
        h: cell,
        opacity: fmt.heatOpacity(v, max),
        tip: `周${days[d]} ${h}:00 · ${
          v > 0 ? (isCount ? `${fmt.formatCount(v)} 次` : fmt.formatDuration(v)) : '无记录'
        }`,
      })
    }
  }
  const dayLabels = days.map((name, d) => ({
    text: name,
    x: left - 8,
    y: top + d * (cell + gap) + cell / 2 + 4,
  }))
  const hourLabels = []
  for (let hh = 0; hh < 24; hh += 3) {
    hourLabels.push({
      text: `${hh}时`,
      x: left + hh * (cell + gap) + cell / 2,
      y: H - 6,
    })
  }
  return { W, H, cells, dayLabels, hourLabels }
})

const userModel = computed(() => {
  const list = overview.value?.users || []
  const isCount = metric.value === 'count'
  const valueOf = item => (isCount ? Number(item.plays) || 0 : Number(item.duration) || 0)
  const max = Math.max(...list.map(valueOf), 1)
  const total = list.reduce((sum, item) => sum + valueOf(item), 0) || 1
  return list.map((item, idx) => ({
    user_id: item.user_id,
    name: item.name || item.user_id,
    pct: Math.round((valueOf(item) / max) * 100),
    share: Math.round((valueOf(item) / total) * 100),
    text: isCount
      ? `${fmt.formatCount(item.plays)} 次`
      : fmt.compactDuration(item.duration),
    color: fmt.SERIES_COLORS[idx % fmt.SERIES_COLORS.length],
    nextColor: fmt.SERIES_COLORS[(idx + 2) % fmt.SERIES_COLORS.length],
  }))
})

function decorateTop(list) {
  const isCount = metric.value === 'count'
  return (list || []).map((item, idx) => {
    const posterId = String(item.poster_item_id ?? '').trim()
    const mediaType = item.item_type === 'episode' ? 'tv' : 'movie'
    const posterKey = posterId ? `${mediaType}:${posterId}` : ''
    return {
      key: `${item.item_id || item.title}-${idx}`,
      title: item.title,
      initial: (item.title || '?').slice(0, 1),
      rank: idx + 1,
      plays: item.plays,
      duration: item.duration,
      posterId,
      posterKey,
      poster: posterKey ? (posters[posterKey] || '') : '',
      right: isCount
        ? `${fmt.formatCount(item.plays)} 次`
        : fmt.formatDuration(item.duration),
    }
  })
}

const topMovies = computed(() => decorateTop(ranking.value?.movies))
const topTvs = computed(() => decorateTop(ranking.value?.tvs))

function posterStyle(item) {
  if (item.poster) return { background: 'transparent' }
  return { background: POSTER_GRADIENTS[(item.rank - 1) % POSTER_GRADIENTS.length] }
}

function onPosterError(item) {
  if (item.posterKey) posters[item.posterKey] = ''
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

const POSTER_CONCURRENCY = 6

async function loadPosters(items) {
  const entries = new Map()
  for (const item of items || []) {
    const id = String(item.poster_item_id ?? '').trim()
    if (!id) continue
    const mediaType = item.item_type === 'episode' ? 'tv' : 'movie'
    const key = `${mediaType}:${id}`
    if (!entries.has(key)) entries.set(key, { id, mediaType })
  }
  const queue = [...entries.entries()].filter(([key]) => posters[key] === undefined)
  if (!queue.length) return
  const worker = async () => {
    while (queue.length) {
      if (!postersAlive) return
      const [key, { id, mediaType }] = queue.shift()
      try {
        const blob = await host.apiGet('poster', {
          params: { item_id: id, media_type: mediaType, v: '2' },
          responseType: 'blob',
          timeout: 20000,
        })
        if (!postersAlive) return
        if (blob instanceof Blob) {
          const url = URL.createObjectURL(blob)
          posterUrls.push(url)
          posters[key] = url
        } else {
          posters[key] = ''
        }
      } catch {
        posters[key] = ''
      }
    }
  }
  const workers = Array.from(
    { length: Math.min(POSTER_CONCURRENCY, queue.length) },
    () => worker(),
  )
  await Promise.all(workers)
}

async function loadReport(options = {}) {
  const { silent = false } = options
  const token = ++loadToken
  if (!silent) loading.value = true
  errorText.value = ''
  try {
    const params = { period: period.value, date: date.value }
    if (selectedUser.value !== 'all') params.user = selectedUser.value
    const [overviewData, rankingData] = await Promise.all([
      host.apiGet('overview', { params }).then(host.unwrap),
      host.apiGet('ranking', { params: { ...params, limit: 5 } }).then(host.unwrap),
    ])
    if (token !== loadToken) return
    overview.value = overviewData
    ranking.value = rankingData
    if (overviewData?.ok && rankingData?.ok) {
      loadPosters([...(rankingData.movies || []), ...(rankingData.tvs || [])])
    }
  } catch (error) {
    if (token !== loadToken) return
    errorText.value = error?.message || '加载观影报告失败'
  } finally {
    if (token === loadToken) loading.value = false
  }
}

async function loadMeta() {
  loading.value = true
  try {
    const data = host.unwrap(await host.apiGet('meta'))
    meta.value = data
    period.value = data.default_period || 'month'
    date.value = data.today || fmt.formatDate(new Date())
    if (data.enabled && data.data_source?.ok) {
      await loadReport()
    }
  } catch (error) {
    errorText.value = error?.message || '加载插件信息失败'
  } finally {
    loading.value = false
  }
}

async function refresh() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    await host.apiPost('refresh')
    clearPosters()
    await loadMeta()
    host.notify('success', '已刷新观影数据')
  } catch (error) {
    host.notify('warning', error?.message || '刷新失败')
  } finally {
    refreshing.value = false
  }
}

function shift(direction) {
  date.value = fmt.shiftDate(date.value, period.value, direction)
}

watch([period, date, selectedUser], () => {
  if (!initialized) return
  if (meta.value?.enabled && dataSourceOk.value) loadReport()
})

onMounted(async () => {
  await loadMeta()
  initialized = true
})

onBeforeUnmount(() => {
  postersAlive = false
  loadToken += 1
  clearPosters()
})
</script>

<template>
  <div class="wr-shell" :class="{ 'wr-dark': host.isDark.value, 'wr-shell--sidebar': layout === 'sidebar' }">
    <div v-if="loading && overview" class="wr-progress" aria-hidden="true"></div>

    <!-- 不用 <header>：App 原生壳会把页面 header 里的按钮全部投影成系统顶栏动作 -->
    <div class="wr-hero">
      <div class="wr-hero-title">
        <h1>Trakt 观影报告</h1>
        <p v-if="meta?.server">
          数据源 <b>{{ meta.server.name }}</b> · Trakt 公开观看历史 · 时长按片长估算
        </p>
        <p v-else>数据源 · Trakt 公开观看历史 · 时长按片长估算</p>
      </div>
      <div class="wr-controls">
        <div class="wr-seg" role="tablist" aria-label="时间维度">
          <button
            v-for="item in fmt.PERIOD_OPTIONS"
            :key="item.value"
            type="button"
            role="tab"
            :aria-selected="period === item.value"
            :class="{ active: period === item.value }"
            @click="period = item.value"
          >
            {{ item.title }}
          </button>
        </div>
        <div class="wr-seg wr-seg--sm" role="tablist" aria-label="统计指标">
          <button
            type="button"
            role="tab"
            :aria-selected="metric === 'duration'"
            :class="{ active: metric === 'duration' }"
            @click="metric = 'duration'"
          >
            时长
          </button>
          <button
            type="button"
            role="tab"
            :aria-selected="metric === 'count'"
            :class="{ active: metric === 'count' }"
            @click="metric = 'count'"
          >
            次数
          </button>
        </div>
        <div class="wr-nav-date">
          <button type="button" aria-label="上一周期" @click="shift(-1)">‹</button>
          <span>{{ rangeLabel || date }}</span>
          <button type="button" aria-label="下一周期" @click="shift(1)">›</button>
        </div>
        <div v-if="isAdmin && users.length" class="wr-select-wrap">
          <select v-model="selectedUser" class="wr-select" aria-label="选择用户">
            <option value="all">全部用户</option>
            <option v-for="item in users" :key="item.id" :value="item.id">{{ item.name }}</option>
          </select>
        </div>
        <button
          v-if="showSettings"
          type="button"
          class="wr-icon-btn"
          title="设置"
          aria-label="设置"
          @click="emit('switch')"
        >
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
            <circle cx="12" cy="12" r="3" />
            <path d="M19.4 15a1.7 1.7 0 0 0 .34 1.87l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.7 1.7 0 0 0-1.87-.34 1.7 1.7 0 0 0-1 1.55V21a2 2 0 1 1-4 0v-.09a1.7 1.7 0 0 0-1.11-1.55 1.7 1.7 0 0 0-1.87.34l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.7 1.7 0 0 0 .34-1.87 1.7 1.7 0 0 0-1.55-1H3a2 2 0 1 1 0-4h.09a1.7 1.7 0 0 0 1.55-1.11 1.7 1.7 0 0 0-.34-1.87l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.7 1.7 0 0 0 1.87.34h.08a1.7 1.7 0 0 0 1-1.55V3a2 2 0 1 1 4 0v.09a1.7 1.7 0 0 0 1 1.55 1.7 1.7 0 0 0 1.87-.34l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.7 1.7 0 0 0-.34 1.87v.08a1.7 1.7 0 0 0 1.55 1H21a2 2 0 1 1 0 4h-.09a1.7 1.7 0 0 0-1.51 1z" />
          </svg>
        </button>
        <button
          type="button"
          class="wr-icon-btn"
          :class="{ spin: refreshing }"
          title="刷新数据"
          aria-label="刷新数据"
          @click="refresh"
        >
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
            <path d="M21 12a9 9 0 1 1-2.6-6.4" />
            <path d="M21 3v6h-6" />
          </svg>
        </button>
        <!-- 弹窗场景由插件自己提供关闭入口：Web 弹窗与 App 原生壳的关闭事件都可用 -->
        <button
          v-if="showClose"
          type="button"
          class="wr-icon-btn wr-icon-btn--close"
          title="关闭"
          aria-label="关闭"
          @click="emit('close')"
        >
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
            <path d="M6 6l12 12M18 6L6 18" />
          </svg>
        </button>
      </div>
    </div>

    <div v-if="meta && !meta.enabled" class="wr-notice wr-notice--warn">
      <b>插件未启用</b>
      <span>请在插件设置中启用「Trakt 观影报告」后查看数据。</span>
    </div>
    <div v-else-if="meta && !dataSourceOk" class="wr-notice wr-notice--warn">
      <b>未配置 Trakt 数据源</b>
      <span>{{ meta.data_source?.error || '请填写 Trakt 用户名与 Client ID 并保存设置' }}。配置后点击右上角刷新按钮重试。</span>
    </div>
    <div v-else-if="errorText" class="wr-notice wr-notice--err">
      <span>{{ errorText }}</span>
      <button type="button" class="wr-link-btn" @click="loadMeta()">重试</button>
    </div>
    <div v-else-if="overview && overview.ok === false" class="wr-notice wr-notice--err">
      <span>{{ overview.error || '加载失败' }}</span>
      <button type="button" class="wr-link-btn" @click="loadReport()">重试</button>
    </div>

    <template v-else>
      <section class="wr-kpis">
        <template v-if="kpis.length">
          <div v-for="item in kpis" :key="item.key" class="wr-kpi">
            <div class="wr-kpi-label">{{ item.label }}</div>
            <div class="wr-kpi-value">
              <strong>{{ item.value }}</strong>
              <em v-if="item.unit">{{ item.unit }}</em>
            </div>
            <div class="wr-kpi-foot">
              <span v-if="item.delta && item.delta.text" class="wr-delta" :class="`wr-delta--${item.delta.tone}`">{{ item.delta.text }}</span>
              <span>{{ item.hint }}</span>
            </div>
          </div>
        </template>
        <template v-else>
          <div v-for="n in 5" :key="n" class="wr-kpi wr-kpi--skeleton">
            <div class="wr-skel wr-skel--sm"></div>
            <div class="wr-skel wr-skel--lg"></div>
            <div class="wr-skel wr-skel--sm"></div>
          </div>
        </template>
      </section>

      <section class="wr-grid">
        <article class="wr-card wr-span-8 wr-card--trend">
          <div class="wr-card-head">
            <div>
              <h3>{{ trendTitle }}</h3>
              <p>{{ trendSub }}</p>
            </div>
            <div class="wr-legend">
              <span><i class="wr-dot" :style="{ background: ACCENT }"></i>{{ metric === 'count' ? '观看次数' : '估算时长' }}</span>
              <span><i class="wr-line"></i>均值</span>
            </div>
          </div>
          <div class="wr-chart">
            <svg
              v-if="trendModel"
              :viewBox="`0 0 ${trendModel.W} ${trendModel.H}`"
              role="img"
              aria-label="观看趋势"
            >
              <g v-for="line in trendModel.grid" :key="line.y">
                <line
                  :x1="trendModel.padL"
                  :y1="line.y"
                  :x2="trendModel.W - 10"
                  :y2="line.y"
                  stroke="currentColor"
                  :stroke-opacity="line.isBase ? 0.16 : 0.07"
                  stroke-width="1"
                />
                <text
                  :x="trendModel.padL - 8"
                  :y="line.y + 4"
                  text-anchor="end"
                  font-size="10.5"
                  fill="currentColor"
                  fill-opacity="0.5"
                >
                  {{ line.label }}
                </text>
              </g>
              <path
                v-for="(bar, index) in trendModel.bars"
                :key="index"
                :d="barPath(bar)"
                :fill="bar.zero && period === 'day' ? 'currentColor' : ACCENT"
                :fill-opacity="bar.zero && period === 'day' ? 0.12 : 0.9"
              >
                <title>{{ bar.label }} · {{ bar.tip }}</title>
              </path>
              <line
                v-if="trendModel.hasAvg"
                :x1="trendModel.padL"
                :y1="trendModel.avgY"
                :x2="trendModel.W - 10"
                :y2="trendModel.avgY"
                stroke="#FFB020"
                stroke-width="1.6"
                stroke-dasharray="5 5"
                opacity="0.9"
              />
              <text
                v-for="label in trendModel.xLabels"
                :key="label.x"
                :x="label.x"
                :y="trendModel.H - 9"
                text-anchor="middle"
                font-size="10.5"
                fill="currentColor"
                fill-opacity="0.5"
              >
                {{ label.text }}
              </text>
            </svg>
            <div v-else class="wr-empty">暂无趋势数据</div>
          </div>
        </article>

        <article class="wr-card wr-span-4 wr-card--types">
          <div class="wr-card-head">
            <div>
              <h3>内容类型分布</h3>
              <p>按播放时长占比</p>
            </div>
          </div>
          <div v-if="donutModel" class="wr-donut-wrap">
            <svg viewBox="0 0 160 160" role="img" aria-label="内容类型分布">
              <circle cx="80" cy="80" :r="donutModel.R" fill="none" stroke="currentColor" stroke-opacity="0.07" stroke-width="20" />
              <circle
                v-for="segment in donutModel.segments"
                :key="segment.key"
                cx="80"
                cy="80"
                :r="donutModel.R"
                fill="none"
                :stroke="segment.color"
                stroke-width="20"
                :stroke-dasharray="segment.dasharray"
                :stroke-dashoffset="segment.dashoffset"
                transform="rotate(-90 80 80)"
                stroke-linecap="round"
              >
                <title>{{ segment.name }} · {{ segment.percent }}%</title>
              </circle>
              <text x="80" y="76" text-anchor="middle" font-size="22" font-weight="700" fill="currentColor">{{ donutModel.totalLabel }}</text>
              <text x="80" y="95" text-anchor="middle" font-size="11" fill="currentColor" fill-opacity="0.5">总时长</text>
            </svg>
            <div class="wr-donut-list">
              <div v-for="segment in donutModel.segments" :key="segment.key" class="wr-donut-item">
                <span class="wr-donut-name"><i :style="{ background: segment.color }"></i>{{ segment.name }}</span>
                <span class="wr-donut-val">{{ segment.percent }}%</span>
              </div>
            </div>
          </div>
          <div v-else class="wr-empty">暂无类型数据</div>
        </article>

        <article class="wr-card wr-span-8 wr-card--heat">
          <div class="wr-card-head">
            <div>
              <h3>观看时段热力图</h3>
              <p>{{ metric === 'count' ? '周几 × 小时，颜色越深播放越频繁' : '周几 × 小时，颜色越深观看越集中' }}</p>
            </div>
            <div class="wr-legend">
              <span>少</span>
              <span class="wr-heat-legend">
                <i v-for="n in 5" :key="n" :style="{ background: ACCENT, opacity: 0.15 * n }"></i>
              </span>
              <span>多</span>
            </div>
          </div>
          <div class="wr-chart">
            <svg
              v-if="heatModel"
              :viewBox="`0 0 ${heatModel.W} ${heatModel.H}`"
              role="img"
              aria-label="观看时段热力图"
            >
              <text
                v-for="label in heatModel.dayLabels"
                :key="label.text"
                :x="label.x"
                :y="label.y"
                text-anchor="end"
                font-size="10.5"
                fill="currentColor"
                fill-opacity="0.5"
              >
                {{ label.text }}
              </text>
              <rect
                v-for="cell in heatModel.cells"
                :key="cell.key"
                :x="cell.x"
                :y="cell.y"
                :width="cell.w"
                :height="cell.h"
                rx="6"
                :fill="ACCENT"
                :fill-opacity="cell.opacity"
              >
                <title>{{ cell.tip }}</title>
              </rect>
              <text
                v-for="label in heatModel.hourLabels"
                :key="label.text"
                :x="label.x"
                :y="label.y"
                text-anchor="middle"
                font-size="10.5"
                fill="currentColor"
                fill-opacity="0.5"
              >
                {{ label.text }}
              </text>
            </svg>
            <div v-else class="wr-empty">暂无时段数据</div>
          </div>
        </article>

        <article class="wr-card wr-span-4 wr-card--users">
          <div class="wr-card-head">
            <div>
              <h3>数据源状态</h3>
              <p>Trakt 公开历史 · 单账号视角</p>
            </div>
          </div>
          <div v-if="userModel.length" class="wr-user-list">
            <div v-for="item in userModel" :key="item.user_id" class="wr-user-row">
              <span class="wr-avatar" :style="{ background: `linear-gradient(135deg, ${item.color}, ${item.nextColor})` }">
                {{ (item.name || '?').slice(0, 1).toUpperCase() }}
              </span>
              <div class="wr-user-meta">
                <div class="wr-user-line">
                  <b>{{ item.name }}</b>
                  <span>{{ item.text }}</span>
                </div>
                <div class="wr-track"><i :style="{ width: `${item.pct}%` }"></i></div>
              </div>
              <span class="wr-user-pct">{{ item.share }}%</span>
            </div>
          </div>
          <div v-else class="wr-empty wr-empty--sm">
            已同步 {{ meta?.sync_state?.total_rows ?? 0 }} 条记录
          </div>
          <div class="wr-hint">
            最近同步：{{ meta?.sync_state?.last_sync_at || '尚未同步' }}。Trakt 公开历史只有一个账号视角，不提供多用户排行。
          </div>
        </article>

        <article class="wr-card wr-span-12 wr-card--top">
          <div class="wr-card-head">
            <div>
              <h3>Top 榜单</h3>
              <p>按{{ metric === 'count' ? '观看次数' : '估算时长' }}排序</p>
            </div>
          </div>
          <div class="wr-top-wrap">
            <div class="wr-top-col">
              <h4><span>电影</span> Top 5</h4>
              <div v-if="topMovies.length" class="wr-poster-list">
                <div v-for="item in topMovies" :key="item.key" class="wr-poster-row">
                  <span class="wr-rank">{{ item.rank }}</span>
                  <span class="wr-poster" :style="posterStyle(item)">
                    <img
                      v-if="item.poster"
                      :src="item.poster"
                      :alt="item.title"
                      loading="lazy"
                      @error="onPosterError(item)"
                    />
                    <template v-else>{{ item.initial }}</template>
                  </span>
                  <span class="wr-poster-title">
                    <b>{{ item.title }}</b>
                    <small>{{ fmt.formatCount(item.plays) }} 次 · {{ fmt.formatDuration(item.duration) }}</small>
                  </span>
                  <span class="wr-poster-right">{{ item.right }}</span>
                </div>
              </div>
              <div v-else class="wr-empty wr-empty--sm">暂无电影榜单</div>
            </div>
            <div class="wr-top-col">
              <h4><span>剧集</span> Top 5</h4>
              <div v-if="topTvs.length" class="wr-poster-list">
                <div v-for="item in topTvs" :key="item.key" class="wr-poster-row">
                  <span class="wr-rank">{{ item.rank }}</span>
                  <span class="wr-poster" :style="posterStyle(item)">
                    <img
                      v-if="item.poster"
                      :src="item.poster"
                      :alt="item.title"
                      loading="lazy"
                      @error="onPosterError(item)"
                    />
                    <template v-else>{{ item.initial }}</template>
                  </span>
                  <span class="wr-poster-title">
                    <b>{{ item.title }}</b>
                    <small>{{ fmt.formatCount(item.plays) }} 次 · {{ fmt.formatDuration(item.duration) }}</small>
                  </span>
                  <span class="wr-poster-right">{{ item.right }}</span>
                </div>
              </div>
              <div v-else class="wr-empty wr-empty--sm">暂无剧集榜单</div>
            </div>
          </div>
        </article>
      </section>
    </template>
  </div>
</template>

<style scoped>
.wr-shell {
  --accent: #00c8c8;
  --accent-strong: #00a8a8;
  --accent-soft: rgba(0, 200, 200, 0.12);
  --bg: #f4f6f8;
  --surface: #ffffff;
  --surface-2: #f8fafb;
  --text: #10212b;
  --text-2: #5b6b78;
  --text-3: #8a99a6;
  --border: #e3e9ee;
  --shadow: 0 1px 2px rgba(16, 33, 43, 0.04), 0 8px 24px -12px rgba(16, 33, 43, 0.14);
  --radius: 16px;
  position: relative;
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, 'PingFang SC', 'HarmonyOS Sans SC',
    'Microsoft YaHei', 'Segoe UI', Roboto, sans-serif;
  font-size: 14px;
  line-height: 1.5;
  background: var(--bg);
  border-radius: var(--radius);
  padding: 22px 22px 40px;
  -webkit-font-smoothing: antialiased;
}
/* 暗色：透明玻璃风格，根背景透明透出宿主玻璃背景，卡片用低透明度白色叠加 */
.wr-shell.wr-dark {
  --bg: transparent;
  --surface: rgba(255, 255, 255, 0.06);
  --surface-2: rgba(255, 255, 255, 0.09);
  --text: #eef7f5;
  --text-2: rgba(238, 247, 245, 0.74);
  --text-3: rgba(238, 247, 245, 0.48);
  --border: rgba(255, 255, 255, 0.1);
  --shadow: none;
  --accent-soft: rgba(0, 200, 200, 0.16);
}
.wr-shell *,
.wr-shell *::before,
.wr-shell *::after {
  box-sizing: border-box;
}
/* 侧栏全页模式：铺满宿主内容区，去掉弹窗式的居中限宽；
   不铺自己的底色（透出宿主背景），卡片自带半透明表面 */
.wr-shell--sidebar {
  min-height: 100%;
  background: transparent;
  border-radius: 0;
  padding: 22px clamp(18px, 2.6vw, 40px) 44px;
}

.wr-progress {
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  height: 2px;
  border-radius: 16px 16px 0 0;
  background: linear-gradient(90deg, transparent, var(--accent), transparent);
  background-size: 200% 100%;
  animation: wr-slide 1.1s linear infinite;
}
@keyframes wr-slide {
  from {
    background-position: 200% 0;
  }
  to {
    background-position: -200% 0;
  }
}

.wr-hero {
  display: flex;
  flex-wrap: wrap;
  gap: 16px;
  align-items: flex-end;
  justify-content: space-between;
  margin-bottom: 20px;
}
.wr-hero-title h1 {
  margin: 0;
  font-size: 26px;
  font-weight: 700;
  letter-spacing: -0.4px;
  line-height: 1.2;
}
.wr-hero-title p {
  margin: 6px 0 0;
  color: var(--text-2);
  font-size: 13px;
}
.wr-hero-title p b {
  color: var(--accent-strong);
  font-weight: 600;
}
.wr-controls {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
}

.wr-seg {
  display: inline-flex;
  padding: 3px;
  gap: 2px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  box-shadow: var(--shadow);
}
.wr-seg button {
  border: 0;
  background: transparent;
  color: var(--text-2);
  padding: 7px 14px;
  border-radius: 9px;
  cursor: pointer;
  font: inherit;
  font-weight: 550;
  font-size: 13px;
  transition: background 0.18s ease, color 0.18s ease;
}
.wr-seg button:hover {
  color: var(--text);
}
.wr-seg button.active {
  background: var(--accent);
  color: #fff;
  box-shadow: 0 2px 8px rgba(0, 200, 200, 0.35);
}
.wr-seg--sm button {
  padding: 5px 10px;
  font-size: 12px;
  border-radius: 7px;
}

.wr-nav-date {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 3px;
  box-shadow: var(--shadow);
}
.wr-nav-date button {
  width: 30px;
  height: 30px;
  border: 0;
  background: transparent;
  border-radius: 8px;
  color: var(--text-2);
  cursor: pointer;
  font-size: 16px;
  line-height: 1;
}
.wr-nav-date button:hover {
  background: var(--surface-2);
  color: var(--text);
}
.wr-nav-date span {
  min-width: 118px;
  text-align: center;
  font-weight: 600;
  font-size: 13px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  padding: 0 4px;
}

.wr-select-wrap {
  position: relative;
}
.wr-select {
  appearance: none;
  -webkit-appearance: none;
  background: var(--surface);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 9px 34px 9px 13px;
  font: inherit;
  font-size: 13px;
  font-weight: 550;
  box-shadow: var(--shadow);
  cursor: pointer;
  outline: none;
}
.wr-select-wrap::after {
  content: '';
  position: absolute;
  right: 13px;
  top: 50%;
  width: 7px;
  height: 7px;
  border-right: 1.6px solid var(--text-3);
  border-bottom: 1.6px solid var(--text-3);
  transform: translateY(-70%) rotate(45deg);
  pointer-events: none;
}

.wr-icon-btn {
  width: 36px;
  height: 36px;
  display: grid;
  place-items: center;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  color: var(--text-2);
  cursor: pointer;
  box-shadow: var(--shadow);
  transition: color 0.18s ease;
}
.wr-icon-btn:hover {
  color: var(--accent-strong);
}
.wr-icon-btn--close:hover {
  color: #e5484d;
  border-color: rgba(229, 72, 77, 0.45);
}
.wr-icon-btn.spin svg {
  animation: wr-spin 0.6s linear infinite;
}
@keyframes wr-spin {
  to {
    transform: rotate(360deg);
  }
}

.wr-notice {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 10px;
  padding: 14px 16px;
  border-radius: 14px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text-2);
  font-size: 13px;
  box-shadow: var(--shadow);
  margin-bottom: 16px;
}
.wr-notice b {
  color: var(--text);
  font-weight: 650;
}
.wr-notice--warn {
  border-color: rgba(255, 176, 32, 0.45);
  background: color-mix(in srgb, #ffb020 10%, var(--surface));
}
.wr-notice--err {
  border-color: rgba(255, 107, 107, 0.45);
  background: color-mix(in srgb, #ff6b6b 10%, var(--surface));
}
.wr-link-btn {
  border: 0;
  background: transparent;
  color: var(--accent-strong);
  font: inherit;
  font-weight: 600;
  cursor: pointer;
  padding: 0;
  text-decoration: underline;
}

.wr-kpis {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 14px;
  margin-bottom: 16px;
}
.wr-kpi {
  position: relative;
  overflow: hidden;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 16px 16px 14px;
  box-shadow: var(--shadow);
  min-width: 0;
}
.wr-kpi::after {
  content: '';
  position: absolute;
  right: -26px;
  top: -26px;
  width: 84px;
  height: 84px;
  border-radius: 50%;
  background: var(--accent-soft);
  pointer-events: none;
  z-index: 0;
}
.wr-kpi-label,
.wr-kpi-value,
.wr-kpi-foot {
  position: relative;
  z-index: 1;
}
.wr-kpi-label {
  color: var(--text-2);
  font-size: 12.5px;
  font-weight: 500;
}
.wr-kpi-value {
  margin-top: 8px;
  display: flex;
  align-items: baseline;
  gap: 5px;
  min-width: 0;
}
.wr-kpi-value strong {
  font-size: 26px;
  font-weight: 700;
  letter-spacing: -0.6px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.wr-kpi-value em {
  font-style: normal;
  color: var(--text-2);
  font-size: 12.5px;
  white-space: nowrap;
}
.wr-kpi-foot {
  margin-top: 8px;
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--text-3);
  min-height: 18px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.wr-delta {
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 6px;
  font-size: 11.5px;
  background: var(--accent-soft);
  color: var(--accent-strong);
}
.wr-delta--down {
  background: color-mix(in srgb, #ff6b9a 14%, transparent);
  color: #d94f7d;
}
.wr-delta--flat {
  background: var(--surface-2);
  color: var(--text-3);
}
.wr-kpi--skeleton {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.wr-skel {
  border-radius: 8px;
  background: linear-gradient(90deg, var(--surface-2), var(--border), var(--surface-2));
  background-size: 200% 100%;
  animation: wr-shimmer 1.4s ease infinite;
}
.wr-skel--sm {
  height: 12px;
  width: 55%;
}
.wr-skel--lg {
  height: 26px;
  width: 72%;
}
@keyframes wr-shimmer {
  from {
    background-position: 200% 0;
  }
  to {
    background-position: -200% 0;
  }
}

.wr-grid {
  display: grid;
  grid-template-columns: repeat(12, minmax(0, 1fr));
  gap: 16px;
}
.wr-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 18px 20px 16px;
  box-shadow: var(--shadow);
  min-width: 0;
}
.wr-span-4 {
  grid-column: span 4;
}
.wr-span-8 {
  grid-column: span 8;
}
.wr-span-12 {
  grid-column: span 12;
}
.wr-card-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 10px;
}
.wr-card-head h3 {
  margin: 0;
  font-size: 14.5px;
  font-weight: 650;
  letter-spacing: 0.1px;
}
.wr-card-head p {
  margin: 4px 0 0;
  color: var(--text-3);
  font-size: 12px;
}
.wr-legend {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  font-size: 12px;
  color: var(--text-2);
  align-items: center;
}
.wr-legend .wr-dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 3px;
  margin-right: 5px;
}
.wr-legend .wr-line {
  display: inline-block;
  width: 12px;
  height: 2px;
  border-radius: 2px;
  background: #ffb020;
  margin-right: 5px;
  vertical-align: middle;
}
.wr-heat-legend {
  display: inline-flex;
  gap: 3px;
}
.wr-heat-legend i {
  width: 8px;
  height: 8px;
  border-radius: 2px;
  display: inline-block;
}

.wr-chart {
  width: 100%;
}
.wr-chart svg {
  display: block;
  width: 100%;
  height: auto;
  overflow: visible;
}

.wr-donut-wrap {
  display: flex;
  align-items: center;
  gap: 16px;
}
.wr-donut-wrap svg {
  width: 152px;
  height: 152px;
  flex: none;
}
.wr-donut-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
  flex: 1;
  min-width: 0;
}
.wr-donut-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12.5px;
}
.wr-donut-name {
  display: flex;
  align-items: center;
  gap: 7px;
  color: var(--text-2);
  white-space: nowrap;
}
.wr-donut-name i {
  width: 9px;
  height: 9px;
  border-radius: 3px;
  flex: none;
}
.wr-donut-val {
  font-weight: 650;
  font-variant-numeric: tabular-nums;
}

.wr-user-list {
  display: flex;
  flex-direction: column;
  gap: 13px;
  margin-top: 4px;
}
.wr-user-row {
  display: grid;
  grid-template-columns: 30px 1fr auto;
  gap: 10px;
  align-items: center;
}
.wr-avatar {
  width: 30px;
  height: 30px;
  border-radius: 50%;
  display: grid;
  place-items: center;
  font-size: 12px;
  font-weight: 650;
  color: #fff;
}
.wr-user-meta {
  min-width: 0;
}
.wr-user-line {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  font-size: 12.5px;
  margin-bottom: 5px;
}
.wr-user-line b {
  font-weight: 600;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.wr-user-line span {
  color: var(--text-3);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.wr-track {
  height: 7px;
  border-radius: 99px;
  background: var(--surface-2);
  overflow: hidden;
}
.wr-track i {
  display: block;
  height: 100%;
  border-radius: 99px;
  background: linear-gradient(90deg, var(--accent), #4fa8ff);
  transition: width 0.45s cubic-bezier(0.2, 0.8, 0.2, 1);
}
.wr-user-pct {
  font-size: 12px;
  color: var(--text-2);
  font-variant-numeric: tabular-nums;
  width: 42px;
  text-align: right;
}
.wr-hint {
  margin-top: 14px;
  padding: 9px 11px;
  border-radius: 11px;
  background: var(--surface-2);
  border: 1px dashed var(--border);
  color: var(--text-3);
  font-size: 12px;
}

.wr-top-wrap {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 22px;
}
.wr-top-col h4 {
  margin: 0 0 10px;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-2);
  display: flex;
  align-items: center;
  gap: 6px;
}
.wr-top-col h4 span {
  color: var(--accent-strong);
}
.wr-poster-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.wr-poster-row {
  display: grid;
  grid-template-columns: 26px 42px 1fr auto;
  align-items: center;
  gap: 11px;
  padding: 7px 9px;
  border-radius: 11px;
  transition: background 0.16s ease;
}
.wr-poster-row:hover {
  background: var(--surface-2);
}
.wr-rank {
  font-size: 13px;
  font-weight: 700;
  color: var(--text-3);
  text-align: center;
  font-variant-numeric: tabular-nums;
}
.wr-poster-row:first-child .wr-rank {
  color: var(--accent-strong);
}
.wr-poster {
  width: 42px;
  height: 63px;
  border-radius: 8px;
  flex: none;
  display: grid;
  place-items: center;
  overflow: hidden;
  color: rgba(255, 255, 255, 0.92);
  font-size: 16px;
  font-weight: 700;
  letter-spacing: 1px;
  box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.12);
}
.wr-poster img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.wr-poster-title {
  min-width: 0;
}
.wr-poster-title b {
  display: block;
  font-size: 13px;
  font-weight: 600;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.wr-poster-title small {
  display: block;
  color: var(--text-3);
  font-size: 11.5px;
  margin-top: 3px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.wr-poster-right {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-2);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.wr-empty {
  display: grid;
  place-items: center;
  min-height: 140px;
  color: var(--text-3);
  font-size: 12.5px;
  border-radius: 12px;
  background: var(--surface-2);
  border: 1px dashed var(--border);
}
.wr-empty--sm {
  min-height: 72px;
}

@media (max-width: 1080px) {
  .wr-kpis {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
@media (max-width: 960px) {
  .wr-span-4,
  .wr-span-8 {
    grid-column: span 12;
  }
  .wr-top-wrap {
    grid-template-columns: 1fr;
  }
}
@media (max-width: 700px) {
  .wr-kpis {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .wr-shell {
    padding: 16px 14px 32px;
  }
  .wr-shell--sidebar {
    padding: 14px 12px 32px;
  }
  .wr-hero-title h1 {
    font-size: 22px;
  }
}
@media (max-width: 520px) {
  .wr-kpis {
    grid-template-columns: 1fr;
  }
  .wr-donut-wrap {
    flex-direction: column;
    align-items: stretch;
  }
  .wr-donut-wrap svg {
    align-self: center;
  }
}
@media (prefers-reduced-motion: reduce) {
  .wr-shell *,
  .wr-shell *::before,
  .wr-shell *::after {
    animation-duration: 0.001ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: 0.001ms !important;
  }
}

/* 侧栏全页 + 宽屏：重新排布为 6/3/3 与 6/6 两行，避免图表被拉得过宽过高 */
@media (min-width: 1600px) {
  .wr-shell--sidebar .wr-hero {
    margin-bottom: 22px;
  }
  .wr-shell--sidebar .wr-kpis {
    gap: 16px;
  }
  .wr-shell--sidebar .wr-kpi {
    padding: 18px 20px 16px;
  }
  .wr-shell--sidebar .wr-kpi-value strong {
    font-size: 30px;
  }
  .wr-shell--sidebar .wr-grid {
    gap: 18px;
  }
  .wr-shell--sidebar .wr-card {
    padding: 20px 22px 18px;
  }
  .wr-shell--sidebar .wr-card--trend {
    grid-column: 1 / span 6;
    grid-row: 1;
  }
  .wr-shell--sidebar .wr-card--types {
    grid-column: 7 / span 3;
    grid-row: 1;
  }
  .wr-shell--sidebar .wr-card--users {
    grid-column: 10 / span 3;
    grid-row: 1;
  }
  .wr-shell--sidebar .wr-card--heat {
    grid-column: 1 / span 6;
    grid-row: 2;
  }
  .wr-shell--sidebar .wr-card--top {
    grid-column: 7 / span 6;
    grid-row: 2;
  }
  .wr-shell--sidebar .wr-card--types .wr-donut-wrap {
    flex-direction: column;
    align-items: stretch;
    gap: 14px;
  }
  .wr-shell--sidebar .wr-card--types .wr-donut-wrap svg {
    align-self: center;
  }
  .wr-shell--sidebar .wr-card--users .wr-user-list {
    max-height: 296px;
    overflow-y: auto;
    padding-right: 4px;
  }
  .wr-shell--sidebar .wr-card--heat .wr-chart {
    display: flex;
    align-items: center;
  }
}
</style>
