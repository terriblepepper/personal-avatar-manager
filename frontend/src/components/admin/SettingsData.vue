<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { ApiError, notifyError, request } from '../../api/client'
import { date } from '../../utils/format'

interface DictionaryItem {
  value: string
  enabled: boolean
  created_at?: string
  updated_at?: string
}
interface DataDictionary {
  key: string
  label: string
  max_items: number
  max_length: number
  items: DictionaryItem[]
}

const dictionaries = ref<DataDictionary[]>([])
const draftValues = reactive<Record<string, string>>({})
const errors = reactive<Record<string, string>>({})
const loading = ref(false)
const busyKey = ref('')

function enabledCount(dict: DataDictionary) {
  return dict.items.filter(item => item.enabled !== false).length
}

function replaceDictionary(updated: DataDictionary) {
  const index = dictionaries.value.findIndex(item => item.key === updated.key)
  if (index >= 0) dictionaries.value[index] = updated
  else dictionaries.value.push(updated)
}

async function load() {
  loading.value = true
  try {
    const data = await request<{ dictionaries: DataDictionary[] }>('/admin/data-dictionaries')
    dictionaries.value = data.dictionaries || []
  } catch (error) {
    notifyError(error)
  } finally {
    loading.value = false
  }
}

async function addItem(dict: DataDictionary) {
  const value = (draftValues[dict.key] || '').trim()
  errors[dict.key] = ''
  if (!value) {
    errors[dict.key] = '请输入选项名称'
    return
  }
  busyKey.value = dict.key
  try {
    const updated = await request<DataDictionary>(
      `/admin/data-dictionaries/${encodeURIComponent(dict.key)}/items`,
      'POST',
      { value },
    )
    replaceDictionary(updated)
    draftValues[dict.key] = ''
    ElMessage.success('选项已追加')
  } catch (error) {
    if (error instanceof ApiError && (error.status === 409 || error.status === 422)) {
      errors[dict.key] = error.message
    } else {
      notifyError(error)
    }
  } finally {
    busyKey.value = ''
  }
}

async function toggleItem(dict: DataDictionary, item: DictionaryItem) {
  errors[dict.key] = ''
  busyKey.value = dict.key + ':' + item.value
  try {
    const updated = await request<DataDictionary>(
      `/admin/data-dictionaries/${encodeURIComponent(dict.key)}/items`,
      'PATCH',
      { value: item.value, enabled: !item.enabled },
    )
    replaceDictionary(updated)
    ElMessage.success(item.enabled ? '选项已停用' : '选项已启用')
  } catch (error) {
    if (error instanceof ApiError && (error.status === 404 || error.status === 422)) {
      errors[dict.key] = error.message
    } else {
      notifyError(error)
    }
  } finally {
    busyKey.value = ''
  }
}

onMounted(load)
</script>

<template>
  <div class="data-dictionaries">
    <p v-if="loading && !dictionaries.length" class="sub">正在加载基础数据选项…</p>
    <p v-else-if="!dictionaries.length" class="sub">暂无可管理的字典项。</p>
    <section v-for="dict in dictionaries" :key="dict.key" class="card">
      <div class="dict-head">
        <div>
          <h2>{{ dict.label }}</h2>
          <p class="sub">维护教师个人资料“{{ dict.label }}”下拉框的可选项。修改后教师资料页即时生效，已停用项保留历史档案兼容。</p>
        </div>
        <span class="badge">共 {{ enabledCount(dict) }} 个启用项</span>
      </div>
      <form class="dict-add" @submit.prevent="addItem(dict)">
        <input
          v-model="draftValues[dict.key]"
          class="form-control"
          type="text"
          :maxlength="dict.max_length"
          :placeholder="`输入新${dict.label}名称（最多 ${dict.max_length} 字）`"
          :disabled="!!busyKey"
        />
        <button class="button primary" type="submit" :disabled="!!busyKey || !(draftValues[dict.key] || '').trim()">
          追加选项
        </button>
      </form>
      <p v-if="errors[dict.key]" class="dict-error" role="alert">{{ errors[dict.key] }}</p>
      <table v-if="dict.items.length" class="dict-table">
        <thead>
          <tr>
            <th>名称</th>
            <th>状态</th>
            <th>添加时间</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="item in dict.items" :key="item.value">
            <td>{{ item.value }}</td>
            <td>{{ item.enabled ? '启用' : '已停用' }}</td>
            <td>{{ item.created_at ? date(item.created_at) : '—' }}</td>
            <td>
              <button
                class="button"
                type="button"
                :disabled="!!busyKey"
                @click="toggleItem(dict, item)"
              >
                {{ item.enabled ? '停用' : '启用' }}
              </button>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-else class="sub">尚未添加任何选项，请先在上方输入框追加。</p>
    </section>
  </div>
</template>

<style scoped>
.dict-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}
.dict-add {
  display: flex;
  gap: 8px;
  align-items: center;
  margin-bottom: 8px;
}
.dict-add .form-control {
  flex: 1;
}
.dict-error {
  color: var(--el-color-danger, #c45656);
  margin: 4px 0 10px;
}
.dict-table {
  width: 100%;
  border-collapse: collapse;
  margin-top: 8px;
}
.dict-table th,
.dict-table td {
  text-align: left;
  padding: 8px 10px;
  border-bottom: 1px solid var(--border, #e5e7eb);
}
</style>
