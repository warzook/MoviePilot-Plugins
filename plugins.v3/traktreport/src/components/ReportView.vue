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
const heatLegend = fmt.HEAT_OPACITY

const POSTER_GRADIENTS = [
  'linear-gradient(160deg,#8A4A3A,#2A1512)',
  'linear-gradient(160deg,#4E6480,#141C28)',
  'linear-gradient(160deg,#4E7A6A,#16241F)',
  'linear-gradient(160deg,#5E4E86,#1B1630)',
  'linear-gradient(160deg,#4A5866,#161B20)',
  'linear-gradient(160deg,#7B3A3A,#241414)',
  'linear-gradient(160deg,#3F6E9A,#12202E)',
  'linear-gradient(160deg,#5B4A3E,#1C1512)',
]

const meta = ref(null)
const overview = ref(null)
const ranking = ref(null)
const loading = ref(false)
const refreshing = ref(false)
const syncing = ref(false)
const errorText = ref('')
const period = ref('month')
const metric = ref('count')
const date = ref('')
const selectedUser = ref('all')
const posters = reactive({})

const tip = reactive({ show: false, text: '', x: 0, y: 0 })

let posterUrls = []
let postersAlive = true
let loadToken = 0
let initialized = false

const isAdmin = computed(() => meta.value?.is_admin === true)
const users = computed(() => meta.value?.users || [])
const dataSourceOk = computed(() => meta.value?.data_source?.ok === true)
const rangeLabel = computed(() => overview.value?.range?.label || '')
const today = computed(() => meta.value?.today || fmt.formatDate(new Date()))
const syncState = computed(() => meta.value?.sync_state || {})

const kpis = computed(() => {
  const k = overview.value?.kpis
  if (!k) return []
  const duration = fmt.splitDuration(k.duration?.value)
  const avg = fmt.splitDuration(k.avg_per_day?.value)
  const activeDays = Number(k.active_days?.value) || 0
  const totalDays = Math.max(1, Number(k.active_days?.total_days) || 1)
  return [
    {
      key: 'duration',
      label: '估算时长',
      value: duration.value,
      unit: duration.unit,
      delta: fmt.deltaOf(k.duration?.value, k.duration?.prev),
      hint: '按片长估算',
      progress: null,
    },
    {
      key: 'plays',
      label: '观看次数',
      value: fmt.formatCount(k.plays?.value),
      unit: '次',
      delta: fmt.deltaOf(k.plays?.value, k.plays?.prev),
      hint: '较上周期',
      progress: null,
    },
    {
      key: 'items',
      label: '观看内容',
      value: fmt.formatCount(k.items?.value),
      unit: '部 / 集',
      delta: fmt.deltaOf(k.items?.value, k.items?.prev),
      hint: '去重条目',
      progress: null,
    },
    {
      key: 'active',
      label: '活跃天数',
      value: fmt.formatCount(activeDays),
      unit: '天',
      delta: null,
      hint: `${activeDays} / ${totalDays} 天`,
      progress: Math.min(100, Math.round((activeDays / totalDays) * 100)),
    },
    {
      key: 'avg',
      label: '日均估算',
      value: avg.value,
      unit: avg.unit,
      delta: fmt.deltaOf(k.avg_per_day?.value, k.avg_per_day?.prev),
      hint: '较上周期',
      progress: null,
    },
  ]
})

const insight = computed(() => {
  const ov = overview.value
  if (!ov?.kpis) return null
  const k = ov.kpis
  const p = ov.period || period.value
  const prefix = { day: '今天', week: '本周', month: '本月', year: '今年' }[p] || '本期'
  const parts = []
  const plain = text => ({ text, strong: false })
  const strong = text => ({ text, strong: true })

  const activeDays = Number(k.active_days?.value) || 0
  const totalDays = Math.max(1, Number(k.active_days?.total_days) || 1)
  if (p === 'day') {
    if (activeDays > 0) {
      parts.push(plain('今天看了 '), strong(`${fmt.formatCount(k.items?.value)} 部 / 集`))
    } else {
      parts.push(plain('今天还没有观看记录'))
    }
  } else if (activeDays > 0) {
    const word = p === 'year' ? '在观看' : '有观看'
    parts.push(plain(`${prefix} `))
    if (activeDays >= totalDays) parts.push(strong(`${activeDays} 天都有观看`))
    else parts.push(strong(`${activeDays} 天${word}`))
  } else {
    parts.push(plain(`${prefix}暂无观看记录`))
  }

  const heat = ov.heatmap?.count
  let peak = null
  if (Array.isArray(heat) && heat.length === 7) {
    let max = 0
    for (let d = 0; d < 7; d += 1) {
      for (let h = 0; h < 24; h += 1) {
        const v = Number(heat[d]?.[h]) || 0
        if (v > max) {
          max = v
          peak = { d, h }
        }
      }
    }
  }
  if (peak) {
    const label = p === 'day' ? `${peak.h} 点` : `${fmt.weekdayName(peak.d)} ${peak.h} 点`
    parts.push(plain('，'), strong(label), plain('最活跃'))
  }

  const candidates = [...(ranking.value?.movies || []), ...(ranking.value?.tvs || [])]
  const top = candidates.sort(
    (a, b) =>
      (Number(b.plays) || 0) - (Number(a.plays) || 0) ||
      (Number(b.duration) || 0) - (Number(a.duration) || 0),
  )[0]
  if (top?.title) {
    parts.push(plain('，看得最多的是'), strong(`《${top.title}》`))
  }

  const delta = fmt.deltaOf(k.duration?.value, k.duration?.prev)
  if (delta.pct !== 0) {
    const prevName = { day: '昨天', week: '上周', month: '上月', year: '去年' }[p] || '上周期'
    const word = delta.pct > 0 ? '多看' : '少看'
    parts.push(plain(`；比${prevName}${word} `), strong(`${Math.abs(delta.pct)}%`))
  }
  parts.push(plain('。'))
  return parts
})

const atCurrent = computed(() => fmt.isCurrentPeriod(date.value, period.value, today.value))

