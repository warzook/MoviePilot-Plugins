<script setup>
import { computed, onMounted, reactive, watch } from 'vue'
import { usePluginHost } from './utils/host'
import './styles/plugin.css'

const props = defineProps({
  initialConfig: { type: Object, default: () => ({}) },
  api: { type: Object, default: null },
  hostSdk: { type: Object, default: null },
  nativeHost: { type: Object, default: null },
  pluginId: { type: String, default: '' },
  sourcePluginId: { type: String, default: '' },
  subscriptionManager: { type: Object, default: null },
  nativeSubscribe: { type: Function, default: null },
})

const emit = defineEmits(['save', 'close', 'switch', 'layout'])

const host = usePluginHost(props)
const ACCENT = 'var(--du-accent, #00c8c8)'

const LIMITS = {
  delay_minutes: [1, 10080, '分钟', '文件稳定后等待多久再上传'],
  stable_seconds: [0, 3600, '秒', '期间无大小或修改时间变化才算稳定'],
  scan_interval_minutes: [1, 60, '分钟', '后台定时扫描的间隔'],
  qps_limit: [1, 10, '次/秒', '限制插件调用 115 接口的频率'],
  history_limit: [10, 1000, '条', '历史记录最多保留多少条'],
}

const DEFAULTS = {
  enabled: false,
  monitor_mappings: '',
  delay_minutes: 30,
  stable_seconds: 30,
  scan_interval_minutes: 1,
  qps_limit: 1,
  keep_structure: true,
  delete_after_upload: false,
  upload_existing: false,
  rapid_only: false,
  notify: false,
  rich_notify: true,
  show_sidebar_nav: true,
  show_dashboard: true,
  history_limit: 100,
  onlyonce: false,
}

const draft = reactive({ ...DEFAULTS })

function hydrate(config) {
  const merged = { ...DEFAULTS, ...(config || {}) }
  draft.enabled = Boolean(merged.enabled)
  draft.onlyonce = Boolean(merged.onlyonce)
  draft.monitor_mappings = String(merged.monitor_mappings ?? '')
  draft.delay_minutes = merged.delay_minutes ?? DEFAULTS.delay_minutes
  draft.stable_seconds = merged.stable_seconds ?? DEFAULTS.stable_seconds
  draft.scan_interval_minutes = merged.scan_interval_minutes ?? DEFAULTS.scan_interval_minutes
  draft.qps_limit = merged.qps_limit ?? DEFAULTS.qps_limit
  draft.keep_structure = Boolean(merged.keep_structure)
  draft.delete_after_upload = Boolean(merged.delete_after_upload)
  draft.upload_existing = Boolean(merged.upload_existing)
  draft.rapid_only = Boolean(merged.rapid_only)
  draft.notify = Boolean(merged.notify)
  draft.rich_notify = Boolean(merged.rich_notify)
  draft.show_sidebar_nav = merged.show_sidebar_nav !== false
  draft.show_dashboard = merged.show_dashboard !== false
  draft.history_limit = merged.history_limit ?? DEFAULTS.history_limit
}

hydrate(props.initialConfig)
watch(
  () => props.initialConfig,
  next => hydrate(next),
  { deep: true },
)

function toInt(value, fallback) {
  if (value === '' || value === null || value === undefined) return NaN
  const num = Number(value)
  return Number.isFinite(num) ? Math.trunc(num) : NaN
}

const errors = computed(() => {
  const result = {}
  for (const [key, [min, max]] of Object.entries(LIMITS)) {
    const value = toInt(draft[key], NaN)
    if (!Number.isFinite(value) || value < min || value > max) {
      result[key] = `请输入 ${min}~${max} 的整数`
    }
  }
  return result
})

function fieldErrors(key) {
  return errors.value[key] ? [errors.value[key]] : []
}

const mappingCount = computed(() => {
  return String(draft.monitor_mappings || '')
    .split(/\r?\n/)
    .map(line => line.trim())
    .filter(line => line && !line.startsWith('#')).length
})

const mappingHint = computed(() => {
  if (!mappingCount.value) {
    return draft.enabled ? '尚未填写目录映射，启用后请至少配置一条，否则无法监控目录' : '还未填写目录映射'
  }
  return `已识别 ${mappingCount.value} 条目录映射`
})

