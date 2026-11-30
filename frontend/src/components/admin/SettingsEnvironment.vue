<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { request, notifyError } from '../../api/client'

interface Environment {registration_adapter?:string;registration_mode?:string;communication?:{name:string;value:string|null}[];framework_versions?:Record<string,string|null>;manual_path?:string}
const environment=ref<Environment>({}), mode=ref('')
onMounted(async () => {
  try {
    const data=await request<{environment?:Environment;mode?:string}>('/admin/settings')
    environment.value=data.environment||{}
    mode.value=environment.value.registration_mode||data.mode||''
  } catch (error) { notifyError(error) }
})
</script>

<template>
  <section class="card"><h2>环境信息</h2><dl class="kv">
    <dt>注册适配器</dt><dd>{{ environment.registration_adapter || '未提供' }}（{{ mode || '未配置' }}）</dd>
    <dt>通信模式</dt><dd><div v-for="item in environment.communication" :key="item.name">{{ item.name }}：{{ item.value || '未启用' }}</div><span v-if="!environment.communication?.length">未提供</span></dd>
    <dt>身份框架</dt><dd>{{ Object.entries(environment.framework_versions || {}).map(([name,v])=>name+' '+(v || '版本信息不可用')).join(' / ') || '未提供' }}</dd>
    <dt>操作手册</dt><dd>{{ environment.manual_path || '当前部署未提供' }}</dd>
  </dl>
  </section>
</template>
