export const SERIES_COLORS = ['#00C8C8', '#FFB020', '#7C6CFF', '#FF6B9A', '#4FA8FF']
export const ACCENT = '#00C8C8'

export const PERIOD_OPTIONS = [
  { title: '日', value: 'day' },
  { title: '周', value: 'week' },
  { title: '月', value: 'month' },
  { title: '年', value: 'year' },
]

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

/** 把秒数压缩为紧凑时长（如 74.2h / 486h / 45m），用于环形图中心与排行。 */
export function compactDuration(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0))
  if (total < 3600) return `${Math.round(total / 60)}m`
  const hours = total / 3600
  return hours >= 10 ? `${Math.round(hours)}h` : `${hours.toFixed(1)}h`
}

/** 格式化整数计数。 */
export function formatCount(value) {
  return Math.round(Number(value) || 0).toLocaleString('zh-CN')
}

/** 计算相对上一周期的变化文案与色调。 */
export function deltaOf(current, previous) {
  const cur = Number(current) || 0
  const prev = Number(previous) || 0
  if (prev <= 0) return { text: '', tone: 'flat' }
  const pct = Math.round(((cur - prev) / prev) * 100)
  if (pct === 0) return { text: '持平', tone: 'flat' }
  return { text: `${pct > 0 ? '+' : ''}${pct}%`, tone: pct > 0 ? 'up' : 'down' }
}

/** 把 YYYY-MM-DD 解析为本地日期。 */
export function parseDate(text) {
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(text || ''))
  if (!match) return new Date()
  return new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]))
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

/** 计算趋势图 Y 轴缩放：返回数值转换函数与单位。 */
export function trendScale(values, metric) {
  const max = Math.max(...(values || [0]), 0)
  if (metric === 'count') {
    return {
      divisor: 1,
      unit: '次',
      format: value => `${Math.round(value)} 次`,
      axis: value => String(Math.round(value)),
    }
  }
  if (max >= 7200) {
    return {
      divisor: 3600,
      unit: '小时',
      format: value => formatDuration(value),
      axis: value => `${(value / 3600).toFixed(max >= 36000 ? 0 : 1)}`,
    }
  }
  return {
    divisor: 60,
    unit: '分钟',
    format: value => formatDuration(value),
    axis: value => String(Math.round(value / 60)),
  }
}

/** 计算热力图颜色透明度（0.06 ~ 1.0）。 */
export function heatOpacity(value, max) {
  if (!value || !max) return 0.06
  return Math.min(1, 0.06 + (value / max) * 0.94)
}
