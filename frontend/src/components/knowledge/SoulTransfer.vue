<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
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
const exporting = ref(false)
let exportRequest: AbortController | null = null

onBeforeUnmount(() => {
  controller.abort()
  exportRequest?.abort()
})

function closeExport() {
  exportRequest?.abort()
  exportBuild.value = null
  includeAssets.value = true
}

async function exportZip() {
  if (!exportBuild.value || exporting.value) return
  const query = new URLSearchParams({
    build_id: exportBuild.value.id,
    include_assets: String(includeAssets.value)
  })
  const active = new AbortController()
  exportRequest = active
  exporting.value = true
  try {
    const response = await fetch('/api/me/knowledge/export?' + query, {
      credentials: 'same-origin',
      cache: 'no-store',
      signal: active.signal
    })
    if (!response.ok) {
      const body: unknown = await response.json().catch(() => null)
      const detail = body && typeof body === 'object' && 'detail' in body ? body.detail : null
      throw new Error(typeof detail === 'string' ? detail : 'Soul 导出失败（HTTP ' + response.status + '）')
    }
    if (response.headers.get('Content-Type')?.split(';')[0].trim() !== 'application/zip') {
      throw new Error('服务器未返回 Soul ZIP 包')
    }
    const blob = await response.blob()
    if (active.signal.aborted) return
    const attachment = response.headers.get('Content-Disposition') || ''
    const encoded = /filename\*=UTF-8''([^;]+)/i.exec(attachment)?.[1]
    const filename = encoded ? decodeURIComponent(encoded) : /filename="([^"]+)"/i.exec(attachment)?.[1]
    const url = URL.createObjectURL(blob)
    try {
      const link = document.createElement('a')
      link.href = url
      link.download = filename || 'soul.zip'
      link.click()
    } finally {
      setTimeout(() => URL.revokeObjectURL(url), 1000)
    }
    closeExport()
  } catch (error) {
    if (!active.signal.aborted) notifyError(error)
  } finally {
    exportRequest = null
    exporting.value = false
  }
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
    <ElCheckbox v-model="includeAssets" :disabled="exporting">包含关联知识库素材原件</ElCheckbox>
    <p class="sub">其他服务器可导入此 ZIP 包。勾选前请核对素材原件中的隐私信息。</p>
    <template #footer>
      <ElButton type="primary" :loading="exporting" @click="exportZip">下载 ZIP 包</ElButton>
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
