<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { request, notifyError } from '../../api/client'

type Values = Record<string, number>
interface Policy {
  [key: string]: number | boolean | Values
  enforce_systemd: boolean
  sandbox: Values
  cache_gib: number
  max_memory_gib: number
  query_reserved: number
  max_jobs: number
}
interface ResourceState {
  policy: Policy
  enforcement: { mode: string; error?: string }
  effective_cpu_cores: number
  effective_memory_bytes: number
  active_jobs: number
  waiting: number
  pressure: boolean
}
type Field = [key: string, label: string, min: number, max: number, step: number | 'any']
const groups: { title: string; fields: Field[] }[] = [
  { title: '主机与缓存', fields: [
    ['max_cpu_cores','平台 CPU 预算（核）',.1,1024,'any'], ['max_memory_gib','平台内存预算（GiB）',1,4096,'any'],
    ['reserve_memory_gib','主机保留内存（GiB）',0,4096,'any'], ['cache_gib','缓存池上限（GiB）',.01,2048,'any'],
    ['host_cpu_target','主机 CPU 目标（%）',10,95,'any'], ['sample_seconds','资源采样间隔（秒）',.25,30,'any'],
  ] },
  { title: '检索与索引', fields: [
    ['max_index_per_user','每账户索引上限',1,10,1], ['query_concurrency','查询并发',1,128,1],
    ['embedding_concurrency','嵌入并发',1,128,1], ['vision_concurrency','图片解析并发',1,64,1],
    ['rerank_concurrency','重排序并发',1,64,1], ['parse_concurrency','文件解析并发',1,128,1],
  ] },
  { title: '任务与排队', fields: [
    ['max_jobs','全局活跃工作上限',2,512,1], ['query_reserved','查询保留额度',1,64,1],
    ['soul_concurrency','Soul 构建并发',1,64,1], ['queue_limit','资源等待队列上限',1,100000,1],
    ['query_wait_seconds','查询等待上限（秒）',.1,120,'any'],
  ] },
]
const sandboxFields: Field[] = [
  ['cpu','单容器 CPU（核）',.1,128,'any'], ['memory_mib','单容器内存（MiB）',64,65536,1],
  ['storage_mib','单容器存储上限（MiB）',16,1024,1], ['timeout_seconds','执行超时（秒）',1,3600,'any'],
  ['concurrency','沙箱全局并发',1,32,1], ['per_user','单账户沙箱并发',1,32,1],
]
const enforcement: Record<string,string> = {soft:'软预算（未设置系统硬限制）',systemd:'systemd 硬限制已生效',unavailable:'系统硬限制未生效',unconfirmed:'系统硬限制结果未确认'}
const resources = ref<ResourceState>()
const policy = ref<Policy>()
const busy = ref(false)
const errors = computed(() => {
  const p = policy.value
  const issues: Record<string,string> = {}
  if (p) {
    if (p.cache_gib > .75 * p.max_memory_gib) issues.cache_gib = '缓存不能超过平台内存预算的 75%。'
    if (p.query_reserved >= p.max_jobs) issues.query_reserved = '查询保留额度须小于全局活跃工作上限。'
    if (p.sandbox.storage_mib > p.sandbox.memory_mib) issues.storage_mib = '容器存储上限不能超过容器内存。'
    if (p.sandbox.per_user > p.sandbox.concurrency) issues.per_user = '单账户并发不能超过沙箱全局并发。'
  }
  return issues
})
let disposed = false, sequence = 0
function setDraft(p: Policy) { policy.value = { ...p, sandbox: { ...p.sandbox } } }
async function loadResources() {
  const ticket = ++sequence
  try {
    const value = await request<ResourceState>('/admin/rag-resources')
    if (disposed || ticket !== sequence) return
    resources.value = value
    if (!policy.value) setDraft(value.policy)
  } catch (e) { if (!disposed && ticket === sequence) notifyError(e) }
}
async function save() {
  if (!policy.value || busy.value || Object.keys(errors.value).length) return
  busy.value = true
  sequence++
  try {
    const saved = await request<ResourceState>('/admin/rag-resources','PUT',policy.value)
    if (!disposed) {
      resources.value = saved
      setDraft(saved.policy)
      ElMessage.success('资源配置已保存')
    }
  } catch (e) { if (!disposed) notifyError(e) }
  finally { busy.value = false }
}
onMounted(loadResources)
onBeforeUnmount(() => { disposed = true })
</script>

