<script setup>
import ReportView from './components/ReportView.vue'

defineProps({
  api: { type: Object, default: null },
  hostSdk: { type: Object, default: null },
  nativeHost: { type: Object, default: null },
  pluginId: { type: String, default: '' },
  sourcePluginId: { type: String, default: '' },
  navKey: { type: String, default: 'main' },
})
</script>

<template>
  <div class="wr-app-page">
    <ReportView
      :api="api"
      :host-sdk="hostSdk"
      :native-host="nativeHost"
      :plugin-id="pluginId"
      :source-plugin-id="sourcePluginId"
      :nav-key="navKey"
      :show-switch="true"
      settings-mode="navigate"
    />
  </div>
</template>

<style scoped>
.wr-app-page {
  width: 100%;
  max-width: 1180px;
  margin: 0 auto;
  padding: 16px;
}
@media (max-width: 560px) {
  .wr-app-page {
    padding: 8px;
  }
}
</style>
