<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { usePluginHost } from './utils/host'
import './styles/plugin.css'

const props = defineProps({
  api: { type: Object, default: null },
  hostSdk: { type: Object, default: null },
  nativeHost: { type: Object, default: null },
  pluginId: { type: String, default: '' },
  sourcePluginId: { type: String, default: '' },
  show_switch: { type: Boolean, default: true },
  initialTab: { type: String, default: 'queue' },
  navKey: { type: String, default: 'main' },
  layout: { type: String, default: 'dialog' },
})

const emit = defineEmits(['action', 'close', 'switch', 'layout', 'minimize'])

const host = usePluginHost(props)
const state = ref(null)
const loading = ref(false)
const errorText = ref('')
const scanning = ref(false)
const activeTab = ref(props.initialTab || 'queue')

let pollTimer = null
let refreshAfterScan = null
let disposed = false

function metricNoteWithSize(sizeText, note) {
  const parts = []
  if (sizeText) parts.push(`共 ${sizeText}`)
  if (note) parts.push(note)
  return parts.join(' · ')
}

const metrics = computed(() => {
  const data = state.value?.metrics || {}
  return [
    {
      key: 'today',
      label: '今日成功',
      value: data.today_uploaded ?? 0,
      icon: 'mdi-check-circle-outline',
      tone: 'success',
      note: metricNoteWithSize(data.today_uploaded_size, '按最近记录统计'),
    },
    {
      key: 'pending',
      label: '待上传',
      value: data.pending ?? 0,
      icon: 'mdi-cloud-upload-outline',
      tone: 'info',
      note: metricNoteWithSize(data.pending_size, data.pending_note || '暂无等待任务'),
    },
    {
      key: 'watching',
      label: '观察中',
      value: data.watching ?? 0,
      icon: 'mdi-file-eye-outline',
      tone: 'warning',
      note: metricNoteWithSize(data.watching_size, '等待大小与时间稳定'),
    },
    {
      key: 'failed',
      label: '失败',
      value: data.failed ?? 0,
      icon: 'mdi-alert-circle-outline',
      tone: 'error',
      note: metricNoteWithSize(data.failed_size, '处理后自动重新排队'),
    },
  ]
})

const tabs = computed(() => {
  const data = state.value || {}
  return [
    {
      key: 'queue',
      label: '队列',
      icon: 'mdi-tray-arrow-up',
      count: data.queue?.length || 0,
    },
    {
      key: 'history',
      label: '历史',
      icon: 'mdi-history',
      count: data.history_total || 0,
    },
    {
      key: 'failed',
      label: '失败',
      icon: 'mdi-alert-circle-outline',
      count: data.failed_files?.length || 0,
    },
    {
      key: 'config',
      label: '当前配置',
      icon: 'mdi-tune-variant',
      count: 0,
    },
  ]
})

const heroSub = computed(() => {
  const data = state.value
  if (!data) return ''
  if (!data.enabled) {
    return props.show_switch
      ? '插件未启用，请点击右上角「设置」开启'
      : '插件未启用，请在插件设置中启用'
  }
  const parts = []
  if (data.last_scan_text) parts.push(`最后扫描 ${data.last_scan_text}`)
  const mappingCount = data.mappings?.length || 0
  if (mappingCount) parts.push(`${mappingCount} 个目录映射`)
  if (data.settings?.delay_minutes) parts.push(`延迟 ${data.settings.delay_minutes} 分钟`)
  if (data.settings?.rapid_only) parts.push('仅秒传模式')
  return parts.join(' · ') || '等待首次扫描'
})

const uploadingList = computed(() => {
  const data = state.value
  if (!data) return []
  if (Array.isArray(data.currents) && data.currents.length) return data.currents
  return data.current ? [data.current] : []
})

function hasPercent(item) {
  return item?.percent != null
}

// 进度较短（<8%）时进度条本身很窄，扫光高光会糊成亮斑，看起来像圆点，此时只显示纯色填充
function isShortProgress(item) {
  if (!hasPercent(item)) return false
  return Number(item.percent) < 8
}

function uploadingDestText(item) {
  if (!item) return ''
  const rapidOnly = Boolean(state.value?.settings?.rapid_only)
  if (item.phase === 'checking') {
    return rapidOnly
      ? `仅秒传：校验后尝试秒传至 ${item.dest}`
      : `校验后上传至 ${item.dest}`
  }
  if (item.phase === 'verifying') return `已上传至 ${item.dest}，等待 115 校验`
  return `正在上传至 ${item.dest}`
}