function handleSave() {
  if (Object.keys(errors.value).length) {
    host.notify('warning', '请先修正填写有误的数值')
    host.haptic?.('error')
    return
  }
  const clamp = (key) => {
    const [min, max] = LIMITS[key]
    const value = toInt(draft[key], DEFAULTS[key])
    return Math.min(max, Math.max(min, value))
  }
  const complete = {
    ...(props.initialConfig || {}),
    enabled: Boolean(draft.enabled),
    monitor_mappings: String(draft.monitor_mappings || '').trim(),
    delay_minutes: clamp('delay_minutes'),
    stable_seconds: clamp('stable_seconds'),
    scan_interval_minutes: clamp('scan_interval_minutes'),
    qps_limit: clamp('qps_limit'),
    keep_structure: Boolean(draft.keep_structure),
    delete_after_upload: Boolean(draft.delete_after_upload),
    upload_existing: Boolean(draft.upload_existing),
    rapid_only: Boolean(draft.rapid_only),
    notify: Boolean(draft.notify),
    rich_notify: Boolean(draft.rich_notify),
    show_sidebar_nav: Boolean(draft.show_sidebar_nav),
    show_dashboard: Boolean(draft.show_dashboard),
    history_limit: clamp('history_limit'),
    onlyonce: Boolean(draft.onlyonce),
  }
  emit('save', complete)
}

onMounted(() => {
  emit('layout', { maxWidth: '56rem' })
})
</script>

