<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { ElButton, ElCheckbox, ElMessage } from 'element-plus'
import AppDialog from '../AppDialog.vue'
import { notifyError, request } from '../../api/client'
import type { Build } from './types'

defineProps<{ blocked: boolean }>()
const emit = defineEmits<{ imported: [] }>()
const exportBuild = defineModel<Build | null>('exportBuild', { required: true })
const includeAssets = ref(true)
const importOpen = ref(false)
const file = ref<File | null>(null)
const uploading = ref(false)
const maxBytes = 512 * 1024 ** 2
const controller = new AbortController()
const download = computed(() => {
  if (!exportBuild.value) return ''
  const query = new URLSearchParams({
    build_id: exportBuild.value.id,
    include_assets: String(includeAssets.value)
  })
  return '/api/me/knowledge/export?' + query
})
onBeforeUnmount(() => controller.abort())

function closeExport() {
  exportBuild.value = null
  includeAssets.value = true
}
function choose(event: Event) {
  const input = event.target as HTMLInputElement
  const selected = input.files?.[0]
  file.value = null
  if (!selected) return
  if (!selected.name.toLowerCase().endsWith('.zip') || selected.size > maxBytes) {
    input.value = ''
    ElMessage.error('请选择 512 MiB 以内的 Soul ZIP 包')
    return
  }
  file.value = selected
}
function closeImport() {
  if (!uploading.value) {
    importOpen.value = false
    file.value = null
  }
}
async function upload() {
  if (!file.value || uploading.value) return
  uploading.value = true
  const form = new FormData()
  form.append('file', file.value)
  try {
    const result = await request<{ imported_assets: number; reused_assets: number; memory_nodes: number; status: string }>(
      '/me/knowledge/import', 'POST', form, controller.signal, null
    )
    if (controller.signal.aborted) return
    emit('imported')
    ElMessage.success('已导入 ' + result.imported_assets + ' 份素材，复用 ' + result.reused_assets +
      ' 份素材，包含 ' + result.memory_nodes + ' 条记忆。' +
      (result.status === 'queued' ? '索引完成后送审。' : '已送审。'))
    importOpen.value = false
    file.value = null
  } catch (error) {
    if (!controller.signal.aborted) notifyError(error)
  } finally {
    uploading.value = false
  }
}
</script>

<template>
  <ElButton :disabled="blocked || uploading" @click="importOpen = true">导入 Soul</ElButton>
  <AppDialog :model-value="!!exportBuild" title="导出 Soul" @close="closeExport">
    <ElCheckbox v-model="includeAssets">包含关联知识库素材原件</ElCheckbox>
    <p class="sub">其他服务器可导入此 ZIP 包。勾选前请核对素材原件中的隐私信息。</p>
    <template #footer>
      <a v-if="download" class="button primary" :href="download" download @click="closeExport">下载 ZIP 包</a>
    </template>
  </AppDialog>
  <AppDialog :model-value="importOpen" title="导入 Soul" @close="closeImport">
    <p class="sub">使用此服务器的嵌入模型重建记忆索引，管理员审核通过后上线。</p>
    <label class="field">
      Soul ZIP 包（最多 512 MiB）
      <input :key="String(importOpen)" type="file" accept=".zip,application/zip" :disabled="uploading" @change="choose" />
    </label>
    <template #footer>
      <ElButton type="primary" :disabled="!file || blocked" :loading="uploading" @click="upload">上传并导入</ElButton>
    </template>
  </AppDialog>
</template>