function progressStyle(item) {
  const percent = item?.percent
  if (percent == null) return {}
  return { width: `${Math.max(0, Math.min(100, Number(percent)))}%` }
}

const canScan = computed(
  () => Boolean(state.value?.enabled) && (state.value?.mappings?.length || 0) > 0,
)

const scanHint = computed(() => {
  if (!state.value) return ''
  if (!state.value.enabled) return '请先启用插件'
  if (!(state.value.mappings?.length || 0)) return '请先配置目录映射'
  return '立即执行一轮扫描'
})

async function loadState({ quiet = false } = {}) {
  if (loading.value) return
  // 仅手动刷新/首次加载才切换 loading（按钮禁用态），后台静默轮询不改变按钮外观，避免刷新按钮随轮询闪烁
  if (!quiet) loading.value = true
  try {
    const raw = await host.apiGet('state', { timeout: 12000 })
    const data = host.unwrap(raw)
    if (disposed) return
    state.value = data && typeof data === 'object' ? data : null
    if (!quiet) errorText.value = ''
  } catch (error) {
    if (!disposed && !quiet) errorText.value = error?.message || '读取运行状态失败'
  } finally {
    if (!quiet) loading.value = false
  }
}

async function scanNow() {
  if (scanning.value || !canScan.value) return
  scanning.value = true
  try {
    const raw = await host.apiPost('scan_now', {})
    host.unwrap(raw)
    host.haptic?.('light')
    host.notify('success', '已触发立即扫描')
    refreshAfterScan = window.setTimeout(() => {
      void loadState({ quiet: true })
      scanning.value = false
    }, 1800)
  } catch (error) {
    scanning.value = false
    host.notify('warning', error?.message || '无法触发扫描')
  }
}

function pollDelay() {
  return uploadingList.value.length ? 1500 : 5000
}

function schedulePoll() {
  if (disposed || pollTimer) return
  pollTimer = window.setTimeout(async () => {
    pollTimer = null
    if (!disposed && !document.hidden) {
      await loadState({ quiet: true })
    }
    schedulePoll()
  }, pollDelay())
}

function startPolling() {
  schedulePoll()
}

function stopPolling() {
  if (!pollTimer) return
  window.clearTimeout(pollTimer)
  pollTimer = null
}

function onVisibilityChange() {
  if (document.hidden) stopPolling()
  else {
    void loadState({ quiet: true })
    startPolling()
  }
}

onMounted(() => {
  emit('layout', { maxWidth: '64rem' })
  void loadState()
  startPolling()
  document.addEventListener('visibilitychange', onVisibilityChange)
})

onBeforeUnmount(() => {
  disposed = true
  stopPolling()
  if (refreshAfterScan) window.clearTimeout(refreshAfterScan)
  document.removeEventListener('visibilitychange', onVisibilityChange)
})
</script>