<template>
  <div class="du-shell du-config" :class="{ 'du-dark': host.isDark.value, 'du-app': host.isAppRuntime.value }">
    <header class="du-topbar" data-native-dialog-header>
      <div class="du-brand">
        <div class="du-brand-icon">
          <VIcon icon="mdi-cog-outline" size="20" aria-hidden="true" />
        </div>
        <div class="du-brand-text">
          <h1 class="du-brand-title">115延迟上传 · 设置</h1>
          <div class="du-brand-sub">本地目录延迟上传到 115 网盘</div>
        </div>
      </div>
      <div class="du-topbar-actions">
        <button type="button" class="du-btn du-btn--line" @click="emit('switch')">
          <VIcon icon="mdi-database-eye-outline" size="16" class="du-btn-icon du-btn-icon--view" aria-hidden="true" />
          <span>详情页</span>
        </button>
        <button
          v-if="!host.isAppRuntime.value"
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

    <div class="du-form">
      <!-- 运行控制 -->
      <section class="du-card du-form-card">
        <div class="du-section-head">
          <h2 class="du-section-title">运行控制</h2>
          <p class="du-section-desc">启用插件并决定后台扫描频率与文件稳定判定</p>
        </div>
        <div class="du-options">
          <div class="du-option">
            <div class="du-option-text">
              <div class="du-option-label">启用插件</div>
              <div class="du-option-hint">关闭后停止后台定时扫描</div>
            </div>
            <VSwitch v-model="draft.enabled" :color="ACCENT" hide-details density="compact" />
          </div>
          <div class="du-option">
            <div class="du-option-text">
              <div class="du-option-label">显示侧栏入口</div>
              <div class="du-option-hint">在 MoviePilot 主界面侧栏「整理」分组显示插件入口</div>
            </div>
            <VSwitch v-model="draft.show_sidebar_nav" :color="ACCENT" hide-details density="compact" />
          </div>
          <div class="du-option">
            <div class="du-option-text">
              <div class="du-option-label">显示首页小组件</div>
              <div class="du-option-hint">在 MoviePilot 首页仪表板添加「115延迟上传 · 概览」小组件</div>
            </div>
            <VSwitch v-model="draft.show_dashboard" :color="ACCENT" hide-details density="compact" />
          </div>
          <div class="du-option">
            <div class="du-option-text">
              <div class="du-option-label">立即扫描一次</div>
              <div class="du-option-hint">保存后立即执行一轮扫描，随后自动关闭</div>
            </div>
            <VSwitch v-model="draft.onlyonce" :color="ACCENT" hide-details density="compact" />
          </div>
        </div>
        <div class="du-form-grid">
          <div class="du-field">
            <label class="du-field-label" for="du-scan-interval">扫描间隔</label>
            <VTextField
              id="du-scan-interval"
              v-model="draft.scan_interval_minutes"
              type="number"
              :min="LIMITS.scan_interval_minutes[0]"
              :max="LIMITS.scan_interval_minutes[1]"
              step="1"
              suffix="分钟"
              variant="outlined"
              density="comfortable"
              hide-details
              :color="ACCENT"
              :error-messages="fieldErrors('scan_interval_minutes')"
            />
            <div class="du-field-hint">
              范围 {{ LIMITS.scan_interval_minutes[0] }}~{{ LIMITS.scan_interval_minutes[1] }} 分钟
            </div>
          </div>
          <div class="du-field">
            <label class="du-field-label" for="du-stable-seconds">稳定等待</label>
            <VTextField
              id="du-stable-seconds"
              v-model="draft.stable_seconds"
              type="number"
              :min="LIMITS.stable_seconds[0]"
              :max="LIMITS.stable_seconds[1]"
              step="1"
              suffix="秒"
              variant="outlined"
              density="comfortable"
              hide-details
              :color="ACCENT"
              :error-messages="fieldErrors('stable_seconds')"
            />
            <div class="du-field-hint">
              范围 {{ LIMITS.stable_seconds[0] }}~{{ LIMITS.stable_seconds[1] }} 秒，期间无变化才算稳定
            </div>
          </div>
          <div class="du-field">
            <label class="du-field-label" for="du-qps-limit">接口限速</label>
            <VTextField
              id="du-qps-limit"
              v-model="draft.qps_limit"
              type="number"
              :min="LIMITS.qps_limit[0]"
              :max="LIMITS.qps_limit[1]"
              step="1"
              suffix="次/秒"
              variant="outlined"
              density="comfortable"
              hide-details
              :color="ACCENT"
              :error-messages="fieldErrors('qps_limit')"
            />
            <div class="du-field-hint">
              限制插件调用 115 接口的频率（范围 {{ LIMITS.qps_limit[0] }}~{{ LIMITS.qps_limit[1] }} QPS），降低触发风控概率
            </div>
          </div>
        </div>
      </section>

      <!-- 上传设置 -->
      <section class="du-card du-form-card">
        <div class="du-section-head">
          <h2 class="du-section-title">上传设置</h2>
          <p class="du-section-desc">配置监控目录与 115 目标文件夹的一一对应关系</p>
        </div>
        <div class="du-field">
          <label class="du-field-label" for="du-monitor-mappings">目录映射（每行一条）</label>
          <VTextarea
            id="du-monitor-mappings"
            v-model="draft.monitor_mappings"
            rows="4"
            placeholder="/downloads/待上传115 => /待整理&#10;/downloads/待上传115-剧集 => /待整理/剧集"
            variant="outlined"
            density="comfortable"
            hide-details
            spellcheck="false"
            :color="ACCENT"
          />
          <div class="du-field-hint" :class="{ 'du-field-hint--warn': mappingCount === 0 }">
            {{ mappingHint }}。格式：本地监控目录 => 115 目标文件夹；本地路径为容器内绝对路径，115 路径不存在会自动创建，/ 表示根目录。
          </div>
        </div>
        <div class="du-form-grid">
          <div class="du-field">
            <label class="du-field-label" for="du-delay-minutes">延迟上传</label>
            <VTextField
              id="du-delay-minutes"
              v-model="draft.delay_minutes"
              type="number"
              :min="LIMITS.delay_minutes[0]"
              :max="LIMITS.delay_minutes[1]"
              step="1"
              suffix="分钟"
              variant="outlined"
              density="comfortable"
              hide-details
              :color="ACCENT"
              :error-messages="fieldErrors('delay_minutes')"
            />
            <div class="du-field-hint">
              范围 {{ LIMITS.delay_minutes[0] }}~{{ LIMITS.delay_minutes[1] }} 分钟，文件稳定后等待多久再上传
            </div>
          </div>
        </div>
      </section>

      <!-- 行为选项 -->
      <section class="du-card du-form-card">
        <div class="du-section-head">
          <h2 class="du-section-title">行为选项</h2>
          <p class="du-section-desc">控制子目录结构、上传后处理、历史文件与秒传策略</p>
        </div>
        <div class="du-options">
          <div class="du-option">
            <div class="du-option-text">
              <div class="du-option-label">保留子目录结构</div>
              <div class="du-option-hint">按相对子目录在 115 建立对应目录</div>
            </div>
            <VSwitch v-model="draft.keep_structure" :color="ACCENT" hide-details density="compact" />
          </div>
          <div class="du-option">
            <div class="du-option-text">
              <div class="du-option-label">上传成功后删除源文件</div>
              <div class="du-option-hint">同时清理空的子目录（不删监控根目录）</div>
            </div>
            <VSwitch v-model="draft.delete_after_upload" :color="ACCENT" hide-details density="compact" />
          </div>
          <div class="du-option">
            <div class="du-option-text">
              <div class="du-option-label">同时上传已有文件</div>
              <div class="du-option-hint">关闭时只处理启用后新增或变化的文件</div>
            </div>
            <VSwitch v-model="draft.upload_existing" :color="ACCENT" hide-details density="compact" />
          </div>
          <div class="du-option">
            <div class="du-option-text">
              <div class="du-option-label">仅秒传</div>
              <div class="du-option-hint">只尝试 115 秒传，云端无相同文件时不实际传输</div>
            </div>
            <VSwitch v-model="draft.rapid_only" :color="ACCENT" hide-details density="compact" />
          </div>
        </div>
        <div class="du-form-grid">
          <div class="du-field">
            <label class="du-field-label" for="du-history-limit">历史记录上限</label>
            <VTextField
              id="du-history-limit"
              v-model="draft.history_limit"
              type="number"
              :min="LIMITS.history_limit[0]"
              :max="LIMITS.history_limit[1]"
              step="1"
              suffix="条"
              variant="outlined"
              density="comfortable"
              hide-details
              :color="ACCENT"
              :error-messages="fieldErrors('history_limit')"
            />
            <div class="du-field-hint">
              范围 {{ LIMITS.history_limit[0] }}~{{ LIMITS.history_limit[1] }} 条，超出后自动移除最早的记录
            </div>
          </div>
        </div>
      </section>

      <!-- 通知 -->
      <section class="du-card du-form-card">
        <div class="du-section-head">
          <h2 class="du-section-title">通知</h2>
          <p class="du-section-desc">仅扫描产生上传成功或失败等变化时推送</p>
        </div>
        <div class="du-options">
          <div class="du-option">
            <div class="du-option-text">
              <div class="du-option-label">发送通知</div>
              <div class="du-option-hint">仅在有上传结果变化时推送汇总</div>
            </div>
            <VSwitch v-model="draft.notify" :color="ACCENT" hide-details density="compact" />
          </div>
          <div class="du-option">
            <div class="du-option-text">
              <div class="du-option-label">富文本通知</div>
              <div class="du-option-hint">支持的渠道按富文本排版，可在通知模板中自定义样式</div>
            </div>
            <VSwitch v-model="draft.rich_notify" :color="ACCENT" hide-details density="compact" />
          </div>
        </div>
      </section>

      <div class="du-note-card">
        工作方式：按「目录映射」逐行监控本地目录，文件稳定后延迟指定时间，上传到该目录对应的 115
        目标文件夹（保留子目录结构时拼接相对子目录，同名跳过）。依赖系统设置中已登录的 115 存储；失败自动重试
        5 次（依次等待 30 分钟、1.5 小时、3 小时、6 小时、12 小时），超过上限的文件会在详情页列出，替换文件后可重新触发。
        开启「仅秒传」后只尝试 115 秒传、不实际传输文件内容，云端无相同文件时按失败处理并重试。
        插件调用 115 接口受「接口限速」QPS 限制；若仍触发 115 风控（访问上限 / 检索出错），会自动暂停上传 10 分钟后再继续。
      </div>
    </div>

    <footer class="du-sticky-footer">
      <button type="button" class="du-btn du-btn--line" @click="emit('switch')">
        <VIcon icon="mdi-database-eye-outline" size="16" class="du-btn-icon du-btn-icon--view" aria-hidden="true" />
        <span>查看数据</span>
      </button>
      <div class="du-footer-right">
        <button type="button" class="du-btn du-btn--line" @click="emit('close')">取消</button>
        <button type="button" class="du-btn du-btn--primary" @click="handleSave">
          <VIcon icon="mdi-content-save-outline" size="16" aria-hidden="true" />
          <span>保存设置</span>
        </button>
      </div>
    </footer>
  </div>
</template>
