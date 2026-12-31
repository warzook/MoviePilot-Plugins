<script setup>
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { usePluginHost } from './utils/host'

const props = defineProps({
  initialConfig: { type: Object, default: () => ({}) },
  api: { type: Object, default: null },
  hostSdk: { type: Object, default: null },
  nativeHost: { type: Object, default: null },
  pluginId: { type: String, default: '' },
  sourcePluginId: { type: String, default: '' },
})

const emit = defineEmits(['save', 'close', 'switch', 'layout'])

const host = usePluginHost(props)
const ACCENT = '#00C8C8'

const DEFAULTS = {
  enabled: false,
  mediaservers: [],
  default_period: 'month',
  week_start: 1,
  cache_ttl: 300,
  min_duration: 0,
  user_mapping: '',
  black_library: '',
  show_sidebar_nav: true,
  show_dashboard: true,
  push_enabled: false,
  push_periods: ['week'],
  push_hour: 9,
  push_image: true,
  push_compact: false,
}

const PERIODS = [
  { title: '日', value: 'day' },
  { title: '周', value: 'week' },
  { title: '月', value: 'month' },
  { title: '年', value: 'year' },
]

const PUSH_PERIODS = [
  { title: '日报', value: 'day' },
  { title: '周报', value: 'week' },
  { title: '月报', value: 'month' },
  { title: '年报', value: 'year' },
]

const HOUR_OPTIONS = Array.from({ length: 24 }, (_, hour) => ({
  title: `${String(hour).padStart(2, '0')}:00`,
  value: hour,
}))

const WEEK_DAYS = [
  { title: '周一', value: 1 },
  { title: '周二', value: 2 },
  { title: '周三', value: 3 },
  { title: '周四', value: 4 },
  { title: '周五', value: 5 },
  { title: '周六', value: 6 },
  { title: '周日', value: 7 },
]

const draft = reactive({ ...DEFAULTS, mediaservers: [], push_periods: ['week'] })
const availableServers = ref([])
const availableLibraries = ref([])
const metaLoading = ref(false)
const metaError = ref('')
const testing = ref(false)

function normalizeNames(value) {
  const raw = Array.isArray(value) ? value : String(value || '').split(/[,，]/)
  const names = []
  for (const item of raw) {
    const name = String(item || '').trim()
    if (name && !names.includes(name)) names.push(name)
  }
  return names
}

function normalizePeriods(value) {
  const raw = Array.isArray(value) ? value : String(value || '').split(/[,，]/)
  const selected = raw.map(item => String(item || '').trim().toLowerCase())
  return ['day', 'week', 'month', 'year'].filter(item => selected.includes(item))
}

function hydrate(config) {
  const merged = { ...DEFAULTS, ...(config || {}) }
  draft.enabled = Boolean(merged.enabled)
  draft.mediaservers = normalizeNames(merged.mediaservers)
  draft.default_period = PERIODS.some(item => item.value === merged.default_period)
    ? merged.default_period
    : DEFAULTS.default_period
  const weekStart = Number(merged.week_start)
  draft.week_start = weekStart >= 1 && weekStart <= 7 ? Math.trunc(weekStart) : 1
  draft.cache_ttl = merged.cache_ttl ?? DEFAULTS.cache_ttl
  const hasMinDuration =
    merged.min_duration !== '' && merged.min_duration !== null && merged.min_duration !== undefined
  const minDuration = Number(merged.min_duration)
  draft.min_duration =
    hasMinDuration && Number.isFinite(minDuration) && minDuration >= 0 && minDuration <= 3600
      ? Math.trunc(minDuration)
      : 0
  draft.user_mapping = String(merged.user_mapping ?? '')
  draft.black_library = String(merged.black_library ?? '')
  draft.show_sidebar_nav = merged.show_sidebar_nav !== false
  draft.show_dashboard = merged.show_dashboard !== false
  draft.push_enabled = Boolean(merged.push_enabled)
  draft.push_periods = normalizePeriods(merged.push_periods)
  const pushHour = Number(merged.push_hour)
  draft.push_hour = Number.isFinite(pushHour) && pushHour >= 0 && pushHour <= 23 ? Math.trunc(pushHour) : 9
  draft.push_image = merged.push_image !== false
  draft.push_compact = merged.push_compact === true
}