<template>
  <div
    class="du-shell"
    :class="{
      'du-dark': host.isDark.value,
      'du-app': host.isAppRuntime.value,
      'du-shell--sidebar': layout === 'sidebar',
    }"
  >
    <header class="du-topbar" data-native-dialog-header>
      <div class="du-brand">
        <div class="du-brand-icon">
          <VIcon icon="mdi-cloud-upload-outline" size="20" aria-hidden="true" />
        </div>
        <div class="du-brand-text">
          <h1 class="du-brand-title">115延迟上传</h1>
          <div class="du-brand-sub">
            <template v-if="state?.plugin_version">v{{ state.plugin_version }} · </template>
            本地目录延迟上传到 115 网盘
          </div>
        </div>
      </div>
      <div class="du-topbar-actions">
        <button
          type="button"
          class="du-btn du-btn--line"
          :disabled="loading"
          title="刷新状态"
          @click="loadState()"
        >
          <VIcon
            icon="mdi-refresh"
            size="16"
            class="du-btn-icon du-btn-icon--refresh"
            :class="{ 'du-spin': loading }"
            aria-hidden="true"
          />
          <span>刷新</span>
        </button>
        <button
          v-if="show_switch"
          type="button"
          class="du-btn du-btn--line"
          title="打开设置"
          @click="emit('switch')"
        >
          <VIcon icon="mdi-cog-outline" size="16" class="du-btn-icon du-btn-icon--settings" aria-hidden="true" />
          <span>设置</span>
        </button>
        <button
          v-if="!host.isAppRuntime.value && layout !== 'sidebar'"
          type="button"
          class="du-btn du-btn--line du-btn--icon du-btn--close"
          aria-label="关闭"
          title="关闭"
          @click="emit('close')"
        >
          <VIcon icon="mdi-close" size="18" class="du-btn-icon du-btn-icon--close" aria-hidden="true" />
        </button>
      </div>
    </header>

    <div v-if="errorText" role="alert" class="du-banner du-banner--error">
      <VIcon icon="mdi-alert-circle-outline" size="16" aria-hidden="true" />
      <span class="du-banner-text">{{ errorText }}</span>
      <button type="button" class="du-link" @click="loadState()">重试</button>
    </div>

    <div v-if="state?.last_error" role="alert" class="du-banner du-banner--warning">
      <VIcon icon="mdi-alert-outline" size="16" aria-hidden="true" />
      <span class="du-banner-text">最近错误：{{ state.last_error }}</span>
    </div>

    <div v-if="state && !state.baseline_done && state.enabled" class="du-banner du-banner--info">
      <VIcon icon="mdi-information-outline" size="16" aria-hidden="true" />
      <span class="du-banner-text">尚未建立初始文件基线，等待首次扫描。</span>
    </div>

    <div v-if="!state && !errorText" class="du-loading">
      <span class="du-spinner" aria-hidden="true"></span>
      <span>正在读取运行状态…</span>
    </div>

    <template v-if="state">
      <section class="du-card du-hero">
        <div class="du-hero-top">
          <div class="du-status">
            <span
              class="du-status-dot"
              :class="[
                'du-dot--' + state.status_tone,
                { 'du-status-dot--live': state.status === 'monitoring' },
              ]"
            ></span>
            <div class="du-status-text">
              <div class="du-status-title">{{ state.status_label }}</div>
              <div class="du-status-sub">{{ heroSub }}</div>
            </div>
          </div>
          <button
            type="button"
            class="du-btn du-btn--primary"
            :disabled="scanning || !canScan"
            :title="scanHint"
            @click="scanNow"
          >
            <VIcon :icon="scanning ? 'mdi-loading' : 'mdi-play'" size="16" aria-hidden="true" :class="{ 'du-spin': scanning }" />
            <span>{{ scanning ? '已触发扫描' : '立即扫描' }}</span>
          </button>
        </div>

        <div class="du-metrics">
          <div
            v-for="item in metrics"
            :key="item.key"
            class="du-metric"
            :class="'du-metric--' + item.tone"
          >
            <div class="du-metric-head">
              <span class="du-metric-icon">
                <VIcon :icon="item.icon" size="16" aria-hidden="true" />
              </span>
              <span class="du-metric-label">{{ item.label }}</span>
            </div>
            <div class="du-metric-value">{{ item.value }}</div>
            <div class="du-metric-note">{{ item.note }}</div>
          </div>
        </div>
      </section>

      <section
        v-for="cur in uploadingList"
        :key="cur.key || cur.name"
        class="du-card du-uploading"
        :class="'du-uploading--' + (cur.phase || 'uploading')"
        aria-live="polite"
      >
        <div class="du-uploading-head">
          <span class="du-chip" :class="'du-chip--' + (cur.phase_tone || 'info')">
            <VIcon
              :icon="cur.phase === 'uploading' || !cur.phase ? 'mdi-upload' : 'mdi-shield-check-outline'"
              size="13"
              aria-hidden="true"
            />
            <span>{{ cur.phase_label || '正在上传' }}</span>
          </span>
          <span class="du-uploading-time">已用时 {{ cur.elapsed }}</span>
        </div>
        <div class="du-uploading-name">
          <span class="du-uploading-filename">{{ cur.name }}</span>
          <span v-if="cur.size_text" class="du-uploading-size">
            {{ cur.size_text }}
          </span>
        </div>
        <div class="du-uploading-dest">{{ uploadingDestText(cur) }}</div>
        <div
          class="du-progress"
          :class="{
            'du-progress--determinate': hasPercent(cur),
            'du-progress--warning': cur.phase === 'checking' || cur.phase === 'verifying',
            'du-progress--short': isShortProgress(cur),
          }"
          role="progressbar"
          :aria-label="cur.phase_label || '正在上传'"
          :aria-valuemin="hasPercent(cur) ? 0 : undefined"
          :aria-valuemax="hasPercent(cur) ? 100 : undefined"
          :aria-valuenow="hasPercent(cur) ? cur.percent : undefined"
        >
          <span class="du-progress-bar" :style="progressStyle(cur)"></span>
        </div>
        <div class="du-uploading-foot">
          <span class="du-uploading-amount">
            <template v-if="hasPercent(cur)">
              <strong v-if="cur.percent_text" class="du-uploading-percent">
                {{ cur.percent_text }}
              </strong>
              <span v-if="cur.uploaded_text">{{ cur.uploaded_text }}</span>
            </template>
            <span v-else>{{ cur.phase_note || '正在校验文件，完成后开始上传' }}</span>
          </span>
          <span v-if="cur.speed_text" class="du-uploading-speed">
            <VIcon icon="mdi-speedometer" size="14" aria-hidden="true" />
            <span>{{ cur.speed_text }}</span>
          </span>
          <span v-else-if="cur.phase === 'verifying' && cur.phase_note" class="du-uploading-note">
            {{ cur.phase_note }}
          </span>
        </div>
      </section>

      <nav class="du-tabs" role="tablist" aria-label="状态分类">
        <button
          v-for="tab in tabs"
          :key="tab.key"
          type="button"
          role="tab"
          class="du-tab"
          :class="{ 'du-tab--active': activeTab === tab.key }"
          :aria-selected="activeTab === tab.key"
          @click="activeTab = tab.key"
        >
          <VIcon
            :icon="tab.icon"
            size="16"
            :class="['du-tab-icon', 'du-tab-icon--' + tab.key]"
            aria-hidden="true"
          />
          <span>{{ tab.label }}</span>
          <span v-if="tab.count > 0" :class="['du-tab-count', 'du-tab-count--' + tab.key]">
            {{ tab.count }}
          </span>
        </button>
      </nav>

      <!-- 待上传队列 -->
      <section v-if="activeTab === 'queue'" class="du-tab-panel" role="tabpanel">
        <div v-if="state.queue?.length" class="du-card du-card-list">
          <div v-for="item in state.queue" :key="item.key" class="du-item">
            <span class="du-item-icon" aria-hidden="true">
              <VIcon icon="mdi-play" size="19" />
            </span>
            <div class="du-item-body">
              <div class="du-file-name">{{ item.name }}</div>
              <div v-if="item.parent || item.size" class="du-file-parent">
                <span v-if="item.parent">{{ item.parent }}</span>
                <template v-if="item.parent && item.size">
                  <span class="du-dot-sep"> · </span>
                </template>
                <span v-if="item.size" class="du-file-size-inline">{{ item.size }}</span>
              </div>
              <div class="du-item-meta">
                <span class="du-eta" :class="'du-eta--' + item.status_tone">
                  <VIcon icon="mdi-clock-outline" size="14" class="du-eta-icon" aria-hidden="true" />
                  <span>{{ item.due }}</span>
                </span>
                <template v-if="item.retry !== '—'">
                  <span class="du-dot-sep">·</span>
                  <span>重试 {{ item.retry }}</span>
                </template>
              </div>
              <div v-if="item.note" class="du-file-note">{{ item.note }}</div>
            </div>
            <span class="du-chip" :class="'du-chip--' + item.status_tone">{{ item.status_label }}</span>
          </div>
        </div>
        <div v-else class="du-empty">
          <div class="du-empty-icon">
            <VIcon icon="mdi-cloud-upload-outline" size="24" aria-hidden="true" />
          </div>
          <div class="du-empty-title">暂无待上传文件</div>
          <div class="du-empty-hint">新文件出现后会先显示“等待稳定”，随后进入延迟等待。</div>
        </div>
      </section>

      <!-- 失败文件 -->
      <section v-else-if="activeTab === 'failed'" class="du-tab-panel" role="tabpanel">
        <template v-if="state.failed_files?.length">
          <div class="du-card du-card-list">
            <div v-for="item in state.failed_files" :key="item.key" class="du-item">
              <span class="du-item-icon du-item-icon--failed" aria-hidden="true">
                <VIcon icon="mdi-alert-outline" size="19" />
              </span>
              <div class="du-item-body">
                <div class="du-file-name">{{ item.name }}</div>
                <div v-if="item.parent" class="du-file-parent">{{ item.parent }}</div>
                <div class="du-item-meta">
                  <span>{{ item.time }}</span>
                  <template v-if="item.retry_text">
                    <span class="du-dot-sep">·</span>
                    <span>{{ item.retry_text }}</span>
                  </template>
                </div>
                <div v-if="item.message" class="du-file-note">{{ item.message }}</div>
              </div>
              <span class="du-chip" :class="'du-chip--' + item.status_tone">{{ item.status_label }}</span>
            </div>
          </div>
          <div class="du-card du-advice">
            <div class="du-advice-icon">
              <VIcon icon="mdi-lightbulb-on-outline" size="16" aria-hidden="true" />
            </div>
            <div>
              <div class="du-advice-title">处理建议</div>
              <div class="du-advice-text">
                先确认 115 登录、网络与存储空间正常；结果不确定的文件请先到 115 核对是否已存在，再替换或删除本地文件重新排队。
              </div>
            </div>
          </div>
        </template>
        <div v-else class="du-empty">
          <div class="du-empty-icon">
            <VIcon icon="mdi-check-circle-outline" size="24" aria-hidden="true" />
          </div>
          <div class="du-empty-title">暂无失败文件</div>
          <div class="du-empty-hint">上传失败或等待重试的文件会在这里列出，并给出原因与重试信息。</div>
        </div>
      </section>

      <!-- 最近记录 -->
      <section v-else-if="activeTab === 'history'" class="du-tab-panel" role="tabpanel">
        <template v-if="state.history?.length">
          <div class="du-panel-meta">
            共 {{ state.history_total }} 条 · 最多保留 {{ state.history_limit }} 条
          </div>
          <div class="du-card du-card-list">
            <div v-for="entry in state.history" :key="entry.key" class="du-item">
              <span
                class="du-item-icon du-item-icon--history"
                :class="'du-item-icon--' + (entry.action_tone || 'neutral')"
                aria-hidden="true"
              >
                <VIcon
                  :icon="entry.action_tone === 'rapid' ? 'mdi-lightning-bolt' : entry.action_tone === 'error' ? 'mdi-alert-outline' : 'mdi-check'"
                  size="19"
                />
              </span>
              <div class="du-item-body">
                <div class="du-file-name">{{ entry.name }}</div>
                <div v-if="entry.message" class="du-file-parent du-history-msg">{{ entry.message }}</div>
                <div class="du-item-meta">
                  <span>{{ entry.time }}</span>
                  <template v-if="entry.size">
                    <span class="du-dot-sep">·</span>
                    <span class="du-history-size">{{ entry.size }}</span>
                  </template>
                  <template v-if="entry.elapsed">
                    <span class="du-dot-sep">·</span>
                    <span
                      class="du-history-elapsed"
                      :class="'du-history-elapsed--' + (entry.action_tone || 'neutral')"
                    >
                      耗时 {{ entry.elapsed }}
                    </span>
                  </template>
                </div>
              </div>
              <span class="du-chip" :class="'du-chip--' + entry.action_tone">
                {{ entry.action_label }}
              </span>
            </div>
          </div>
        </template>
        <div v-else class="du-empty">
          <div class="du-empty-icon">
            <VIcon icon="mdi-history" size="24" aria-hidden="true" />
          </div>
          <div class="du-empty-title">暂无上传记录</div>
          <div class="du-empty-hint">上传成功、跳过或失败后，结果会记录在这里。</div>
        </div>
      </section>

      <!-- 当前配置 -->
      <section v-else-if="activeTab === 'config'" class="du-tab-panel" role="tabpanel">
        <div class="du-card du-card-list">
          <div v-for="row in state.config_rows" :key="row.label" class="du-kv">
            <span class="du-kv-label">{{ row.label }}</span>
            <span class="du-kv-value" :class="'du-kv-value--' + (row.tone || 'neutral')">
              {{ row.value }}
            </span>
          </div>
        </div>
        <div class="du-panel-meta">
          {{
            show_switch
              ? '修改配置请点击右上角「设置」。'
              : '修改配置请在插件设置中调整。'
          }}
        </div>
      </section>
    </template>
  </div>
</template>
