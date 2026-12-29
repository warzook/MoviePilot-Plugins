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
      />
    </div>
  </div>
</template>

<style scoped>
.du-app-page {
  box-sizing: border-box;
  width: 100%;
  min-height: 100%;
  padding: 12px;
}

.du-app-panel {
  width: 100%;
  max-width: 66rem;
  margin: 0 auto;
  border-radius: 20px;
  background: linear-gradient(180deg, #f0fcfc 0%, #e3f6f6 100%);
}

.du-app-panel--dark {
  background: #0b1a1a;
}

.du-app-page--native .du-app-panel {
  background: transparent;
}

@media (max-width: 560px) {
  .du-app-page {
    padding: 6px;
  }
  .du-app-panel {
    border-radius: 12px;
  }
}
</style>
