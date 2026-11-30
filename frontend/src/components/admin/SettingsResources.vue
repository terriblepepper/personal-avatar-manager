<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { request, notifyError } from '../../api/client'

interface ResourceState {policy:Record<string,number|boolean>;enforcement:{mode:string;error?:string};effective_cpu_cores:number;effective_memory_bytes:number;active_jobs:number;waiting:number;pressure:boolean}
const resources=ref<ResourceState|null>(null), policy=ref<Record<string,number|boolean>>({}), busy=ref(false)
const enforcement:Record<string,string>={soft:'软预算（未设置系统硬限制）',systemd:'systemd 硬限制已生效',unavailable:'系统硬限制未生效',unconfirmed:'系统硬限制结果未确认'}
const fields:[string,string,number,number,number][]=[
  ['max_cpu_cores','CPU 上限（逻辑核预算）',.1,1024,.1],['max_memory_gib','平台内存预算（GiB）',1,4096,.5],
  ['cache_gib','缓存池上限（GiB）',.01,2048,.01],['reserve_memory_gib','主机保留内存（GiB）',0,4096,.5],
  ['host_cpu_target','主机 CPU 目标（%）',10,95,1],['max_jobs','全局活跃工作上限',2,512,1],
  ['query_reserved','查询保留额度',1,64,1],['soul_concurrency','并行 Soul 构建上限',1,64,1],['max_index_per_user','每账户索引上限',1,10,1],
  ['query_concurrency','查询阶段上限',1,128,1],['embedding_concurrency','嵌入阶段上限',1,128,1],['vision_concurrency','图片解析阶段上限',1,64,1],
  ['rerank_concurrency','重排序阶段上限',1,64,1],['parse_concurrency','文件解析阶段上限',1,128,1],['queue_limit','资源等待队列上限',1,100000,1],
  ['query_wait_seconds','查询等待上限（秒）',.1,120,.1],['sample_seconds','资源采样间隔（秒）',.25,30,.25],
]
let disposed=false, resourceSequence=0

async function loadResources(initial=false){
  const ticket=++resourceSequence
  try{
    const value=await request<ResourceState>('/admin/rag-resources')
    if(disposed||ticket!==resourceSequence)return
    resources.value=value
    if(initial)policy.value={...value.policy}
  }catch(e){if(!disposed&&ticket===resourceSequence)notifyError(e)}
}
async function save(){
  if(busy.value)return
  busy.value=true
  resourceSequence++
  try{
    const saved=await request<ResourceState>('/admin/rag-resources','PUT',policy.value)
    if(!disposed){
      resources.value=saved
      policy.value={...saved.policy}
      ElMessage.success('配置已保存')
    }
  }catch(e){if(!disposed)notifyError(e)}finally{busy.value=false}
}
onMounted(()=>loadResources(true))
onBeforeUnmount(()=>{disposed=true})
</script>

<template>
  <section class="card"><div class="cardhead"><h2>检索与索引资源</h2><button class="button small" :disabled="busy" @click="loadResources(!resources)">刷新状态</button></div>
    <p class="sub">平台根据主机压力调整任务与缓存。系统硬限制影响整个平台及子进程。</p>
    <template v-if="resources"><p role="status">有效 CPU {{ resources.effective_cpu_cores }} 核 · 内存预算 {{ (resources.effective_memory_bytes/1024**3).toFixed(1) }} GiB · 活跃 {{ resources.active_jobs }} · 等待 {{ resources.waiting }} · {{ resources.pressure?'检测到资源压力':'按预算运行' }} · {{ enforcement[resources.enforcement.mode] || '限制状态未知' }} {{ resources.enforcement.error }}</p>
      <form @submit.prevent="save"><div class="formgrid">
        <label v-for="[key,label,min,max,step] in fields" :key="key" class="field">{{ label }}<input placeholder=" " class="form-control" v-model.number="policy[key]" type="number" :min="min" :max="max" :step="step" required></label>
      </div><label class="privacy"><input v-model="policy.enforce_systemd" type="checkbox">同时应用 systemd 硬限制</label>
        <button class="button primary" :disabled="busy">保存资源配置</button>
      </form>
    </template>
  </section>
</template>