hydrate(props.initialConfig)
watch(
  () => props.initialConfig,
  next => hydrate(next),
  { deep: true },
)

const serverOptions = computed(() => {
  const names = [...availableServers.value]
  for (const name of draft.mediaservers) {
    if (!names.includes(name)) names.push(name)
  }
  return names
})

function toggleServer(name) {
  const index = draft.mediaservers.indexOf(name)
  if (index >= 0) draft.mediaservers.splice(index, 1)
  else draft.mediaservers.push(name)
}

const blackLibraries = computed(() => normalizeNames(draft.black_library))

const libraryOptions = computed(() => {
  const names = [...availableLibraries.value]
  for (const name of blackLibraries.value) {
    if (!names.includes(name)) names.push(name)
  }
  return names
})

function toggleLibrary(name) {
  const list = [...blackLibraries.value]
  const index = list.indexOf(name)
  if (index >= 0) list.splice(index, 1)
  else list.push(name)
  draft.black_library = list.join(', ')
}

function togglePushPeriod(period) {
  const list = [...draft.push_periods]
  const index = list.indexOf(period)
  if (index >= 0) list.splice(index, 1)
  else list.push(period)
  draft.push_periods = ['day', 'week', 'month', 'year'].filter(item => list.includes(item))
}

const weekDayName = computed(() => {
  return WEEK_DAYS.find(item => item.value === draft.week_start)?.title || '周一'
})

async function sendTestPush() {
  if (testing.value) return
  testing.value = true
  try {
    const period = draft.push_periods[0] || 'week'
    const result = host.unwrap(await host.apiPost('push/test', { period }))
    if (result?.sent) {
      host.notify('success', `测试推送已发送（${result.viewer} · ${result.range}）`)
    } else {
      host.notify('warning', result?.error || '测试推送未发送')
    }
  } catch (error) {
    host.notify('warning', error?.message || '测试推送失败')
  } finally {
    testing.value = false
  }
}

const cacheTtlValue = computed(() => {
  if (draft.cache_ttl === '' || draft.cache_ttl === null || draft.cache_ttl === undefined) return NaN
  const num = Number(draft.cache_ttl)
  return Number.isFinite(num) ? Math.trunc(num) : NaN
})

const cacheTtlError = computed(() => {
  const value = cacheTtlValue.value
  if (!Number.isFinite(value) || value < 30 || value > 3600) return '请输入 30~3600 的整数'
  return ''
})

const minDurationValue = computed(() => {
  if (draft.min_duration === '' || draft.min_duration === null || draft.min_duration === undefined) return NaN
  const num = Number(draft.min_duration)
  return Number.isFinite(num) ? Math.trunc(num) : NaN
})

const minDurationError = computed(() => {
  const value = minDurationValue.value
  if (!Number.isFinite(value) || value < 0 || value > 3600) return '请输入 0~3600 的整数'
  return ''
})

const mappingCount = computed(() => {
  return String(draft.user_mapping || '')
    .split(/\r?\n/)
    .map(line => line.trim())
    .filter(line => line && !line.startsWith('#')).length
})

const mappingHint = computed(() => {
  if (!mappingCount.value) return '未配置映射时按 MP 用户名与媒体服务器用户名一致匹配'
  return `已识别 ${mappingCount.value} 条用户映射`
})

async function loadServers() {
  metaLoading.value = true
  metaError.value = ''
  try {
    const meta = host.unwrap(await host.apiGet('meta'))
    availableServers.value = (meta?.servers || []).map(item => item.name).filter(Boolean)
    availableLibraries.value = (meta?.libraries || []).map(item => String(item || '').trim()).filter(Boolean)
  } catch (error) {
    metaError.value = error?.message || '读取媒体服务器列表失败'
  } finally {
    metaLoading.value = false
  }
}