<template>
  <section class="card resource-settings">
    <div class="cardhead"><h2>资源与并发</h2><button class="button small" :disabled="busy" @click="loadResources">刷新状态</button></div>
    <template v-if="resources && policy">
      <div class="resource-status" role="status">
        <strong>检索运行状态</strong>
        <span>有效 CPU {{ resources.effective_cpu_cores }} 核 · 内存预算 {{ (resources.effective_memory_bytes/1024**3).toFixed(1) }} GiB</span>
        <span>活跃 {{ resources.active_jobs }} · 等待 {{ resources.waiting }} · {{ resources.pressure ? '检测到资源压力' : '按预算运行' }}</span>
        <span>{{ enforcement[resources.enforcement.mode] || '限制状态未知' }} {{ resources.enforcement.error }}</span>
      </div>
      <form @submit.prevent="save">
        <fieldset v-for="(group,index) in groups" :key="group.title" :disabled="busy">
          <legend>{{ group.title }}</legend>
          <div class="formgrid">
            <label v-for="[key,label,min,max,step] in group.fields" :key="key" class="field">{{ label }}
              <input v-model.number="policy[key]" class="form-control" type="number" :min="min" :max="max" :step="step" required
                :aria-invalid="!!errors[key]" :aria-describedby="errors[key] ? 'error-'+key : undefined">
              <small v-if="errors[key]" :id="'error-'+key" class="issue">{{ errors[key] }}</small>
            </label>
          </div>
          <label v-if="index===0" class="privacy"><input v-model="policy.enforce_systemd" type="checkbox">对平台及子进程应用 systemd 硬限制</label>
        </fieldset>
        <fieldset :disabled="busy">
          <legend>Python 沙箱</legend>
          <p class="sub">输入、临时文件和输出共用一个存储配额，实际占用计入容器内存。保存后对新启动的执行生效。</p>
          <div class="formgrid">
            <label v-for="[key,label,min,max,step] in sandboxFields" :key="key" class="field">{{ label }}
              <input v-model.number="policy.sandbox[key]" class="form-control" type="number" :min="min" :max="max" :step="step" required
                :aria-invalid="!!errors[key]" :aria-describedby="errors[key] ? 'error-'+key : undefined">
              <small v-if="errors[key]" :id="'error-'+key" class="issue">{{ errors[key] }}</small>
            </label>
          </div>
        </fieldset>
        <button type="submit" class="button primary" :disabled="busy || !!Object.keys(errors).length">{{ busy ? '正在保存…' : '保存资源配置' }}</button>
      </form>
    </template>
  </section>
</template>

<style scoped>
.resource-status { display: flex; flex-wrap: wrap; gap: .4rem 1.2rem; padding-block: .75rem; }
.resource-status strong { flex-basis: 100%; }
fieldset { min-inline-size: 0; margin: 1.25rem 0; padding: 1rem 0 0; border: 0; border-top: 1px solid var(--el-border-color); }
legend { padding-inline-end: .8rem; font-weight: 650; }
fieldset .sub { margin: 0 0 .85rem; }
.formgrid { grid-template-columns: repeat(auto-fit, minmax(min(100%, 15rem), 1fr)); }
.privacy { margin-top: 1rem; }
.field .issue { color: var(--el-color-danger-dark-2); }
@media (max-width: 600px) { .formgrid { grid-template-columns: 1fr; } }
</style>
