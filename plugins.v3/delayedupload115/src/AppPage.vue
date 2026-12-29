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
    <div class="du-app-inner">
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
  width: 100%;
  min-height: 100%;
  background: rgb(var(--v-theme-background, 242, 242, 247));
}

.du-app-page--native {
  background: transparent;
}

.du-app-inner {
  width: 100%;
  max-width: 64rem;
  margin: 0 auto;
}
</style>