const trendModel = computed(() => {
  const t = overview.value?.trend
  if (!t || !Array.isArray(t.labels) || !t.labels.length) return null
  const isCount = metric.value === 'count'
  const raw = (isCount ? t.count : t.duration) || []
  const numbers = raw.map(v => Math.max(0, Number(v) || 0))
  const maxRaw = Math.max(...numbers, 0)
  let values = numbers
  let unit = '次'
  let scale = fmt.niceScale(maxRaw, 4, true)
  let axisFmt = v => String(Math.round(v))
  let tips = numbers.map(v => `${fmt.formatCount(v)} 次`)
  if (!isCount) {
    if (maxRaw >= 7200) {
      values = numbers.map(v => v / 3600)
      unit = '小时'
    } else {
      values = numbers.map(v => v / 60)
      unit = '分钟'
    }
    scale = fmt.niceScale(Math.max(...values, 0), 4, unit === '分钟')
    const digits = scale.step >= 1 ? 0 : scale.step >= 0.1 ? 1 : 2
    axisFmt = v => (scale.step >= 1 ? String(Math.round(v)) : v.toFixed(digits))
    tips = numbers.map(v => fmt.formatDuration(v))
  }
  const top = Math.max(scale.top, scale.step)
  const W = 720
  const H = 248
  const padL = 42
  const padR = 10
  const padT = 16
  const padB = 28
  const iw = W - padL - padR
  const ih = H - padT - padB
  const baseY = padT + ih
  const n = values.length
  const slot = iw / n
  const barW = Math.max(3, Math.min(24, slot * 0.56))
  const bars = values.map((v, i) => {
    const h = v > 0 ? Math.max(2, (v / top) * ih) : 2
    const x = padL + i * slot + (slot - barW) / 2
    return {
      key: i,
      x,
      y: baseY - h,
      w: barW,
      h,
      zero: v <= 0,
      slotX: padL + i * slot,
      slotW: slot,
      tip: `${t.labels[i]} · ${tips[i]}`,
    }
  })
  const grid = [0, 1, 2, 3, 4].map(i => ({
    key: i,
    y: baseY - (ih * i) / 4,
    isBase: i === 0,
    label: axisFmt(scale.step * i),
  }))
  const avgRaw = numbers.reduce((sum, v) => sum + v, 0) / n
  const avgText = isCount
    ? `${Math.round(avgRaw * 10) / 10} 次`
    : fmt.compactDuration(avgRaw)
  const xLabels = []
  let indices
  if (n <= 7 || n === 12) {
    indices = values.map((_, i) => i)
  } else if (n === 24) {
    indices = [0, 3, 6, 9, 12, 15, 18, 21]
  } else {
    const every = n > 20 ? 5 : 2
    indices = values.map((_, i) => i).filter(i => {
      if (i % every === 0) return true
      if (i !== n - 1) return false
      return (n - 1) % every >= 2
    })
  }
  indices.forEach(i => {
    xLabels.push({ key: i, x: padL + i * slot + slot / 2, text: t.labels[i] })
  })
  return {
    W,
    H,
    padL,
    padT,
    baseY,
    ih,
    bars,
    grid,
    xLabels,
    hasAvg: avgRaw > 0,
    avgY: baseY - (avgRaw / top) * ih,
    avgText,
    unit,
    isCount,
  }
})

const trendSub = computed(() => {
  const p = overview.value?.period || period.value
  const gran = { day: '按小时', week: '按周内各天', month: '按天', year: '按月' }[p] || '按天'
  if (metric.value === 'count') return `${gran}统计观看次数（次）`
  const unit = trendModel.value?.unit || '小时'
  return `${gran}统计估算时长（${unit}）`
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
  const isCount = metric.value === 'count'
  const field = isCount ? 'plays' : 'duration'
  const values = types.map(item => Number(item[field]) || 0)
  const total = values.reduce((sum, value) => sum + value, 0)
  if (!types.length || total <= 0) return null
  const percents = fmt.percentages(values)
  const R = 58
  const C = 2 * Math.PI * R
  let offset = 0
  const segments = types.map((item, index) => {
    const length = C * (values[index] / total)
    const visible = Math.max(1, length - 4)
    const segment = {
      key: item.key || item.name,
      name: item.name,
      percent: percents[index],
      color: fmt.SERIES_COLORS[index % fmt.SERIES_COLORS.length],
      dasharray: `${visible} ${C - visible}`,
      dashoffset: -offset,
    }
    offset += length
    return segment
  })
  const duration = fmt.splitDuration(total)
  const center = isCount
    ? { value: fmt.formatCount(total), sub: '观看次数' }
    : { value: duration.value, sub: `${duration.unit} · 估算` }
  return { R, segments, center }
})

const heatModel = computed(() => {
  const heat = overview.value?.heatmap?.[metric.value]
  if (!Array.isArray(heat) || heat.length !== 7) return null
  const isCount = metric.value === 'count'
  const days = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']
  const W = 720
  const H = 236
  const padL = 38
  const padR = 8
  const padT = 8
  const padB = 24
  const iw = W - padL - padR
  const ih = H - padT - padB
  const gap = 3
  const cw = (iw - gap * 23) / 24
  const ch = (ih - gap * 6) / 7
  let max = 0
  heat.forEach(row => {
    ;(row || []).forEach(value => {
      const num = Number(value) || 0
      if (num > max) max = num
    })
  })
  const cells = []
  for (let d = 0; d < 7; d += 1) {
    for (let h = 0; h < 24; h += 1) {
      const value = Number(heat[d]?.[h]) || 0
      const bin = fmt.heatBin(value, max)
      cells.push({
        key: `${d}-${h}`,
        x: padL + h * (cw + gap),
        y: padT + d * (ch + gap),
        w: cw,
        h: ch,
        fill: bin < 0 ? 'var(--heat-zero)' : 'var(--accent)',
        opacity: bin < 0 ? 1 : heatLegend[bin],
        tip: `${days[d]} ${String(h).padStart(2, '0')}:00 · ${
          value > 0
            ? isCount
              ? `${fmt.formatCount(value)} 次`
              : fmt.formatDuration(value)
            : '无记录'
        }`,
      })
    }
  }
  const dayLabels = days.map((name, d) => ({
    key: name,
    text: name,
    x: padL - 8,
    y: padT + d * (ch + gap) + ch / 2 + 3.5,
  }))
  const hourLabels = []
  for (let h = 0; h < 24; h += 3) {
    hourLabels.push({
      key: h,
      text: String(h).padStart(2, '0'),
      x: padL + h * (cw + gap) + cw / 2,
      y: H - 7,
    })
  }
  return { W, H, cells, dayLabels, hourLabels }
})

