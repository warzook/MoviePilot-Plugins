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
    <Page
      :api="api"
      :host-sdk="hostSdk"
      :native-host="nativeHost"
      :plugin-id="pluginId"
      :source-plugin-id="sourcePluginId"
      :nav-key="navKey"
      :show-switch="false"
    />
  </div>
</template>

<style scoped>
.du-app-page {
  width: 100%;
  max-width: 64rem;
  margin: 0 auto;
}
</style>
