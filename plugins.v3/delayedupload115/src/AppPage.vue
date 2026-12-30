<script setup>
import Page from './Page.vue'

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
  <div class="du-app-page">
    <div class="du-app-panel">
      <Page
        :api="api"
        :host-sdk="hostSdk"
        :native-host="nativeHost"
        :plugin-id="pluginId"
        :source-plugin-id="sourcePluginId"
        :nav-key="navKey"
        :show_switch="false"
        layout="sidebar"
      />
    </div>
  </div>
</template>

<style scoped>
/* 侧栏全页：铺满宿主内容区，不设最大宽度，间距交给 Page 的 sidebar 布局处理 */
.du-app-page {
  box-sizing: border-box;
  width: 100%;
  min-height: 100%;
  padding: 0;
}

/* 透明玻璃：面板本身不铺底色，透出宿主的玻璃背景，只由卡片提供半透明层 */
.du-app-panel {
  width: 100%;
  min-height: 100%;
  background: transparent;
}
</style>