function handleSave() {
  if (cacheTtlError.value) {
    host.notify('warning', '请先修正缓存时长的填写')
    return
  }
  if (minDurationError.value) {
    host.notify('warning', '请先修正最短播放时长的填写')
    return
  }
  if (draft.push_enabled && !draft.push_periods.length) {
    host.notify('warning', '启用推送时请至少选择一个推送周期')
    return
  }
  const ttl = Math.min(3600, Math.max(30, cacheTtlValue.value))
  const minDuration = Math.min(3600, Math.max(0, minDurationValue.value))
  const complete = {
    ...(props.initialConfig || {}),
    enabled: Boolean(draft.enabled),
    mediaservers: normalizeNames(draft.mediaservers),
    default_period: draft.default_period,
    week_start: draft.week_start,
    cache_ttl: ttl,
    min_duration: minDuration,
    user_mapping: String(draft.user_mapping || '').trim(),
    black_library: blackLibraries.value.join(', '),
    show_sidebar_nav: Boolean(draft.show_sidebar_nav),
    show_dashboard: Boolean(draft.show_dashboard),
    push_enabled: Boolean(draft.push_enabled),
    push_periods: [...draft.push_periods],
    push_hour: Number.isFinite(Number(draft.push_hour)) ? Math.trunc(Number(draft.push_hour)) : 9,
    push_image: Boolean(draft.push_image),
    push_compact: Boolean(draft.push_compact),
  }
  emit('save', complete)
}

onMounted(() => {
  emit('layout', { maxWidth: '56rem' })
  loadServers()
})
</script>

