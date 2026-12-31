export const ACCENT = '#ED1C24'
export const SERIES_COLORS = ['var(--accent)', 'var(--avg)', 'var(--series-3)', '#4FA8FF', '#D94F7D']
export const HEAT_OPACITY = [0.22, 0.42, 0.64, 0.88]

export const PERIOD_OPTIONS = [
  { title: '日', value: 'day' },
  { title: '周', value: 'week' },
  { title: '月', value: 'month' },
  { title: '年', value: 'year' },
]

const WEEKDAY_NAMES = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']

/** 把秒数格式化为可读时长（用于提示与辅助说明）。 */
export function formatDuration(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0))
  if (total < 60) return `${total} 秒`
  const minutes = Math.round(total / 60)
  if (minutes < 60) return `${minutes} 分钟`
  const hours = Math.floor(minutes / 60)
  const rest = minutes % 60
  return rest > 0 ? `${hours} 小时 ${rest} 分钟` : `${hours} 小时`
}

/** 把秒数拆成 KPI 大数字与单位。 */
export function splitDuration(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0))
  if (total < 3600) return { value: String(Math.round(total / 60)), unit: '分钟' }
  const hours = total / 3600
  if (hours < 10) return { value: hours.toFixed(1), unit: '小时' }
  return { value: Math.round(hours).toLocaleString('zh-CN'), unit: '小时' }
}

/** 把秒数压缩为紧凑中文时长（如 9.8 小时 / 96 小时 / 45 分钟）。 */
export function compactDuration(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0))
  if (total < 60) return `${total} 秒`
  if (total < 3600) return `${Math.round(total / 60)} 分钟`
  const hours = total / 3600
  if (hours >= 10) return `${Math.round(hours)} 小时`
  return `${hours.toFixed(1).replace(/\.0$/, '')} 小时`
}

/** 格式化整数计数。 */
export function formatCount(value) {
  return Math.round(Number(value) || 0).toLocaleString('zh-CN')
}

/** 计算相对上一周期的变化文案与方向；涨跌用中性箭头表达，不绑定语义色。 */
export function deltaOf(current, previous) {
  const cur = Number(current) || 0
  const prev = Number(previous) || 0
  if (prev <= 0) return { text: '', tone: 'flat', pct: 0 }
  const pct = Math.round(((cur - prev) / prev) * 100)
  if (pct === 0) return { text: '持平', tone: 'flat', pct: 0 }
  return {
    text: `${pct > 0 ? '↑' : '↓'} ${Math.abs(pct)}%`,
    tone: pct > 0 ? 'up' : 'flat',
    pct,
  }
}

/** 把 YYYY-MM-DD 解析为本地日期。 */
export function parseDate(text) {
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(text || ''))
  if (!match) return new Date()
  return new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]))
}

/** 把 YYYY-MM-DD HH:MM:SS 解析为本地时间。 */
export function parseDateTime(text) {
  const match = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?/.exec(String(text || ''))
  if (!match) return null
  return new Date(
    Number(match[1]),
    Number(match[2]) - 1,
    Number(match[3]),
    Number(match[4]),
    Number(match[5]),
    Number(match[6] || 0),
  )
}

/** 把本地日期格式化为 YYYY-MM-DD。 */
export function formatDate(date) {
  const year = date.getFullYear()
  const month = String(date.getMonth() + 1).padStart(2, '0')
  const day = String(date.getDate()).padStart(2, '0')
  return `${year}-${month}-${day}`
}

/** 按周期前后翻页（日±1天、周±7天、月±1月、年±1年）。 */
export function shiftDate(dateText, period, direction) {
  const base = parseDate(dateText)
  if (period === 'week') {
    base.setDate(base.getDate() + direction * 7)
  } else if (period === 'month') {
    const day = base.getDate()
    base.setDate(1)
    base.setMonth(base.getMonth() + direction)
    const lastDay = new Date(base.getFullYear(), base.getMonth() + 1, 0).getDate()
    base.setDate(Math.min(day, lastDay))
  } else if (period === 'year') {
    base.setFullYear(base.getFullYear() + direction)
  } else {
    base.setDate(base.getDate() + direction)
  }
  return formatDate(base)
}

