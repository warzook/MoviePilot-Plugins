<script setup>
import { usePluginHost } from './utils/host'
import Page from './Page.vue'

const props = defineProps({
  api: { type: Object, default: null },
  hostSdk: { type: Object, default: null },
  nativeHost: { type: Object, default: null },
  pluginId: { type: String, default: '' },
  sourcePluginId: { type: String, default: '' },
  navKey: { type: String, default: 'main' },
})

const host = usePluginHost(props)
</script>

<template>
  <div
    class="du-app-page"
    :class="{ 'du-app-page--native': host.isAppRuntime.value }"
  >
    <div
      class="du-app-panel"
      :class="{ 'du-app-panel--dark': host.isDark.value }"
    >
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

.du-app-panel {
  width: 100%;
  min-height: 100%;
  background: linear-gradient(180deg, #f0fcfc 0%, #e3f6f6 100%);
}

.du-app-panel--dark {
  background: #0b1a1a;
}

.du-app-page--native .du-app-panel {
  background: transparent;
}
</style>