<template>
  <div class="wr-config" :class="{ 'wr-dark': host.isDark.value }">
    <header class="wr-topbar" data-native-dialog-header>
      <div class="wr-brand">
        <div class="wr-brand-icon" aria-hidden="true">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
            <path d="M4 20V10" />
            <path d="M10 20V4" />
            <path d="M16 20v-7" />
            <path d="M22 20H2" />
          </svg>
        </div>
        <div class="wr-brand-text">
          <h1 class="wr-brand-title">观影报告 · 设置</h1>
          <div class="wr-brand-sub">按日 / 周 / 月 / 年与用户维度展示 Emby / Jellyfin 观影统计</div>
        </div>
      </div>
      <div class="wr-topbar-actions">
        <button type="button" class="wr-btn wr-btn--line" @click="emit('switch')">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M3 3v18h18" />
            <path d="M7 14l4-4 3 3 5-6" />
          </svg>
          <span>查看报告</span>
        </button>
        <button
          type="button"
          class="wr-btn wr-btn--line wr-btn--icon"
          aria-label="关闭"
          title="关闭"
          @click="emit('close')"
        >
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M6 6l12 12M18 6L6 18" />
          </svg>
        </button>
      </div>
    </header>

    <div class="wr-form">
      <!-- 运行控制 -->
      <section class="wr-card">
        <div class="wr-section-head">
          <h2 class="wr-section-title">运行控制</h2>
          <p class="wr-section-desc">启用插件并选择数据来源与默认统计维度</p>
        </div>
        <div class="wr-options">
          <div class="wr-option">
            <div class="wr-option-text">
              <div class="wr-option-label">启用插件</div>
              <div class="wr-option-hint">关闭后侧栏入口隐藏，报告页提示未启用</div>
            </div>
            <VSwitch v-model="draft.enabled" :color="ACCENT" hide-details density="compact" />
          </div>
          <div class="wr-option">
            <div class="wr-option-text">
              <div class="wr-option-label">显示侧栏入口</div>
              <div class="wr-option-hint">在 MoviePilot 主界面侧栏「发现」分组注册观影报告全页入口</div>
            </div>
            <VSwitch v-model="draft.show_sidebar_nav" :color="ACCENT" hide-details density="compact" />
          </div>
          <div class="wr-option">
            <div class="wr-option-text">
              <div class="wr-option-label">显示首页小组件</div>
              <div class="wr-option-hint">在 MoviePilot 首页仪表板添加「观影报告 · 概览」小组件（默认周期概览与 Top 3 海报）</div>
            </div>
            <VSwitch v-model="draft.show_dashboard" :color="ACCENT" hide-details density="compact" />
          </div>
        </div>
      </section>

      <!-- 数据源 -->
      <section class="wr-card">
        <div class="wr-section-head">
          <h2 class="wr-section-title">数据源</h2>
          <p class="wr-section-desc">数据来自 Emby / Jellyfin 的 Playback Report 自定义 SQL 接口</p>
        </div>
        <div class="wr-field">
          <label class="wr-field-label">媒体服务器</label>
          <div v-if="metaLoading" class="wr-server-hint">正在读取已配置的媒体服务器…</div>
          <template v-else>
            <div v-if="serverOptions.length" class="wr-server-list">
              <button
                v-for="name in serverOptions"
                :key="name"
                type="button"
                class="wr-server-chip"
                :class="{ active: draft.mediaservers.includes(name) }"
                :aria-pressed="draft.mediaservers.includes(name)"
                @click="toggleServer(name)"
              >
                <span class="wr-server-dot" aria-hidden="true"></span>
                <span>{{ name }}</span>
              </button>
            </div>
            <VTextField
              v-else
              :model-value="draft.mediaservers.join(', ')"
              placeholder="留空使用第一个可用的 Emby / Jellyfin 服务器"
              variant="outlined"
              density="comfortable"
              hide-details
              :color="ACCENT"
              @update:model-value="value => (draft.mediaservers = normalizeNames(value))"
            />
            <div class="wr-field-hint" :class="{ 'wr-field-hint--warn': metaError }">
              <template v-if="metaError">{{ metaError }}，可留空使用第一个可用服务器</template>
              <template v-else>可多选；留空时自动使用第一个已配置的 Emby / Jellyfin 服务器</template>
            </div>
          </template>
        </div>
        <div class="wr-form-grid">
          <div class="wr-field">
            <label class="wr-field-label" for="wr-default-period">默认维度</label>
            <VSelect
              id="wr-default-period"
              v-model="draft.default_period"
              :items="PERIODS"
              item-title="title"
              item-value="value"
              variant="outlined"
              density="comfortable"
              hide-details
              :color="ACCENT"
            />
            <div class="wr-field-hint">打开报告页时默认选中的时间粒度</div>
          </div>
          <div class="wr-field">
            <label class="wr-field-label" for="wr-week-start">每周起始日</label>
            <VSelect
              id="wr-week-start"
              v-model="draft.week_start"
              :items="WEEK_DAYS"
              item-title="title"
              item-value="value"
              variant="outlined"
              density="comfortable"
              hide-details
              :color="ACCENT"
            />
            <div class="wr-field-hint">影响「周」维度的起止日期与热力统计</div>
          </div>
          <div class="wr-field">
            <label class="wr-field-label" for="wr-cache-ttl">缓存时长</label>
            <VTextField
              id="wr-cache-ttl"
              v-model="draft.cache_ttl"
              type="number"
              min="30"
              max="3600"
              step="1"
              suffix="秒"
              variant="outlined"
              density="comfortable"
              hide-details
              :color="ACCENT"
              :error-messages="cacheTtlError ? [cacheTtlError] : []"
            />
            <div class="wr-field-hint">范围 30~3600 秒，同一查询结果在缓存期内直接复用</div>
          </div>
          <div class="wr-field">
            <label class="wr-field-label" for="wr-min-duration">最短播放时长</label>
            <VTextField
              id="wr-min-duration"
              v-model="draft.min_duration"
              type="number"
              min="0"
              max="3600"
              step="1"
              suffix="秒"
              variant="outlined"
              density="comfortable"
              hide-details
              :color="ACCENT"
              :error-messages="minDurationError ? [minDurationError] : []"
            />
            <div class="wr-field-hint">
              过滤只播放了很短时间的记录（误点、试看等）：0 表示不过滤，填 120 可只统计有效播放满 2 分钟以上的记录；对报告页、榜单与推送均生效
            </div>
          </div>
        </div>
      </section>

      <!-- 黑名单媒体库 -->
      <section class="wr-card">
        <div class="wr-section-head">
          <h2 class="wr-section-title">黑名单媒体库</h2>
          <p class="wr-section-desc">这些媒体库中的播放记录不会计入观影报告与榜单</p>
        </div>
        <div class="wr-field">
          <label class="wr-field-label" for="wr-black-library">媒体库名称</label>
          <div v-if="libraryOptions.length" class="wr-server-list">
            <button
              v-for="name in libraryOptions"
              :key="name"
              type="button"
              class="wr-server-chip"
              :class="{ active: blackLibraries.includes(name) }"
              :aria-pressed="blackLibraries.includes(name)"
              @click="toggleLibrary(name)"
            >
              <span class="wr-server-dot" aria-hidden="true"></span>
              <span>{{ name }}</span>
            </button>
          </div>
          <VTextField
            id="wr-black-library"
            :model-value="draft.black_library"
            placeholder="多个名称用英文逗号分隔，如：家庭录像, 音乐"
            variant="outlined"
            density="comfortable"
            hide-details
            spellcheck="false"
            :color="ACCENT"
            @update:model-value="value => (draft.black_library = String(value ?? ''))"
          />
          <div class="wr-field-hint">
            <template v-if="blackLibraries.length">
              已选择 {{ blackLibraries.length }} 个媒体库：{{ blackLibraries.join('、') }}；名称支持包含匹配。
            </template>
            <template v-else>留空表示不过滤；可直接点击上方媒体库，或手动填写名称（英文 / 中文逗号分隔）。</template>
          </div>
        </div>
      </section>

      <!-- 用户映射 -->
      <section class="wr-card">
        <div class="wr-section-head">
          <h2 class="wr-section-title">用户映射</h2>
          <p class="wr-section-desc">把 MoviePilot 用户对应到 Emby / Jellyfin 用户名</p>
        </div>
        <div class="wr-field">
          <label class="wr-field-label" for="wr-user-mapping">映射关系（每行一条）</label>
          <VTextarea
            id="wr-user-mapping"
            v-model="draft.user_mapping"
            rows="4"
            placeholder="zhangsan => zhangsan_emby&#10;lisi -> LiSi"
            variant="outlined"
            density="comfortable"
            hide-details
            spellcheck="false"
            :color="ACCENT"
          />
          <div class="wr-field-hint">
            {{ mappingHint }}。格式：MoviePilot 用户名 => 媒体服务器用户名，分隔符支持 =>、-> 或 =；
            普通用户只能查看映射后自己的数据，管理员可查看全部用户。
          </div>
        </div>
      </section>

      <!-- 报告推送 -->
      <section class="wr-card">
        <div class="wr-section-head">
          <h2 class="wr-section-title">报告推送</h2>
          <p class="wr-section-desc">定时把观影总结推送为报告图片（文字推送作为降级回退）</p>
        </div>
        <div class="wr-options">
          <div class="wr-option">
            <div class="wr-option-text">
              <div class="wr-option-label">启用定时推送</div>
              <div class="wr-option-hint">按所选周期推送刚结束的上一周期报告；普通用户仅收到自己的数据</div>
            </div>
            <VSwitch v-model="draft.push_enabled" :color="ACCENT" hide-details density="compact" />
          </div>
          <div class="wr-option">
            <div class="wr-option-text">
              <div class="wr-option-label">附带完整报告长图</div>
              <div class="wr-option-hint">
                把标题、KPI、趋势、Top 海报、类型与时段热力合成一张竖版长图随推送发送；需在系统设置中配置外网访问地址，未配置或生成失败时自动退回文字推送
              </div>
            </div>
            <VSwitch v-model="draft.push_image" :color="ACCENT" hide-details density="compact" />
          </div>
          <div class="wr-option">
            <div class="wr-option-text">
              <div class="wr-option-label">精简推送图（横版）</div>
              <div class="wr-option-hint">
                改发 1200×675 横版精简图：只保留标题、导语、Top 3 海报与核心指标，重点突出观影 Top 3；关闭时发送完整报告长图（需先开启「附带完整报告长图」）
              </div>
            </div>
            <VSwitch
              v-model="draft.push_compact"
              :color="ACCENT"
              :disabled="!draft.push_image"
              hide-details
              density="compact"
            />
          </div>
        </div>
        <div class="wr-form-grid">
          <div class="wr-field">
            <label class="wr-field-label">推送周期</label>
            <div class="wr-server-list">
              <button
                v-for="item in PUSH_PERIODS"
                :key="item.value"
                type="button"
                class="wr-server-chip"
                :class="{ active: draft.push_periods.includes(item.value) }"
                :aria-pressed="draft.push_periods.includes(item.value)"
                @click="togglePushPeriod(item.value)"
              >
                <span class="wr-server-dot" aria-hidden="true"></span>
                <span>{{ item.title }}</span>
              </button>
            </div>
            <div class="wr-field-hint">
              可多选；日报每天、周报每{{ weekDayName }}、月报每月 1 日、年报每年 1 月 1 日推送
            </div>
          </div>
          <div class="wr-field">
            <label class="wr-field-label" for="wr-push-hour">推送时间</label>
            <VSelect
              id="wr-push-hour"
              v-model="draft.push_hour"
              :items="HOUR_OPTIONS"
              item-title="title"
              item-value="value"
              variant="outlined"
              density="comfortable"
              hide-details
              :color="ACCENT"
            />
            <div class="wr-field-hint">按服务器时区在整点推送，通过系统通知渠道发送</div>
          </div>
        </div>
        <div class="wr-push-actions">
          <button
            type="button"
            class="wr-btn wr-btn--line"
            :disabled="testing"
            @click="sendTestPush"
          >
            <span>{{ testing ? '发送中…' : '发送测试推送' }}</span>
          </button>
          <span class="wr-field-hint">
            立即向当前管理员发送一条所选周期的报告（取第一个已选周期，未选时按周报）；开启长图时会一并发送报告图片（开启精简推送图时发送横版精简图）
          </span>
        </div>
      </section>

      <div class="wr-note-card">
        工作方式：插件通过 MoviePilot 系统设置中已配置的 Emby / Jellyfin 服务器，调用 Playback Report 插件的自定义 SQL
        接口统计播放记录（时长、次数、条目、活跃天数、时段热力与排行）。请先在媒体服务器安装 Playback Report 插件；
        未配置映射时按同名用户匹配，普通用户只能看到自己的观影报告。
      </div>
    </div>

    <footer class="wr-sticky-footer">
      <button type="button" class="wr-btn wr-btn--line" @click="emit('switch')">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M3 3v18h18" />
          <path d="M7 14l4-4 3 3 5-6" />
        </svg>
        <span>查看报告</span>
      </button>
      <div class="wr-footer-right">
        <button type="button" class="wr-btn wr-btn--line" @click="emit('close')">取消</button>
        <button type="button" class="wr-btn wr-btn--primary" @click="handleSave">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z" />
            <path d="M17 21v-8H7v8M7 3v5h8" />
          </svg>
          <span>保存设置</span>
        </button>
      </div>
    </footer>
  </div>