const sourceModel = computed(() => {
  const m = meta.value
  if (!m) return null
  const state = m.sync_state || {}
  const name = m.username || 'Trakt'
  const hasError = Boolean(state.last_error)
  const connected = Boolean(m.enabled && m.data_source?.ok && !hasError)
  const coverage = m.coverage || {}
  const startText = coverage.start ? String(coverage.start).slice(0, 7) : ''
  const endText = coverage.end
    ? coverage.end === today.value
      ? '今天'
      : String(coverage.end).slice(0, 7)
    : '今天'
  const interval = Number(m.sync_interval) || 0
  const ago = state.last_sync_at ? fmt.agoText(state.last_sync_at) : ''
  return {
    name,
    initial: (name || '?').slice(0, 1).toUpperCase(),
    statusText: hasError ? '同步异常' : connected ? '连接正常' : '未连接',
    statusTone: hasError ? 'err' : connected ? 'ok' : 'warn',
    connected,
    totalRows: `${fmt.formatCount(state.total_rows)} 条`,
    lastSync: state.last_sync_at ? fmt.relativeDateTime(state.last_sync_at, today.value) : '尚未同步',
    coverage: startText ? `${startText} → ${endText}` : '—',
    nextSync:
      state.last_sync_at && interval > 0 ? fmt.addMinutesTime(state.last_sync_at, interval) : '—',
    hint: [ago, interval > 0 ? `每 ${interval} 分钟增量去重` : '增量去重'].filter(Boolean).join(' · '),
    error: hasError ? state.last_error : '',
  }
})

