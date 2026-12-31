<script setup lang="ts">
import { computed, KeepAlive } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import SettingsModels from './SettingsModels.vue'
import SettingsIdentity from './SettingsIdentity.vue'
import SettingsResources from './SettingsResources.vue'
import SettingsEnvironment from './SettingsEnvironment.vue'
import SettingsData from './SettingsData.vue'

const categories = [
  { id: 'models', label: '默认模型', panel: SettingsModels },
  { id: 'identity', label: '注册与身份', panel: SettingsIdentity },
  { id: 'resources', label: '资源与并发', panel: SettingsResources },
  { id: 'environment', label: '环境信息', panel: SettingsEnvironment },
  { id: 'data', label: '数据管理', panel: SettingsData },
] as const
const route = useRoute(), router = useRouter()
const selected = computed(() => categories.find(category => route.query.tab === category.id) || categories[0])
function select(id: string) {
  if (id !== selected.value.id) void router.push({ query: { ...route.query, tab: id }, hash: route.hash })
}
</script>

<template>
  <nav class="avatar-tabs" aria-label="平台设置分类">
    <button v-for="category in categories" :key="category.id" type="button"
      :class="{ active: selected.id === category.id }"
      :aria-current="selected.id === category.id ? 'page' : undefined" @click="select(category.id)">
      {{ category.label }}
    </button>
  </nav>
  <Transition name="avatar-view">
    <KeepAlive>
      <component :is="selected.panel" />
    </KeepAlive>
  </Transition>
</template>