</template>

<style scoped>
.wr-config {
  --wr-bg: #f5f7f9;
  --wr-card: #ffffff;
  --wr-border: rgba(16, 24, 32, 0.09);
  --wr-text: #16202a;
  --wr-muted: rgba(22, 32, 42, 0.58);
  --wr-accent: #00c8c8;
  --wr-accent-soft: rgba(0, 200, 200, 0.12);
  --wr-shadow: 0 1px 2px rgba(16, 24, 32, 0.04), 0 8px 24px rgba(16, 24, 32, 0.04);
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
  min-height: 100%;
  background: var(--wr-bg);
  color: var(--wr-text);
  font-family: inherit;
}
.wr-config.wr-dark {
  --wr-bg: #10161c;
  --wr-card: #171f27;
  --wr-border: rgba(255, 255, 255, 0.09);
  --wr-text: #e8eef3;
  --wr-muted: rgba(232, 238, 243, 0.58);
  --wr-accent-soft: rgba(0, 200, 200, 0.16);
  --wr-shadow: none;
}
.wr-config *,
.wr-config *::before,
.wr-config *::after {
  box-sizing: border-box;
}

.wr-topbar {
  position: sticky;
  top: 0;
  z-index: 5;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 20px;
  background: color-mix(in srgb, var(--wr-bg) 88%, transparent);
  backdrop-filter: blur(10px);
  border-bottom: 1px solid var(--wr-border);
}
.wr-brand {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}
.wr-brand-icon {
  display: grid;
  place-items: center;
  width: 38px;
  height: 38px;
  border-radius: 11px;
  background: var(--wr-accent-soft);
  color: var(--wr-accent);
  flex: none;
}
.wr-brand-text {
  min-width: 0;
}
.wr-brand-title {
  margin: 0;
  font-size: 16px;
  font-weight: 700;
  letter-spacing: -0.01em;
  line-height: 1.3;
}
.wr-brand-sub {
  margin-top: 2px;
  font-size: 12px;
  color: var(--wr-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.wr-topbar-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: none;
}

.wr-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  height: 36px;
  padding: 0 14px;
  border-radius: 10px;
  border: 1px solid transparent;
  font-size: 13px;
  font-weight: 600;
  line-height: 1;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.16s ease, border-color 0.16s ease, color 0.16s ease;
  font-family: inherit;
}
.wr-btn--line {
  border-color: var(--wr-border);
  background: var(--wr-card);
  color: var(--wr-text);
}
.wr-btn--line:hover {
  border-color: var(--wr-accent);
  color: var(--wr-accent);
}
.wr-btn--icon {
  width: 36px;
  padding: 0;
}
.wr-btn--primary {
  background: var(--wr-accent);
  border-color: var(--wr-accent);
  color: #04292b;
}
.wr-btn--primary:hover {
  filter: brightness(1.05);
}
.wr-btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
  pointer-events: none;
}
.wr-push-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-top: 14px;
}
.wr-btn:focus-visible {
  outline: 2px solid var(--wr-accent);
  outline-offset: 2px;
}