function decorateTop(list) {
  const isCount = metric.value === 'count'
  const items = list || []
  const primaryOf = item => (isCount ? Number(item.plays) || 0 : Number(item.duration) || 0)
  const max = Math.max(...items.map(primaryOf), 1)
  return items.map((item, index) => {
    const posterId = String(item.poster_item_id ?? '').trim()
    const mediaType = item.item_type === 'episode' ? 'tv' : 'movie'
    const posterKey = posterId ? `${mediaType}:${posterId}` : ''
    const plays = Number(item.plays) || 0
    const duration = Number(item.duration) || 0
    return {
      key: `${item.item_id || item.title}-${index}`,
      title: item.title,
      initial: (item.title || '?').slice(0, 1),
      rank: index + 1,
      posterId,
      posterKey,
      poster: posterKey ? posters[posterKey] || '' : '',
      meta: isCount ? `估算 ${fmt.formatDuration(duration)}` : `${fmt.formatCount(plays)} 次`,
      right: isCount ? `${fmt.formatCount(plays)} 次` : fmt.formatDuration(duration),
      share: Math.max(8, Math.min(100, Math.round((primaryOf(item) / max) * 100))),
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

async function loadMeta(options = {}) {
  const { applyDefaults = true } = options
  loading.value = true
  try {
    const data = host.unwrap(await host.apiGet('meta'))
    meta.value = data
    if (applyDefaults) {
      period.value = data.default_period || 'month'
      date.value = data.today || fmt.formatDate(new Date())
    }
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
    await loadMeta({ applyDefaults: false })
    host.notify('success', '已刷新观影数据')
  } catch (error) {
    host.notify('warning', error?.message || '刷新失败')
  } finally {
    refreshing.value = false
  }
}

async function runSync() {
  if (syncing.value) return
  syncing.value = true
  try {
    const result = host.unwrap(await host.apiPost('sync'))
    if (result?.ok) {
      clearPosters()
      await loadMeta({ applyDefaults: false })
      host.notify('success', `同步完成，新增 ${result.inserted ?? 0} 条记录`)
    } else {
      host.notify('warning', result?.error || '同步失败')
    }
  } catch (error) {
    host.notify('warning', error?.message || '同步失败')
  } finally {
    syncing.value = false
  }
}

function shift(direction) {
  if (direction > 0 && atCurrent.value) return
  date.value = fmt.shiftDate(date.value, period.value, direction)
}

function onSegKeydown(event, kind) {
  const keys = ['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End']
  if (!keys.includes(event.key)) return
  const buttons = Array.from(event.currentTarget.querySelectorAll('button[data-value]'))
  if (!buttons.length) return
  event.preventDefault()
  const current = buttons.indexOf(document.activeElement)
  let nextIndex = current
  if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') {
    nextIndex = (current - 1 + buttons.length) % buttons.length
  } else if (event.key === 'ArrowRight' || event.key === 'ArrowDown') {
    nextIndex = (current + 1) % buttons.length
  } else if (event.key === 'Home') {
    nextIndex = 0
  } else if (event.key === 'End') {
    nextIndex = buttons.length - 1
  }
  const next = buttons[nextIndex]
  if (!next) return
  next.focus()
  const value = next.dataset.value
  if (kind === 'period' && value) period.value = value
  if (kind === 'metric' && value) metric.value = value
}

function showTip(text, x, y) {
  tip.text = text
  const width = Math.min(280, Math.max(72, text.length * 7.2 + 24))
  const half = width / 2
  const maxX = typeof window !== 'undefined' ? window.innerWidth : 1200
  tip.x = Math.max(half + 8, Math.min(maxX - half - 8, x))
  tip.y = Math.max(36, y)
  tip.show = true
}

function hideTip() {
  tip.show = false
}

function tipFromEvent(event, text) {
  showTip(text, event.clientX, event.clientY)
}

function tipFromFocus(event, text) {
  const rect = event.currentTarget.getBoundingClientRect()
  showTip(text, rect.left + rect.width / 2, rect.top)
}

watch([period, date, selectedUser], () => {
  if (!initialized) return
  if (meta.value?.enabled && dataSourceOk.value) loadReport()
})

onMounted(async () => {
  if (typeof window !== 'undefined') window.addEventListener('scroll', hideTip, { passive: true })
  await loadMeta()
  initialized = true
})

onBeforeUnmount(() => {
  postersAlive = false
  loadToken += 1
  clearPosters()
  if (typeof window !== 'undefined') window.removeEventListener('scroll', hideTip)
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
      <div class="wr-actions">
        <button
          v-if="showSettings"
          type="button"
          class="wr-icon-btn"
          title="设置"
          aria-label="设置"
          @click="emit('switch')"
        >
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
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
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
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
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M6 6l12 12M18 6L6 18" />
          </svg>
        </button>
      </div>
    </div>

    <div class="wr-toolbar">
      <div class="wr-seg" role="tablist" aria-label="时间维度" @keydown="onSegKeydown($event, 'period')">
        <button
          v-for="item in fmt.PERIOD_OPTIONS"
          :key="item.value"
          type="button"
          role="tab"
          :data-value="item.value"
          :aria-selected="period === item.value"
          :tabindex="period === item.value ? 0 : -1"
          :class="{ active: period === item.value }"
          @click="period = item.value"
        >
          {{ item.title }}
        </button>
      </div>
      <div class="wr-nav-date">
        <button type="button" aria-label="上一周期" title="上一周期" @click="shift(-1)">‹</button>
        <span>{{ rangeLabel || date }}</span>
        <button
          type="button"
          aria-label="下一周期"
          :title="atCurrent ? '已是当前周期' : '下一周期'"
          :disabled="atCurrent"
          @click="shift(1)"
        >
          ›
        </button>
      </div>
      <div class="wr-tb-spacer"></div>
      <div class="wr-seg wr-seg--sm" role="tablist" aria-label="统计指标" @keydown="onSegKeydown($event, 'metric')">
        <button
          type="button"
          role="tab"
          data-value="count"
          :aria-selected="metric === 'count'"
          :tabindex="metric === 'count' ? 0 : -1"
          :class="{ active: metric === 'count' }"
          @click="metric = 'count'"
        >
          次数
        </button>
        <button
          type="button"
          role="tab"
          data-value="duration"
          :aria-selected="metric === 'duration'"
          :tabindex="metric === 'duration' ? 0 : -1"
          :class="{ active: metric === 'duration' }"
          @click="metric = 'duration'"
        >
          时长
        </button>
      </div>
      <div v-if="isAdmin && users.length" class="wr-select-wrap">
        <select v-model="selectedUser" class="wr-select" aria-label="选择用户">
          <option value="all">全部用户</option>
          <option v-for="item in users" :key="item.id" :value="item.id">{{ item.name }}</option>
        </select>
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
      <div v-if="insight" class="wr-insight" role="note">
        <span class="wr-insight-icon" aria-hidden="true">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3z" />
            <path d="M19 16l.9 2.1L22 19l-2.1.9L19 22l-.9-2.1L16 19l2.1-.9L19 16z" />
          </svg>
        </span>
        <div>
          <span class="wr-insight-label">本期洞察</span>
          <template v-for="(part, index) in insight" :key="index">
            <b v-if="part.strong">{{ part.text }}</b>
            <template v-else>{{ part.text }}</template>
          </template>
        </div>
      </div>

      <section class="wr-kpis" aria-label="关键指标">
        <template v-if="kpis.length">
          <div v-for="item in kpis" :key="item.key" class="wr-kpi">
            <div class="wr-kpi-label">{{ item.label }}</div>
            <div class="wr-kpi-value">
              <strong>{{ item.value }}</strong>
              <em v-if="item.unit">{{ item.unit }}</em>
            </div>
            <div class="wr-kpi-foot">
              <template v-if="item.progress !== null">
                <span class="wr-kpi-progress" aria-hidden="true">
                  <i :style="{ width: `${item.progress}%` }"></i>
                </span>
                <span>{{ item.hint }}</span>
              </template>
              <template v-else>
                <span v-if="item.delta && item.delta.text" class="wr-delta" :class="`wr-delta--${item.delta.tone}`">
                  {{ item.delta.text }}
                </span>
                <span>{{ item.hint }}</span>
              </template>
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
              <h3>播放趋势</h3>
              <p>{{ trendSub }}</p>
            </div>
            <div v-if="trendModel" class="wr-legend">
              <span><i class="wr-dot" :style="{ background: 'var(--accent)' }"></i>{{ metric === 'count' ? '观看次数' : '估算时长' }}</span>
              <span v-if="trendModel.hasAvg"><i class="wr-line" aria-hidden="true"></i>均值 {{ trendModel.avgText }}</span>
            </div>
          </div>
          <div class="wr-chart">
            <svg
              v-if="trendModel"
              :viewBox="`0 0 ${trendModel.W} ${trendModel.H}`"
              role="img"
              :aria-label="`${rangeLabel}${metric === 'count' ? '观看次数趋势' : '估算时长趋势'}`"
            >
              <g v-for="line in trendModel.grid" :key="line.key">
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
                  fill-opacity="0.62"
                >
                  {{ line.label }}
                </text>
              </g>
              <g
                v-for="bar in trendModel.bars"
                :key="bar.key"
                class="wr-bar"
                tabindex="0"
                role="img"
                :aria-label="bar.tip"
                @mouseenter="tipFromEvent($event, bar.tip)"
                @mousemove="tipFromEvent($event, bar.tip)"
                @mouseleave="hideTip"
                @focus="tipFromFocus($event, bar.tip)"
                @blur="hideTip"
              >
                <rect
                  class="wr-bar-hl"
                  :x="bar.slotX"
                  :y="trendModel.padT"
                  :width="bar.slotW"
                  :height="trendModel.ih"
                  fill="var(--accent-soft)"
                />
                <path
                  class="wr-bar-fill"
                  :class="{ 'wr-bar-zero': bar.zero }"
                  :d="barPath(bar)"
                  :fill="bar.zero ? 'var(--zero-bar)' : 'var(--accent)'"
                  :fill-opacity="bar.zero ? 1 : 0.88"
                />
              </g>
              <line
                v-if="trendModel.hasAvg"
                :x1="trendModel.padL"
                :y1="trendModel.avgY"
                :x2="trendModel.W - 10"
                :y2="trendModel.avgY"
                stroke="var(--avg)"
                stroke-width="1.6"
                stroke-dasharray="4 5"
                opacity="0.95"
              />
              <text
                v-for="label in trendModel.xLabels"
                :key="label.key"
                :x="label.x"
                :y="trendModel.H - 9"
                text-anchor="middle"
                font-size="10.5"
                fill="currentColor"
                fill-opacity="0.62"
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
              <p>{{ metric === 'count' ? '按观看次数占比' : '按估算时长占比' }}</p>
            </div>
          </div>
          <div v-if="donutModel" class="wr-donut-wrap">
            <svg viewBox="0 0 160 160" role="img" aria-label="内容类型分布">
              <circle cx="80" cy="80" :r="donutModel.R" fill="none" stroke="currentColor" stroke-opacity="0.08" stroke-width="17" />
              <circle
                v-for="segment in donutModel.segments"
                :key="segment.key"
                cx="80"
                cy="80"
                :r="donutModel.R"
                fill="none"
                :stroke="segment.color"
                stroke-width="17"
                :stroke-dasharray="segment.dasharray"
                :stroke-dashoffset="segment.dashoffset"
                transform="rotate(-90 80 80)"
                stroke-linecap="round"
              />
              <text x="80" y="76" text-anchor="middle" font-size="21" font-weight="700" fill="currentColor">{{ donutModel.center.value }}</text>
              <text x="80" y="95" text-anchor="middle" font-size="10.5" fill="currentColor" fill-opacity="0.6">{{ donutModel.center.sub }}</text>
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
              <p>周几 × 小时，颜色越深越频繁</p>
            </div>
            <div class="wr-legend">
              <span>少</span>
              <span class="wr-heat-legend" aria-hidden="true">
                <i :style="{ background: 'var(--heat-zero)' }"></i>
                <i v-for="(opacityValue, index) in heatLegend" :key="index" :style="{ background: 'var(--accent)', opacity: opacityValue }"></i>
              </span>
              <span>多</span>
            </div>
          </div>
          <div class="wr-heat-scroll">
            <div class="wr-chart">
              <svg
                v-if="heatModel"
                :viewBox="`0 0 ${heatModel.W} ${heatModel.H}`"
                role="img"
                aria-label="观看时段热力图"
              >
                <text
                  v-for="label in heatModel.dayLabels"
                  :key="label.key"
                  :x="label.x"
                  :y="label.y"
                  text-anchor="end"
                  font-size="10.5"
                  fill="currentColor"
                  fill-opacity="0.62"
                >
                  {{ label.text }}
                </text>
                <rect
                  v-for="cell in heatModel.cells"
                  :key="cell.key"
                  class="wr-cell"
                  tabindex="0"
                  role="img"
                  :aria-label="cell.tip"
                  :x="cell.x"
                  :y="cell.y"
                  :width="cell.w"
                  :height="cell.h"
                  rx="4"
                  :fill="cell.fill"
                  :fill-opacity="cell.opacity"
                  @mouseenter="tipFromEvent($event, cell.tip)"
                  @mousemove="tipFromEvent($event, cell.tip)"
                  @mouseleave="hideTip"
                  @focus="tipFromFocus($event, cell.tip)"
                  @blur="hideTip"
                />
                <text
                  v-for="label in heatModel.hourLabels"
                  :key="label.key"
                  :x="label.x"
                  :y="label.y"
                  text-anchor="middle"
                  font-size="10.5"
                  fill="currentColor"
                  fill-opacity="0.62"
                >
                  {{ label.text }}
                </text>
              </svg>
              <div v-else class="wr-empty">暂无时段数据</div>
            </div>
          </div>
        </article>

        <article class="wr-card wr-span-4 wr-card--source">
          <div class="wr-card-head">
            <div>
              <h3>数据源状态</h3>
              <p>Trakt 公开历史 · 单账号只读</p>
            </div>
          </div>
          <template v-if="sourceModel">
            <div class="wr-src-head">
              <span class="wr-src-avatar" aria-hidden="true">{{ sourceModel.initial }}</span>
              <div class="wr-src-name">
                <b>{{ sourceModel.name }}</b>
                <span>Client ID 只读同步</span>
              </div>
              <span class="wr-status-pill" :class="`wr-status-pill--${sourceModel.statusTone}`">
                <i aria-hidden="true"></i>{{ sourceModel.statusText }}
              </span>
            </div>
            <div class="wr-src-stats">
              <div class="wr-stat">
                <span>已入库记录</span>
                <b>{{ sourceModel.totalRows }}</b>
              </div>
              <div class="wr-stat">
                <span>最近同步</span>
                <b>{{ sourceModel.lastSync }}</b>
              </div>
              <div class="wr-stat">
                <span>覆盖区间</span>
                <b>{{ sourceModel.coverage }}</b>
              </div>
              <div class="wr-stat">
                <span>下次同步</span>
                <b>{{ sourceModel.nextSync }}</b>
              </div>
            </div>
            <div class="wr-src-actions">
              <button type="button" class="wr-btn-line" :disabled="syncing" @click="runSync">
                <svg
                  width="14"
                  height="14"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="2"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                  :class="{ spin: syncing }"
                  aria-hidden="true"
                >
                  <path d="M21 12a9 9 0 1 1-2.6-6.4" />
                  <path d="M21 3v6h-6" />
                </svg>
                <span>{{ syncing ? '同步中…' : '立即同步' }}</span>
              </button>
              <span class="wr-src-hint">{{ sourceModel.error || sourceModel.hint }}</span>
            </div>
          </template>
          <div v-else class="wr-empty wr-empty--sm">尚未获取数据源状态</div>
        </article>

        <article class="wr-card wr-span-12 wr-card--top">
          <div class="wr-card-head">
            <div>
              <h3>本期 Top 榜单</h3>
              <p>{{ metric === 'count' ? '按观看次数排序 · 右侧为相对榜首的占比' : '按估算时长排序 · 右侧为相对榜首的占比' }}</p>
            </div>
          </div>
          <div class="wr-top-wrap">
            <div class="wr-top-col">
              <h4><i aria-hidden="true"></i>电影 <span>Top 5</span></h4>
              <div v-if="topMovies.length" class="wr-rank-list">
                <div
                  v-for="item in topMovies"
                  :key="item.key"
                  class="wr-rank-row"
                  :class="{ 'is-first': item.rank === 1 }"
                >
                  <span class="wr-rank-badge" :aria-label="`第 ${item.rank} 名`">{{ item.rank }}</span>
                  <span class="wr-poster" :class="{ 'wr-poster--lg': item.rank === 1 }" :style="posterStyle(item)">
                    <img
                      v-if="item.poster"
                      :src="item.poster"
                      :alt="item.title"
                      loading="lazy"
                      @error="onPosterError(item)"
                    />
                    <i v-else aria-hidden="true">{{ item.initial }}</i>
                  </span>
                  <span class="wr-rank-main">
                    <b class="wr-rank-title">{{ item.title }}</b>
                    <span class="wr-rank-meta">{{ item.meta }}</span>
                  </span>
                  <span class="wr-rank-side">
                    <b>{{ item.right }}</b>
                    <span class="wr-share" aria-hidden="true"><i :style="{ width: `${item.share}%` }"></i></span>
                  </span>
                </div>
              </div>
              <div v-else class="wr-empty wr-empty--sm">暂无电影榜单</div>
            </div>
            <div class="wr-top-col">
              <h4><i aria-hidden="true"></i>剧集 <span>Top 5</span></h4>
              <div v-if="topTvs.length" class="wr-rank-list">
                <div
                  v-for="item in topTvs"
                  :key="item.key"
                  class="wr-rank-row"
                  :class="{ 'is-first': item.rank === 1 }"
                >
                  <span class="wr-rank-badge" :aria-label="`第 ${item.rank} 名`">{{ item.rank }}</span>
                  <span class="wr-poster" :class="{ 'wr-poster--lg': item.rank === 1 }" :style="posterStyle(item)">
                    <img
                      v-if="item.poster"
                      :src="item.poster"
                      :alt="item.title"
                      loading="lazy"
                      @error="onPosterError(item)"
                    />
                    <i v-else aria-hidden="true">{{ item.initial }}</i>
                  </span>
                  <span class="wr-rank-main">
                    <b class="wr-rank-title">{{ item.title }}</b>
                    <span class="wr-rank-meta">{{ item.meta }}</span>
                  </span>
                  <span class="wr-rank-side">
                    <b>{{ item.right }}</b>
                    <span class="wr-share" aria-hidden="true"><i :style="{ width: `${item.share}%` }"></i></span>
                  </span>
                </div>
              </div>
              <div v-else class="wr-empty wr-empty--sm">暂无剧集榜单</div>
            </div>
          </div>
        </article>
      </section>

      <footer class="wr-foot">
        <span>Trakt 需要观看超过 80% 才记录一次；时长按标称片长估算，榜单与热度按观看次数排序。</span>
        <span>数据来自 Trakt 公开观看历史 · 单账号只读同步</span>
      </footer>
    </template>

    <div
      class="wr-tip"
      :class="{ 'is-show': tip.show }"
      :style="{ left: `${tip.x}px`, top: `${tip.y}px` }"
      role="status"
      aria-live="polite"
    >
      {{ tip.text }}
    </div>
  </div>
</template>

<style scoped>
.wr-shell {
  --accent: #ed1c24;
  --accent-fill: #c9141b;
  --accent-strong: #c9141b;
  --accent-soft: rgba(237, 28, 36, 0.09);
  --accent-glow: rgba(237, 28, 36, 0.28);
  --on-accent: #ffffff;
  --bg: #f4f6f8;
  --surface: #ffffff;
  --surface-2: #f2f5f8;
  --text: #10212b;
  --text-2: #4c5c69;
  --text-3: #5e6c79;
  --border: #e3e9ee;
  --border-strong: #d2dae1;
  --avg: #c77800;
  --series-3: #6c5ce7;
  --heat-zero: #eef2f5;
  --zero-bar: #dbe2e8;
  --ok: #0e8a63;
  --danger: #b42318;
  --warn: #b26a00;
  --tip-bg: #10212b;
  --tip-fg: #ffffff;
  --shadow: 0 1px 2px rgba(16, 33, 43, 0.04), 0 12px 30px -20px rgba(16, 33, 43, 0.28);
  --radius: 14px;
  position: relative;
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, 'PingFang SC', 'HarmonyOS Sans SC',
    'Microsoft YaHei', 'Segoe UI', Roboto, sans-serif;
  font-size: 14px;
  line-height: 1.5;
  background: var(--bg);
  border-radius: 16px;
  padding: 24px 26px 30px;
  -webkit-font-smoothing: antialiased;
}
/* 暗色 · 弹窗/独立页：自带实底，不依赖宿主底色 */
.wr-shell.wr-dark {
  --bg: #0b0d11;
  --surface: #14171c;
  --surface-2: #1a1f26;
  --text: #eef5f4;
  --text-2: rgba(238, 245, 244, 0.78);
  --text-3: rgba(238, 245, 244, 0.62);
  --border: rgba(255, 255, 255, 0.1);
  --border-strong: rgba(255, 255, 255, 0.18);
  --accent: #ff5a60;
  --accent-fill: #ff5a60;
  --accent-strong: #ff5a60;
  --accent-soft: rgba(237, 28, 36, 0.2);
  --accent-glow: rgba(255, 90, 96, 0.3);
  --on-accent: #24090b;
  --avg: #ffb84d;
  --series-3: #a79bff;
  --heat-zero: #1e242c;
  --zero-bar: #2b333d;
  --ok: #3ddc97;
  --danger: #ff8a80;
  --warn: #ffb84d;
  --tip-bg: #eef5f4;
  --tip-fg: #10212b;
  --shadow: 0 1px 2px rgba(0, 0, 0, 0.35), 0 12px 28px -22px rgba(0, 0, 0, 0.7);
}
.wr-shell *,
.wr-shell *::before,
.wr-shell *::after {
  box-sizing: border-box;
}
.wr-shell :focus-visible {
  outline: 2px solid var(--accent-strong);
  outline-offset: 2px;
}
/* 侧栏全页模式：铺满宿主内容区，去掉弹窗式的居中限宽；
   不铺自己的底色（透出宿主背景），卡片自带半透明表面 */
.wr-shell--sidebar {
  min-height: 100%;
  background: transparent;
  border-radius: 0;
  padding: 24px clamp(18px, 2.6vw, 40px) 44px;
}
/* 侧栏 + 暗色：透明玻璃。卡片用低透明度白色叠加，透出宿主玻璃背景 */
.wr-shell--sidebar.wr-dark {
  --bg: transparent;
  --surface: rgba(255, 255, 255, 0.055);
  --surface-2: rgba(255, 255, 255, 0.085);
  --heat-zero: rgba(255, 255, 255, 0.07);
  --zero-bar: rgba(255, 255, 255, 0.13);
  --shadow: none;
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
  gap: 14px;
  align-items: flex-end;
  justify-content: space-between;
  margin-bottom: 16px;
}
.wr-hero-title h1 {
  margin: 0;
  font-size: 26px;
  font-weight: 700;
  letter-spacing: -0.02em;
  line-height: 1.2;
}
.wr-hero-title p {
  margin: 6px 0 0;
  color: var(--text-2);
  font-size: 13px;
}
.wr-hero-title p b {
  color: var(--accent-strong);
  font-weight: 650;
}
.wr-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.wr-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-bottom: 14px;
}
.wr-seg {
  display: inline-flex;
  padding: 3px;
  gap: 2px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 11px;
  box-shadow: var(--shadow);
}
.wr-seg button {
  border: 0;
  background: transparent;
  color: var(--text-2);
  padding: 6px 13px;
  border-radius: 8px;
  cursor: pointer;
  font: inherit;
  font-weight: 600;
  font-size: 13px;
  line-height: 1.3;
  transition: background 0.16s ease, color 0.16s ease;
}
.wr-seg button:hover {
  color: var(--text);
}
.wr-seg button.active {
  background: var(--accent-fill);
  color: var(--on-accent);
  box-shadow: 0 2px 10px var(--accent-glow);
}
.wr-seg--sm button {
  padding: 6px 11px;
  font-size: 12.5px;
}
.wr-tb-spacer {
  flex: 1;
  min-width: 4px;
}

.wr-nav-date {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 11px;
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
.wr-nav-date button:hover:not(:disabled) {
  background: var(--surface-2);
  color: var(--text);
}
.wr-nav-date button:disabled {
  opacity: 0.32;
  cursor: not-allowed;
}
.wr-nav-date span {
  min-width: 136px;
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
  border-radius: 11px;
  padding: 8px 32px 8px 12px;
  font: inherit;
  font-size: 13px;
  font-weight: 600;
  box-shadow: var(--shadow);
  cursor: pointer;
}
.wr-select-wrap::after {
  content: '';
  position: absolute;
  right: 12px;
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
  border-radius: 10px;
  color: var(--text-2);
  cursor: pointer;
  box-shadow: var(--shadow);
  transition: color 0.16s ease, border-color 0.16s ease;
}
.wr-icon-btn:hover {
  color: var(--accent-strong);
  border-color: var(--border-strong);
}
.wr-icon-btn--close:hover {
  color: var(--danger);
  border-color: color-mix(in srgb, var(--danger) 45%, transparent);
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
  border-radius: 12px;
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
  border-color: color-mix(in srgb, var(--warn) 45%, transparent);
  background: color-mix(in srgb, var(--warn) 10%, var(--surface));
}
.wr-notice--err {
  border-color: color-mix(in srgb, var(--danger) 45%, transparent);
  background: color-mix(in srgb, var(--danger) 10%, var(--surface));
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

.wr-insight {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 10px 14px;
  margin-bottom: 14px;
  background-color: var(--surface);
  background-image: linear-gradient(90deg, var(--accent-soft), transparent 58%);
  border: 1px solid var(--border);
  border-radius: 12px;
  font-size: 13px;
  line-height: 1.55;
  color: var(--text);
}
.wr-insight-icon {
  width: 24px;
  height: 24px;
  border-radius: 8px;
  flex: none;
  margin-top: 1px;
  display: grid;
  place-items: center;
  background: var(--accent-soft);
  color: var(--accent-strong);
}
.wr-insight b {
  color: var(--accent-strong);
  font-weight: 650;
}
.wr-insight-label {
  color: var(--text-3);
  font-weight: 600;
  margin-right: 6px;
}

.wr-kpis {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 14px;
  margin-bottom: 16px;
}
.wr-kpi {
  position: relative;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 14px 16px 12px;
  box-shadow: var(--shadow);
  min-width: 0;
}
.wr-kpi-label {
  color: var(--text-2);
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.01em;
}
.wr-kpi-value {
  margin-top: 6px;
  display: flex;
  align-items: baseline;
  gap: 5px;
  min-width: 0;
}
.wr-kpi-value strong {
  font-size: 28px;
  font-weight: 700;
  letter-spacing: -0.025em;
  line-height: 1.15;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.wr-kpi-value em {
  font-style: normal;
  color: var(--text-2);
  font-size: 12.5px;
  font-weight: 500;
  white-space: nowrap;
}
.wr-kpi-foot {
  margin-top: 9px;
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 12px;
  color: var(--text-3);
  min-height: 22px;
  white-space: nowrap;
  overflow: hidden;
}
.wr-delta {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  font-weight: 650;
  font-size: 11.5px;
  padding: 1px 6px;
  border-radius: 6px;
  background: var(--surface-2);
  color: var(--text-2);
  font-variant-numeric: tabular-nums;
}
.wr-delta--up {
  background: var(--accent-soft);
  color: var(--accent-strong);
}
.wr-kpi-progress {
  flex: 1;
  max-width: 64px;
  height: 4px;
  border-radius: 99px;
  background: var(--surface-2);
  overflow: hidden;
}
.wr-kpi-progress i {
  display: block;
  height: 100%;
  border-radius: 99px;
  background: var(--accent-fill);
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
  font-size: 14px;
  font-weight: 650;
  letter-spacing: 0.005em;
}
.wr-card-head p {
  margin: 3px 0 0;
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
  width: 14px;
  height: 0;
  border-top: 2px dashed var(--avg);
  margin-right: 5px;
  vertical-align: middle;
}
.wr-heat-legend {
  display: inline-flex;
  align-items: center;
  gap: 3px;
}
.wr-heat-legend i {
  width: 9px;
  height: 9px;
  border-radius: 2px;
  display: inline-block;
  box-shadow: inset 0 0 0 1px var(--border);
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
.wr-chart svg text {
  font-family: inherit;
}
.wr-heat-scroll {
  overflow-x: auto;
}
.wr-heat-scroll .wr-chart {
  min-width: 600px;
}

.wr-bar,
.wr-cell {
  cursor: default;
  outline: none;
}
.wr-bar .wr-bar-hl {
  opacity: 0;
  transition: opacity 0.12s ease;
}
.wr-bar:hover .wr-bar-hl,
.wr-bar:focus-visible .wr-bar-hl {
  opacity: 1;
}
.wr-bar:hover .wr-bar-fill:not(.wr-bar-zero),
.wr-bar:focus-visible .wr-bar-fill:not(.wr-bar-zero) {
  fill: var(--accent-strong);
}
.wr-cell:hover,
.wr-cell:focus-visible {
  stroke: var(--accent-strong);
  stroke-width: 1.6;
}

.wr-donut-wrap {
  display: flex;
  align-items: center;
  gap: 14px;
}
.wr-donut-wrap svg {
  width: 148px;
  height: 148px;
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

.wr-src-head {
  display: flex;
  align-items: center;
  gap: 10px;
}
.wr-src-avatar {
  width: 36px;
  height: 36px;
  border-radius: 50%;
  flex: none;
  display: grid;
  place-items: center;
  background: linear-gradient(135deg, var(--accent), #ff8a5b);
  color: #ffffff;
  font-weight: 700;
  font-size: 14px;
}
.wr-dark .wr-src-avatar {
  color: #24090b;
}
.wr-src-name {
  min-width: 0;
}
.wr-src-name b {
  display: block;
  font-size: 13.5px;
  font-weight: 650;
  line-height: 1.3;
}
.wr-src-name span {
  display: block;
  font-size: 11.5px;
  color: var(--text-3);
  margin-top: 1px;
}
.wr-status-pill {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  flex: none;
  padding: 3px 8px;
  border-radius: 99px;
  font-size: 11.5px;
  font-weight: 650;
  color: var(--ok);
  background: color-mix(in srgb, var(--ok) 13%, transparent);
}
.wr-status-pill i {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}
.wr-status-pill--err {
  color: var(--danger);
  background: color-mix(in srgb, var(--danger) 13%, transparent);
}
.wr-status-pill--warn {
  color: var(--warn);
  background: color-mix(in srgb, var(--warn) 15%, transparent);
}
.wr-src-stats {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 9px;
  margin-top: 14px;
}
.wr-stat {
  background: var(--surface-2);
  border-radius: 10px;
  padding: 9px 11px;
  min-width: 0;
}
.wr-stat span {
  display: block;
  font-size: 11.5px;
  color: var(--text-3);
}
.wr-stat b {
  display: block;
  margin-top: 2px;
  font-size: 13px;
  font-weight: 650;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.wr-btn-line {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  height: 34px;
  padding: 0 13px;
  border-radius: 9px;
  background: transparent;
  border: 1px solid var(--border);
  color: var(--text);
  font: inherit;
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
  transition: border-color 0.16s ease, color 0.16s ease, background 0.16s ease;
}
.wr-btn-line:hover {
  border-color: var(--accent-strong);
  color: var(--accent-strong);
  background: var(--accent-soft);
}
.wr-btn-line:disabled {
  opacity: 0.55;
  cursor: not-allowed;
  pointer-events: none;
}
.wr-btn-line .spin {
  animation: wr-spin 0.6s linear infinite;
}
.wr-src-actions {
  margin-top: 12px;
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.wr-src-hint {
  font-size: 11.5px;
  color: var(--text-3);
  line-height: 1.5;
  word-break: break-word;
}

.wr-top-wrap {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 26px;
  margin-top: 2px;
}
.wr-top-col h4 {
  margin: 0 0 8px;
  font-size: 12.5px;
  font-weight: 650;
  color: var(--text-2);
  display: flex;
  align-items: center;
  gap: 6px;
}
.wr-top-col h4 i {
  width: 3px;
  height: 12px;
  border-radius: 2px;
  background: var(--accent);
  display: inline-block;
}
.wr-top-col h4 span {
  color: var(--text-3);
  font-weight: 550;
}
.wr-rank-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.wr-rank-row {
  display: grid;
  grid-template-columns: 24px 42px minmax(0, 1fr) 96px;
  align-items: center;
  gap: 10px;
  padding: 6px 8px;
  border-radius: 12px;
  transition: background 0.16s ease;
}
.wr-rank-row:hover {
  background: var(--surface-2);
}
.wr-rank-row.is-first {
  grid-template-columns: 26px 58px minmax(0, 1fr) 104px;
  padding: 10px 10px;
  margin-bottom: 4px;
  background: var(--surface-2);
  border: 1px solid var(--border);
}
.wr-rank-badge {
  width: 24px;
  height: 24px;
  border-radius: 8px;
  display: grid;
  place-items: center;
  font-size: 12.5px;
  font-weight: 700;
  color: var(--text-3);
  font-variant-numeric: tabular-nums;
}
.is-first .wr-rank-badge {
  background: var(--accent-fill);
  color: var(--on-accent);
}
.wr-poster {
  width: 42px;
  height: 63px;
  border-radius: 8px;
  position: relative;
  overflow: hidden;
  display: grid;
  place-items: center;
  box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.14), 0 6px 14px -8px rgba(0, 0, 0, 0.45);
}
.wr-poster::after {
  content: '';
  position: absolute;
  inset: 0;
  background: linear-gradient(160deg, rgba(255, 255, 255, 0.18), transparent 46%);
  pointer-events: none;
}
.wr-poster i {
  font-style: normal;
  color: rgba(255, 255, 255, 0.92);
  font-size: 17px;
  font-weight: 800;
  letter-spacing: 0.02em;
  line-height: 1;
}
.wr-poster--lg {
  width: 58px;
  height: 87px;
  border-radius: 10px;
}
.wr-poster--lg i {
  font-size: 23px;
}
.wr-poster img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.wr-rank-main {
  min-width: 0;
}
.wr-rank-title {
  display: block;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text);
  line-height: 1.35;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.is-first .wr-rank-title {
  font-size: 15px;
}
.wr-rank-meta {
  display: block;
  margin-top: 2px;
  font-size: 12px;
  color: var(--text-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  font-variant-numeric: tabular-nums;
}
.wr-rank-side {
  text-align: right;
  min-width: 0;
}
.wr-rank-side b {
  display: block;
  font-size: 13.5px;
  font-weight: 650;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.is-first .wr-rank-side b {
  font-size: 14.5px;
}
.wr-share {
  display: block;
  margin: 5px 0 0 auto;
  width: 62px;
  height: 4px;
  border-radius: 99px;
  background: var(--border);
  overflow: hidden;
}
.wr-share i {
  display: block;
  height: 100%;
  border-radius: 99px;
  background: var(--accent-fill);
}

.wr-foot {
  margin-top: 16px;
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 8px;
  font-size: 11.5px;
  color: var(--text-3);
  line-height: 1.6;
}

.wr-tip {
  position: fixed;
  z-index: 100;
  left: 0;
  top: 0;
  pointer-events: none;
  padding: 6px 9px;
  border-radius: 8px;
  font-size: 12px;
  font-weight: 600;
  white-space: nowrap;
  background: var(--tip-bg);
  color: var(--tip-fg);
  box-shadow: 0 8px 22px -8px rgba(0, 0, 0, 0.45);
  opacity: 0;
  transform: translate(-50%, calc(-100% - 10px));
  transition: opacity 0.12s ease, transform 0.12s ease;
  font-variant-numeric: tabular-nums;
}
.wr-tip.is-show {
  opacity: 1;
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
  .wr-span-4,
  .wr-span-8 {
    grid-column: span 12;
  }
}
@media (max-width: 960px) {
  .wr-top-wrap {
    grid-template-columns: 1fr;
    gap: 18px;
  }
  .wr-card--types .wr-donut-wrap {
    justify-content: flex-start;
  }
}
@media (max-width: 720px) {
  .wr-shell {
    padding: 16px 14px 24px;
  }
  .wr-shell--sidebar {
    padding: 14px 12px 32px;
  }
  .wr-kpis {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 10px;
  }
  .wr-kpis > .wr-kpi:last-child {
    grid-column: span 2;
  }
  .wr-kpi-value strong {
    font-size: 24px;
  }
  .wr-hero-title h1 {
    font-size: 22px;
  }
  .wr-nav-date span {
    min-width: 110px;
  }
  .wr-card {
    padding: 14px 14px 12px;
  }
  .wr-rank-row.is-first {
    grid-template-columns: 26px 50px minmax(0, 1fr) 92px;
  }
  .wr-rank-row {
    grid-template-columns: 22px 38px minmax(0, 1fr) 88px;
    gap: 8px;
  }
  .wr-poster {
    width: 38px;
    height: 57px;
  }
  .wr-poster--lg {
    width: 50px;
    height: 75px;
  }
}
@media (max-width: 520px) {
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
    margin-bottom: 18px;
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
  .wr-shell--sidebar .wr-card--source {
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
  .wr-shell--sidebar .wr-card--top .wr-top-wrap {
    grid-template-columns: 1fr;
    gap: 16px;
  }
  .wr-shell--sidebar .wr-card--heat .wr-chart {
    display: flex;
    align-items: center;
  }
}
</style>