/** 返回某日期所在周期的起始日期（周按周一起算）。 */
function periodStart(dateText, period) {
  const base = parseDate(dateText)
  base.setHours(0, 0, 0, 0)
  if (period === 'week') {
    const offset = (base.getDay() + 6) % 7
    base.setDate(base.getDate() - offset)
  } else if (period === 'month') {
    base.setDate(1)
  } else if (period === 'year') {
    base.setMonth(0, 1)
  }
  return base
}

/** 判断该周期是否已到当前周期（用于禁用「下一周期」按钮）。 */
export function isCurrentPeriod(dateText, period, todayText = formatDate(new Date())) {
  return periodStart(dateText, period).getTime() >= periodStart(todayText, period).getTime()
}

/** 计算趋势图 Y 轴刻度：返回步长与顶值，可约束为整数刻度。 */
export function niceScale(maxValue, ticks = 4, integer = false) {
  const raw = Math.max(Number(maxValue) || 0, 1e-6) / ticks
  const magnitude = Math.pow(10, Math.floor(Math.log10(raw)))
  const normalized = raw / magnitude
  const candidate = [1, 2, 2.5, 4, 5, 10].find(item => item >= normalized - 1e-9) || 10
  let step = candidate * magnitude
  if (integer && step < 1) step = 1
  return { step, top: step * ticks }
}

/** 计算一组数值的整数百分比，并按最大余数法保证总和为 100。 */
export function percentages(values) {
  const list = (values || []).map(value => Math.max(0, Number(value) || 0))
  const total = list.reduce((sum, value) => sum + value, 0)
  if (total <= 0) return list.map(() => 0)
  const raw = list.map(value => (value / total) * 100)
  const floors = raw.map(value => Math.floor(value))
  let rest = 100 - floors.reduce((sum, value) => sum + value, 0)
  const order = raw
    .map((value, index) => ({ index, frac: value - floors[index] }))
    .sort((a, b) => b.frac - a.frac)
  const result = [...floors]
  for (let i = 0; i < order.length && rest > 0; i += 1, rest -= 1) {
    result[order[i].index] += 1
  }
  return result
}

/** 计算热力图单元格分箱：零值返回 -1，非零按相对最大值分 4 档（0~3）。 */
export function heatBin(value, max) {
  if (!value || !max) return -1
  const ratio = value / max
  if (ratio <= 0.25) return 0
  if (ratio <= 0.5) return 1
  if (ratio <= 0.75) return 2
  return 3
}

/** 把同步时间格式化为「今天 11:42 / 昨天 22:10 / 12 月 30 日 22:10」。 */
export function relativeDateTime(text, todayText = formatDate(new Date())) {
  const dt = parseDateTime(text)
  if (!dt) return ''
  const hhmm = `${String(dt.getHours()).padStart(2, '0')}:${String(dt.getMinutes()).padStart(2, '0')}`
  const dayText = formatDate(dt)
  if (dayText === todayText) return `今天 ${hhmm}`
  const today = parseDate(todayText)
  const yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1)
  if (dayText === formatDate(yesterday)) return `昨天 ${hhmm}`
  if (dt.getFullYear() === today.getFullYear()) {
    return `${dt.getMonth() + 1} 月 ${dt.getDate()} 日 ${hhmm}`
  }
  return `${dayText} ${hhmm}`
}

/** 计算距今天数/小时数，输出「2 小时前更新」之类文案。 */
export function agoText(text, now = new Date()) {
  const dt = parseDateTime(text)
  if (!dt) return ''
  const diff = Math.max(0, now.getTime() - dt.getTime())
  const minutes = Math.floor(diff / 60000)
  if (minutes < 1) return '刚刚更新'
  if (minutes < 60) return `${minutes} 分钟前更新`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours} 小时前更新`
  const days = Math.floor(hours / 24)
  return `${days} 天前更新`
}

/** 在同步时间上加若干分钟，返回 HH:MM。 */
export function addMinutesTime(text, minutes) {
  const dt = parseDateTime(text)
  const span = Number(minutes)
  if (!dt || !Number.isFinite(span) || span <= 0) return ''
  const next = new Date(dt.getTime() + span * 60000)
  return `${String(next.getHours()).padStart(2, '0')}:${String(next.getMinutes()).padStart(2, '0')}`
}

/** 返回热力图周几名称。 */
export function weekdayName(index) {
  return WEEKDAY_NAMES[index] || ''
}