.wr-form {
  display: flex;
  flex-direction: column;
  gap: 14px;
  width: 100%;
  max-width: 880px;
  margin: 0 auto;
  padding: 18px 20px 96px;
}
.wr-card {
  background: var(--wr-card);
  border: 1px solid var(--wr-border);
  border-radius: 14px;
  padding: 18px 18px 16px;
  box-shadow: var(--wr-shadow);
}
.wr-section-head {
  margin-bottom: 12px;
}
.wr-section-title {
  margin: 0;
  font-size: 14px;
  font-weight: 700;
  line-height: 1.4;
}
.wr-section-desc {
  margin: 3px 0 0;
  font-size: 12px;
  color: var(--wr-muted);
  line-height: 1.5;
}
.wr-options {
  display: flex;
  flex-direction: column;
}
.wr-option {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 10px 0;
}
.wr-option + .wr-option {
  border-top: 1px solid var(--wr-border);
}
.wr-option-label {
  font-size: 13px;
  font-weight: 600;
  line-height: 1.4;
}
.wr-option-hint {
  margin-top: 2px;
  font-size: 12px;
  color: var(--wr-muted);
  line-height: 1.45;
}
.wr-form-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 14px;
  margin-top: 14px;
}
.wr-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}
.wr-field-label {
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.4;
}
.wr-field-hint {
  font-size: 11.5px;
  color: var(--wr-muted);
  line-height: 1.5;
}
.wr-field-hint--warn {
  color: #d97706;
}
.wr-server-list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.wr-server-chip {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  height: 32px;
  padding: 0 12px;
  border-radius: 999px;
  border: 1px solid var(--wr-border);
  background: transparent;
  color: var(--wr-text);
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
  font-family: inherit;
  transition: border-color 0.16s ease, background 0.16s ease, color 0.16s ease;
}
.wr-server-chip:hover {
  border-color: var(--wr-accent);
}
.wr-server-chip.active {
  border-color: var(--wr-accent);
  background: var(--wr-accent-soft);
  color: var(--wr-accent);
}
.wr-server-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: currentColor;
  opacity: 0.5;
}
.wr-server-chip.active .wr-server-dot {
  opacity: 1;
}
.wr-server-hint {
  font-size: 12px;
  color: var(--wr-muted);
  padding: 4px 0;
}
.wr-note-card {
  padding: 12px 14px;
  border-radius: 12px;
  border: 1px dashed var(--wr-border);
  font-size: 12px;
  line-height: 1.65;
  color: var(--wr-muted);
}
.wr-sticky-footer {
  position: sticky;
  bottom: 0;
  z-index: 5;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 20px;
  background: color-mix(in srgb, var(--wr-bg) 90%, transparent);
  backdrop-filter: blur(10px);
  border-top: 1px solid var(--wr-border);
}
.wr-footer-right {
  display: flex;
  align-items: center;
  gap: 8px;
}

@media (max-width: 560px) {
  .wr-topbar {
    padding: 12px 14px;
  }
  .wr-brand-sub {
    display: none;
  }
  .wr-form {
    padding: 14px 12px 92px;
  }
  .wr-sticky-footer {
    padding: 10px 12px;
  }
  .wr-btn--line span {
    display: none;
  }
  .wr-btn--line {
    width: 36px;
    padding: 0;
  }
  .wr-footer-right .wr-btn--line {
    width: auto;
    padding: 0 14px;
  }
  .wr-footer-right .wr-btn--line span {
    display: inline;
  }
}
@media (prefers-reduced-motion: reduce) {
  .wr-btn,
  .wr-server-chip {
    transition: none;
  }
}
</style>
