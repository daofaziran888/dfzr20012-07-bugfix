<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <div class="table-scroll"><table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr
          v-for="row in rows"
          :key="String(row.id)"
          :data-testid="`row-${row.id}`"
          :data-status="String(row.status)"
        >
          <td v-for="column in meta.fields" :key="column">
            {{ row[column] ?? '—' }}
            <span
              v-if="column === '备注说明' && isMergedDraft(row)"
              class="tag tag-muted"
              :data-testid="`merged-${row.id}`"
            >重复草稿已合并</span>
          </td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <button
              v-for="action in availableActions(row)"
              :key="action"
              class="link"
              type="button"
              :data-testid="`action-${row.id}-${action}`"
              @click="runAction(action, row)"
            >
              {{ action }}
            </button>
            <button
              v-if="supportsReceipt"
              class="link"
              type="button"
              :data-testid="`receipt-${row.id}`"
              @click="showReceipt(row)"
            >
              查看回执
            </button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table></div>

    <section
      v-if="receipt"
      class="receipt"
      data-testid="action-receipt"
      aria-live="polite"
    >
      <header class="receipt-head">
        <strong>建议办理回执</strong>
        <span class="receipt-conclusion">{{ receiptHeadline }}</span>
      </header>
      <dl class="receipt-grid">
        <template v-if="receipt.replacement_code || receipt.replacement_id">
          <dt>办理建议</dt>
          <dd :data-testid="`receipt-replacement-${receipt.replacement_id}`">
            {{ receipt.replacement_code || `#${receipt.replacement_id}` }}
          </dd>
        </template>
        <template v-if="receipt.dispatch_id">
          <dt>派发批次</dt>
          <dd>{{ receipt.dispatch_id }}</dd>
        </template>
        <template v-if="receipt.replacement_status">
          <dt>建议状态</dt>
          <dd>{{ statusLabel(receipt.replacement_status) }}</dd>
        </template>
        <template v-if="receipt.approval_code">
          <dt>受理审批</dt>
          <dd :data-testid="`receipt-approval-${receipt.approval_code}`">
            {{ receipt.approval_code }}（{{ receipt.approval_conclusion || receipt.approval_status }}）
          </dd>
        </template>
        <template v-if="receipt.original && receipt.current && receipt.original.replacement_id !== receipt.current.replacement_id">
          <dt>原建议</dt>
          <dd :data-testid="`receipt-original-${receipt.original.replacement_id}`">
            {{ receipt.original.replacement_code }}（{{ receipt.original.conclusion }}）
          </dd>
        </template>
      </dl>
      <button class="link" type="button" data-testid="receipt-dismiss" @click="closeReceipt">
        收起回执
      </button>
    </section>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="createValues[field]" :data-testid="`create-${field}`" :required="meta.fields.slice(0, 3).includes(field)" />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  createEntry,
  downloadEntries,
  fetchReceipt,
  listEntries,
  moduleMeta,
  runAction as applyAction,
} from '@/api/backend-service'
import type { ActionReceipt, EntryRow } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})
const receipt = ref<ActionReceipt | null>(null)
// 只有风险登记和修正建议两个模块有跨模块派发，才有办理回执。
const supportsReceipt = ['risk_entry', 'replacement'].includes(meta.key)
const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((row) => row.status === meta.statuses[1]).length },
  {
    label: meta.metrics[2],
    value: rows.value.filter((row) => row.status === (meta.statuses.includes('已确认') ? '已确认' : meta.statuses[meta.statuses.length - 1])).length,
  },
])
const statusSummary = computed(() =>
  meta.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)
const receiptHeadline = computed(() => {
  if (!receipt.value) return ''
  const conclusion = receipt.value.conclusion
    ?? receipt.value.approval_conclusion
    ?? ''
  const code = receipt.value.replacement_code || `#${receipt.value.replacement_id ?? ''}`
  return conclusion ? `${code}：${conclusion}` : code
})

function resetFilters() {
  filters.value = {}
  void reload()
}

function closeReceipt() {
  receipt.value = null
}

function isMergedDraft(row: EntryRow) {
  return row.status === '已撤回' && String(row.备注说明 ?? '').includes('重复派发已合并')
}

function statusLabel(status: string) {
  if (status === '已确认') return '已确认（已采纳）'
  if (status === '已撤回') return '已撤回'
  return status
}

function availableActions(row: EntryRow) {
  // 已撤回的建议不能再派生新动作，只能查看回执。
  if (meta.key === 'replacement' && row.status === '已撤回') return []
  return meta.actions.filter((action) => {
    if (action === '重新核对' && row.status === '已撤回') return false
    if (action === '采纳建议' && row.status === '已确认') return false
    if (action === '撤回记录' && row.status === '已撤回') return false
    return true
  })
}

async function exportRows() {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((field) => [field, '']))
  errorMessage.value = ''
  showCreate.value = true
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '登记失败'
  } finally {
    creating.value = false
  }
}

async function runAction(action: string, row: EntryRow) {
  errorMessage.value = ''
  try {
    const result = await applyAction(meta.key, Number(row.id), action)
    if (!result.ok) throw new Error(result.message)
    // 办理回执由后端按“实际派发/受理的记录”返回，页面不再按名称猜是哪条建议。
    receipt.value = result.receipt ?? (await fetchReceipt(meta.key, Number(row.id)))
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  }
}

async function showReceipt(row: EntryRow) {
  errorMessage.value = ''
  try {
    receipt.value = await fetchReceipt(meta.key, Number(row.id))
    if (!receipt.value) errorMessage.value = '该条记录暂无办理回执'
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '办理回执读取失败'
  }
}

let requestNumber = 0
async function reload() {
  const current = ++requestNumber
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    if (current !== requestNumber) return
    rows.value = payload.items
    total.value = payload.total
  } catch (error) {
    if (current === requestNumber) errorMessage.value = error instanceof Error ? error.message : '业务列表读取失败'
  }
}

onMounted(reload)
</script>
