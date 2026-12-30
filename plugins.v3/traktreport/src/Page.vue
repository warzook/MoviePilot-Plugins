<script setup>
import { onMounted } from 'vue'
import ReportView from './components/ReportView.vue'

const props = defineProps({
  api: { type: Object, default: null },
  hostSdk: { type: Object, default: null },
  nativeHost: { type: Object, default: null },
  pluginId: { type: String, default: '' },
  sourcePluginId: { type: String, default: '' },
  show_switch: { type: Boolean, default: true },
  navKey: { type: String, default: 'main' },
})

const emit = defineEmits(['action', 'close', 'switch', 'layout'])

onMounted(() => {
  emit('layout', { maxWidth: '72rem' })
})
</script>

<template>
  <div class="wr-page">
    <ReportView
      :api="props.api"
      :host-sdk="props.hostSdk"
      :native-host="props.nativeHost"
      :plugin-id="props.pluginId"
      :source-plugin-id="props.sourcePluginId"
      :show-switch="props.show_switch"
      :show-close="true"
      :nav-key="props.navKey"
      @switch="emit('switch')"
      @close="emit('close')"
      @action="emit('action', $event)"
    />
  </div>
</template>

<style scoped>
.wr-page {
  width: 100%;
}
</style>
