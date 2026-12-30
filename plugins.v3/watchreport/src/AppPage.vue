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
      :show-switch="false"
      layout="sidebar"
    />
  </div>
</template>

<style scoped>
/* 侧栏全页：铺满宿主内容区，不设最大宽度，间距与圆角交给 ReportView 的 sidebar 布局处理 */
.wr-app-page {
  width: 100%;
  min-height: 100%;
}
</style>
