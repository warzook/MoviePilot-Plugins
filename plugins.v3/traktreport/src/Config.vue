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
const accent = computed(() => (host.isDark.value ? '#FF5A60' : '#ED1C24'))

const DEFAULTS = {
  enabled: false,
  trakt_username: '',
  trakt_client_id: '',
  trakt_backfill_days: 730,
  trakt_sync_interval: 60,
  default_movie_runtime: 120,
  default_episode_runtime: 45,
  localize_titles: true,
  prewarm_posters: true,
  exclude_items: '',
  default_period: 'month',
  week_start: 1,
  cache_ttl: 300,
  show_sidebar_nav: true,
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

const draft = reactive({ ...DEFAULTS, push_periods: ['week'] })
const syncing = ref(false)
const localizing = ref(false)
const importing = ref(false)
const testing = ref(false)
const zipInput = ref('')
const syncState = ref(null)
const metaError = ref('')

function normalizePeriods(value) {
  const raw = Array.isArray(value) ? value : String(value || '').split(/[,，]/)
  const selected = raw.map(item => String(item || '').trim().toLowerCase())
  return ['day', 'week', 'month', 'year'].filter(item => selected.includes(item))
}

function hydrate(config) {
  const merged = { ...DEFAULTS, ...(config || {}) }
  draft.enabled = Boolean(merged.enabled)
  draft.trakt_username = String(merged.trakt_username ?? '').trim()
  draft.trakt_client_id = String(merged.trakt_client_id ?? '').trim()
  draft.trakt_backfill_days = Math.min(36500, Math.max(0, Number(merged.trakt_backfill_days ?? 730) || 0))
  draft.trakt_sync_interval = Math.min(1440, Math.max(5, Number(merged.trakt_sync_interval ?? 60) || 60))
  draft.default_movie_runtime = Math.min(600, Math.max(1, Number(merged.default_movie_runtime ?? 120) || 120))
  draft.default_episode_runtime = Math.min(300, Math.max(1, Number(merged.default_episode_runtime ?? 45) || 45))
  draft.localize_titles = merged.localize_titles !== false
  draft.prewarm_posters = merged.prewarm_posters !== false
  draft.exclude_items = String(merged.exclude_items ?? '')
  draft.default_period = PERIODS.some(item => item.value === merged.default_period)
    ? merged.default_period
    : DEFAULTS.default_period
  const weekStart = Number(merged.week_start)
  draft.week_start = weekStart >= 1 && weekStart <= 7 ? Math.trunc(weekStart) : 1
  draft.cache_ttl = merged.cache_ttl ?? DEFAULTS.cache_ttl
  draft.show_sidebar_nav = merged.show_sidebar_nav !== false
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

const credentialsReady = computed(() => Boolean(draft.trakt_username.trim() && draft.trakt_client_id.trim()))

async function loadMeta() {
  metaError.value = ''
  try {
    const meta = host.unwrap(await host.apiGet('meta'))
    syncState.value = meta?.sync_state || null
    if (meta?.data_source?.error) metaError.value = meta.data_source.error
  } catch (error) {
    metaError.value = error?.message || '读取同步状态失败'
  }
}

async function runSync() {
  if (syncing.value || !credentialsReady.value) {
    host.notify('warning', '请先填写 Trakt 用户名与 Client ID 并保存设置')
    return
  }
  syncing.value = true
  try {
    const result = host.unwrap(await host.apiPost('sync'))
    if (result?.ok) {
      host.notify('success', `同步完成，新增 ${result.inserted ?? 0} 条记录`)
      await loadMeta()
    } else {
      host.notify('warning', result?.error || '同步失败')
    }
  } catch (error) {
    host.notify('warning', error?.message || '同步失败')
  } finally {
    syncing.value = false
  }
}

async function runLocalize() {
  if (localizing.value) return
  localizing.value = true
  try {
    const result = host.unwrap(await host.apiPost('localize'))
    const updated = result?.updated ?? 0
    host.notify('success', updated ? `已补全 ${updated} 条中文片名` : '暂无需要补全的英文片名')
  } catch (error) {
    host.notify('warning', error?.message || '补全中文片名失败')
  } finally {
    localizing.value = false
  }
}

async function importZip() {
  const text = String(zipInput.value || '').trim()
  if (!text || importing.value) {
    host.notify('warning', '请填写 ZIP 文件路径或 base64 内容')
    return
  }
  importing.value = true
  try {
    const payload = /^[A-Za-z0-9+/=]{200,}$/.test(text)
      ? { zip_base64: text }
      : { zip_path: text }
    const result = host.unwrap(await host.apiPost('import_zip', payload))
    if (result?.ok) {
      host.notify('success', `导入完成，新增 ${result.inserted ?? 0} 条记录`)
      zipInput.value = ''
      await loadMeta()
    } else {
      host.notify('warning', result?.error || '导入失败')
    }
  } catch (error) {
    host.notify('warning', error?.message || '导入失败')
  } finally {
    importing.value = false
  }
}

async function sendTestPush() {
  if (testing.value) return
  testing.value = true
  try {
    const period = draft.push_periods[0] || 'week'
    const result = host.unwrap(await host.apiPost('push/test', { period }))
    if (result?.sent) {
      const via = result.image ? '报告长图' : '文字消息'
      const notes = []
      if (result.fallback_previous) notes.push('当前周期无数据，已改发上一周期')
      if (result.image_fallback) notes.push('长图未生成，已退回文字')
      const suffix = notes.length ? `；${notes.join('；')}` : ''
      host.notify('success', `测试推送已发送（${result.viewer} · ${result.range} · ${via}${suffix}）`)
    } else {
      host.notify('warning', result?.error || '测试推送未发送')
    }
  } catch (error) {
    host.notify('warning', error?.message || '测试推送失败')
  } finally {
    testing.value = false
  }
}

function handleSave() {
  if (cacheTtlError.value) {
    host.notify('warning', '请先修正缓存时长的填写')
    return
  }
  if (draft.push_enabled && !draft.push_periods.length) {
    host.notify('warning', '启用推送时请至少选择一个推送周期')
    return
  }
  const ttl = Math.min(3600, Math.max(30, cacheTtlValue.value))
  const complete = {
    ...(props.initialConfig || {}),
    enabled: Boolean(draft.enabled),
    trakt_username: draft.trakt_username.trim(),
    trakt_client_id: draft.trakt_client_id.trim(),
    trakt_backfill_days: Math.trunc(Number(draft.trakt_backfill_days) || 0),
    trakt_sync_interval: Math.trunc(Number(draft.trakt_sync_interval) || 60),
    default_movie_runtime: Math.trunc(Number(draft.default_movie_runtime) || 120),
    default_episode_runtime: Math.trunc(Number(draft.default_episode_runtime) || 45),
    localize_titles: Boolean(draft.localize_titles),
    prewarm_posters: Boolean(draft.prewarm_posters),
    exclude_items: String(draft.exclude_items || '').trim(),
    default_period: draft.default_period,
    week_start: draft.week_start,
    cache_ttl: ttl,
    show_sidebar_nav: Boolean(draft.show_sidebar_nav),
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
  loadMeta()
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
          <h1 class="wr-brand-title">Trakt 观影报告 · 设置</h1>
          <div class="wr-brand-sub">基于 Trakt 公开观看历史的日 / 周 / 月 / 年报告</div>
        </div>
      </div>
      <div class="wr-topbar-actions">
        <button type="button" class="wr-btn wr-btn--line wr-btn--collapse" @click="emit('switch')">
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
          <p class="wr-section-desc">独立数据源，不影响现有「观影报告」插件</p>
        </div>
        <div class="wr-options">
          <div class="wr-option">
            <div class="wr-option-text">
              <div class="wr-option-label">启用插件</div>
              <div class="wr-option-hint">关闭后侧栏入口隐藏，定时同步与推送暂停</div>
            </div>
            <VSwitch v-model="draft.enabled" :color="accent" hide-details density="compact" />
          </div>
          <div class="wr-option">
            <div class="wr-option-text">
              <div class="wr-option-label">显示侧栏入口</div>
              <div class="wr-option-hint">在 MoviePilot 主界面侧栏「发现」分组注册全页入口</div>
            </div>
            <VSwitch v-model="draft.show_sidebar_nav" :color="accent" hide-details density="compact" />
          </div>
        </div>
      </section>

      <!-- Trakt 数据源 -->
      <section class="wr-card">
        <div class="wr-section-head">
          <h2 class="wr-section-title">Trakt 数据源</h2>
          <p class="wr-section-desc">公开只读模式：无需 OAuth、无 Token 过期、不占用免费账号唯一的 Community App 名额（Infuse 可继续连接）</p>
        </div>
        <div class="wr-form-grid">
          <div class="wr-field">
            <label class="wr-field-label" for="wr-username">Trakt 用户名</label>
            <VTextField
              id="wr-username"
              v-model="draft.trakt_username"
              placeholder="例如：warzook"
              variant="outlined"
              density="comfortable"
              hide-details
              spellcheck="false"
              :color="accent"
            />
            <div class="wr-field-hint">需在 Trakt 设置中把个人资料设为公开</div>
          </div>
          <div class="wr-field">
            <label class="wr-field-label" for="wr-client-id">Client ID</label>
            <VTextField
              id="wr-client-id"
              v-model="draft.trakt_client_id"
              placeholder="在 developer.trakt.tv 创建 Development 应用获取"
              variant="outlined"
              density="comfortable"
              hide-details
              spellcheck="false"
              :color="accent"
            />
            <div class="wr-field-hint">免费创建，无需 Client Secret 与 VIP</div>
          </div>
        </div>
        <div v-if="metaError" class="wr-field-hint wr-field-hint--warn" style="margin-top: 10px;">{{ metaError }}</div>
        <div v-if="syncState" class="wr-field-hint" style="margin-top: 12px;">
          已入库 {{ syncState.total_rows ?? 0 }} 条 · 最近同步 {{ syncState.last_sync_at || '尚未同步' }}
          <span v-if="syncState.last_error" class="wr-field-hint--warn"> · 上次错误：{{ syncState.last_error }}</span>
        </div>
        <div class="wr-push-actions">
          <button type="button" class="wr-btn wr-btn--line" :disabled="syncing || !credentialsReady" @click="runSync">
            <span>{{ syncing ? '同步中…' : '立即同步' }}</span>
          </button>
          <button type="button" class="wr-btn wr-btn--line" :disabled="localizing || !(syncState?.total_rows > 0)" @click="runLocalize">
            <span>{{ localizing ? '补全中…' : '补全中文片名' }}</span>
          </button>
          <span class="wr-field-hint">先保存设置，或从 Trakt 网页导出 ZIP 后导入打底</span>
        </div>
      </section>

      <!-- 同步与时长口径 -->
      <section class="wr-card">
        <div class="wr-section-head">
          <h2 class="wr-section-title">同步与时长口径</h2>
          <p class="wr-section-desc">Trakt 无实际播放秒数，报告中的时长按标称片长估算，榜单按观看次数排序</p>
        </div>
        <div class="wr-form-grid">
          <div class="wr-field">
            <label class="wr-field-label" for="wr-backfill">首次回填天数</label>
            <VTextField
              id="wr-backfill"
              v-model="draft.trakt_backfill_days"
              type="number"
              min="0"
              max="36500"
              step="1"
              suffix="天"
              variant="outlined"
              density="comfortable"
              hide-details
              :color="accent"
            />
            <div class="wr-field-hint">0 表示全量回填；默认回填近 2 年</div>
          </div>
          <div class="wr-field">
            <label class="wr-field-label" for="wr-interval">同步间隔</label>
            <VTextField
              id="wr-interval"
              v-model="draft.trakt_sync_interval"
              type="number"
              min="5"
              max="1440"
              step="1"
              suffix="分钟"
              variant="outlined"
              density="comfortable"
              hide-details
              :color="accent"
            />
            <div class="wr-field-hint">每次按上次水位回退 2 分钟增量拉取，自动去重</div>
          </div>
          <div class="wr-field">
            <label class="wr-field-label" for="wr-movie-runtime">电影默认片长</label>
            <VTextField
              id="wr-movie-runtime"
              v-model="draft.default_movie_runtime"
              type="number"
              min="1"
              max="600"
              step="1"
              suffix="分钟"
              variant="outlined"
              density="comfortable"
              hide-details
              :color="accent"
            />
            <div class="wr-field-hint">Trakt 与 TMDB 均无片长时的回退值</div>
          </div>
          <div class="wr-field">
            <label class="wr-field-label" for="wr-episode-runtime">单集默认片长</label>
            <VTextField
              id="wr-episode-runtime"
              v-model="draft.default_episode_runtime"
              type="number"
              min="1"
              max="300"
              step="1"
              suffix="分钟"
              variant="outlined"
              density="comfortable"
              hide-details
              :color="accent"
            />
            <div class="wr-field-hint">单集通常不返回片长，优先查本地/TMDB 再回退</div>
          </div>
        </div>
        <div class="wr-field" style="margin-top: 14px;">
          <label class="wr-field-label" for="wr-exclude-items">排除条目（TMDB ID）</label>
          <VTextField
            id="wr-exclude-items"
            v-model="draft.exclude_items"
            placeholder="多个 ID 用英文逗号分隔，如：12345, 67890"
            variant="outlined"
            density="comfortable"
            hide-details
            spellcheck="false"
            :color="accent"
          />
          <div class="wr-field-hint">电影或剧集的数字 TMDB ID；Trakt 无媒体库概念，按条目过滤</div>
        </div>
        <div class="wr-option" style="margin-top: 14px;">
          <div class="wr-option-text">
            <div class="wr-option-label">电影 / 剧集中文片名</div>
            <div class="wr-option-hint">按 TMDB 简体中文补全 Trakt 英文标题，查不到中文时保留原名；升级后首次打开报告、插件启动、同步或导入时会自动回填旧记录，也可用上方「补全中文片名」手动触发</div>
          </div>
          <VSwitch v-model="draft.localize_titles" :color="accent" hide-details density="compact" />
        </div>
        <div class="wr-option" style="margin-top: 14px;">
          <div class="wr-option-text">
            <div class="wr-option-label">预热海报缓存</div>
            <div class="wr-option-hint">同步或导入后在后台预取最近 30 天与默认周期榜单的 TMDB 海报并落盘缓存，打开报告页时不再逐张等待；关闭后仅按需获取</div>
          </div>
          <VSwitch v-model="draft.prewarm_posters" :color="accent" hide-details density="compact" />
        </div>
      </section>

      <!-- ZIP 导入 -->
      <section class="wr-card">
        <div class="wr-section-head">
          <h2 class="wr-section-title">ZIP 导入（可选打底）</h2>
          <p class="wr-section-desc">在 Trakt 网页 Settings → Data → Export now 导出 ZIP 后，可一次导入多年历史</p>
        </div>
        <div class="wr-field">
          <label class="wr-field-label" for="wr-zip">ZIP 本地路径或 base64 内容</label>
          <VTextField
            id="wr-zip"
            v-model="zipInput"
            placeholder="服务器可访问的文件路径，或粘贴 ZIP 的 base64 内容"
            variant="outlined"
            density="comfortable"
            hide-details
            spellcheck="false"
            :color="accent"
          />
        </div>
        <div class="wr-push-actions">
          <button type="button" class="wr-btn wr-btn--line" :disabled="importing || !draft.enabled" @click="importZip">
            <span>{{ importing ? '导入中…' : '导入 ZIP' }}</span>
          </button>
          <span class="wr-field-hint">导入后按相同分钟幂等键去重，可直接衔接 API 增量同步</span>
        </div>
      </section>

      <!-- 统计偏好 -->
      <section class="wr-card">
        <div class="wr-section-head">
          <h2 class="wr-section-title">统计偏好</h2>
          <p class="wr-section-desc">设置报告页默认展示的时间维度</p>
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
              :color="accent"
            />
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
              :color="accent"
            />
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
              :color="accent"
              :error-messages="cacheTtlError ? [cacheTtlError] : []"
            />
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
              <div class="wr-option-hint">推送刚结束的上一周期；推送前会自动执行一次轻量同步补齐数据</div>
            </div>
            <VSwitch v-model="draft.push_enabled" :color="accent" hide-details density="compact" />
          </div>
          <div class="wr-option">
            <div class="wr-option-text">
              <div class="wr-option-label">附带完整报告长图</div>
              <div class="wr-option-hint">需配置外网访问地址；生成失败时自动退回文字推送</div>
            </div>
            <VSwitch v-model="draft.push_image" :color="accent" hide-details density="compact" />
          </div>
          <div class="wr-option">
            <div class="wr-option-text">
              <div class="wr-option-label">精简推送图（横版）</div>
              <div class="wr-option-hint">改发 1200×675 横版精简图，突出 Top 3 海报</div>
            </div>
            <VSwitch
              v-model="draft.push_compact"
              :color="accent"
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
              :color="accent"
            />
            <div class="wr-field-hint">按系统时区在整点推送</div>
          </div>
        </div>
        <div class="wr-push-actions">
          <button type="button" class="wr-btn wr-btn--line" :disabled="testing" @click="sendTestPush">
            <span>{{ testing ? '发送中…' : '发送测试推送' }}</span>
          </button>
          <span class="wr-field-hint">
            立即发送一条测试推送（取第一个已选周期，当前周期无数据时回退到上一周期）；按上面的长图 / 精简图开关发送，使用已保存的配置与已同步数据
          </span>
        </div>
      </section>

      <div class="wr-note-card">
        工作方式：仅读取你的 Trakt 公开观看历史（Client ID + 用户名），不发起 OAuth、不占用 Infuse 的第三方 App 名额；
        数据按 Trakt 分钟精度去重后存入插件本地数据库，日/周/月/年统计全部离线计算。
        Trakt 需要观看超过 80% 才记录一次，时长按标称片长估算而非实际播放时长，榜单与热度按观看次数排序。
        海报走 TMDB 代理，不热链 trakt.tv 图片。
      </div>
    </div>

    <footer class="wr-sticky-footer">
      <button type="button" class="wr-btn wr-btn--line wr-btn--collapse" @click="emit('switch')">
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
  --wr-bg: #f4f6f8;
  --wr-glass: rgba(244, 246, 248, 0.86);
  --wr-card: #ffffff;
  --wr-border: #e3e9ee;
  --wr-border-strong: #d2dae1;
  --wr-text: #10212b;
  --wr-muted: #5e6c79;
  --wr-accent: #ed1c24;
  --wr-accent-strong: #c9141b;
  --wr-accent-fill: #c9141b;
  --wr-accent-soft: rgba(237, 28, 36, 0.09);
  --wr-on-accent: #ffffff;
  --wr-warn: #b26a00;
  --wr-shadow: 0 1px 2px rgba(16, 33, 43, 0.04), 0 12px 30px -20px rgba(16, 33, 43, 0.28);
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
  min-height: 100%;
  background: var(--wr-bg);
  color: var(--wr-text);
  font-family: inherit;
}
/* 暗色 · 透明玻璃：与报告页侧栏一致，根背景透明透出宿主背景，卡片用低透明度白色叠加 */
.wr-config.wr-dark {
  --wr-bg: transparent;
  /* 顶栏/底栏不铺深色底，只在滚动时叠一层很淡的白色毛玻璃，避免在宿主玻璃弹窗里压出一条黑带 */
  --wr-glass: rgba(255, 255, 255, 0.045);
  --wr-card: rgba(255, 255, 255, 0.055);
  --wr-border: rgba(255, 255, 255, 0.1);
  --wr-border-strong: rgba(255, 255, 255, 0.18);
  --wr-text: #eef5f4;
  --wr-muted: rgba(238, 245, 244, 0.62);
  --wr-accent: #ff5a60;
  --wr-accent-strong: #ff5a60;
  --wr-accent-fill: #ff5a60;
  --wr-accent-soft: rgba(237, 28, 36, 0.2);
  --wr-on-accent: #24090b;
  --wr-warn: #ffb84d;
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
  background: var(--wr-glass);
  backdrop-filter: blur(14px) saturate(1.1);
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
  color: var(--wr-accent-strong);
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
  border-color: var(--wr-accent-strong);
  color: var(--wr-accent-strong);
  background: var(--wr-accent-soft);
}
.wr-btn--icon {
  width: 36px;
  padding: 0;
}
.wr-btn--primary {
  background: var(--wr-accent-fill);
  border-color: var(--wr-accent-fill);
  color: var(--wr-on-accent);
}
.wr-btn--primary:hover {
  filter: brightness(1.06);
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
.wr-btn:focus-visible,
.wr-server-chip:focus-visible {
  outline: 2px solid var(--wr-accent-strong);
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
  color: var(--wr-warn);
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
  border-color: var(--wr-accent-strong);
}
.wr-server-chip.active {
  border-color: var(--wr-accent-strong);
  background: var(--wr-accent-soft);
  color: var(--wr-accent-strong);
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
  background: var(--wr-glass);
  backdrop-filter: blur(14px) saturate(1.1);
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
  /* 只折叠带图标的按钮；纯文字按钮（立即同步、补全中文片名、导入 ZIP）保持可读 */
  .wr-btn--collapse {
    width: 36px;
    padding: 0;
  }
  .wr-btn--collapse span {
    display: none;
  }
}
@media (prefers-reduced-motion: reduce) {
  .wr-btn,
  .wr-server-chip {
    transition: none;
  }
}
</style>
