<template>
  <div class="wbs">
    <div class="wbs-topbar">
      <button class="back" @click="close"><span class="ms ms-back"></span> Back</button>
      <span class="title">WorkItems</span>

      <select v-model="projectFilter" class="select" title="按项目过滤">
        <option :value="null">全部项目</option>
        <option v-for="p in state.wbs.projects" :key="p.id" :value="p.id">{{ p.name }}</option>
      </select>

      <button
        class="sched"
        :class="{ on: state.wbs.enabled }"
        :disabled="busy"
        :title="state.wbs.enabled ? '点击暂停派发（运行中的任务不被打断）' : '点击恢复派发'"
        @click="toggleScheduler"
      >
        {{ state.wbs.enabled ? '运行中 ●' : '已暂停' }}
      </button>

      <span
        class="concurrency"
        :class="{ full: autoFull }"
        :title="autoFull ? '已达 max_auto_sessions，排队中的 WI 会在有空位时派发' : '自动会话并发'"
      >
        自动会话 {{ auto.running }}/{{ auto.limit }}
      </span>

      <button class="primary" @click="openDialog(null)">
        <span class="ms ms-add"></span> WorkItem
      </button>

      <div class="tabs">
        <button :class="{ active: tab === 'table' }" @click="setTab('table')">主视图</button>
        <button :class="{ active: tab === 'tree' }" @click="setTab('tree')">树视图</button>
      </div>

      <span class="spacer"></span>
      <span class="sync" :title="`数据版本 ${state.wbs.version}`">已同步 {{ lastSync }}</span>
      <button class="reload" :disabled="state.wbs.loading" title="重新拉取" @click="reload">
        <span class="ms ms-schedule"></span>
      </button>
    </div>

    <div v-if="healthBanner" class="banner danger">
      <span class="banner-text">库状态：{{ healthBanner }}</span>
      <button class="banner-x" @click="healthDismissed = true"><span class="ms ms-close"></span></button>
    </div>
    <div v-if="state.wbs.error" class="banner danger">
      <span class="banner-text">{{ state.wbs.error }}</span>
    </div>

    <div class="wbs-main">
      <div class="wbs-left">
        <div class="filters">
          <span v-for="(f, i) in filters" :key="i" class="chip">
            <span class="chip-label">{{ filterLabel(f) }}</span>
            <button class="chip-x" title="移除" @click="removeFilter(i)"><span class="ms ms-close"></span></button>
          </span>
          <button class="chip-add" title="添加过滤器" @click="addOpen = !addOpen">
            <span class="ms ms-add"></span>
          </button>
          <div v-if="addOpen" class="add-panel">
            <select v-model="newType" class="select small">
              <option value="name">名称包含</option>
              <option value="status">状态</option>
              <option value="role">角色</option>
              <option value="project">项目</option>
            </select>
            <select v-if="newType === 'status'" v-model="newValue" class="select small">
              <option v-for="s in STATUSES" :key="s" :value="s">{{ s }}</option>
            </select>
            <select v-else-if="newType === 'project'" v-model="newValue" class="select small">
              <option v-for="p in state.wbs.projects" :key="p.id" :value="p.id">{{ p.name }}</option>
            </select>
            <input v-else v-model="newValue" class="input small" placeholder="值" @keyup.enter="addFilter" />
            <label class="neg" title="取反：保留不匹配的条目">
              <input v-model="newNegate" type="checkbox" />
              非
            </label>
            <button class="btn primary" :disabled="!newValue.trim()" @click="addFilter">添加</button>
            <button class="btn" @click="addOpen = false">取消</button>
          </div>
          <span class="count">{{ filtered.length }} / {{ state.wbs.items.length }}</span>
        </div>

        <div v-if="state.wbs.loading && !state.wbs.items.length" class="wbs-loading">loading&#8230;</div>
        <WbsTableView
          v-else-if="tab === 'table'"
          :items="filtered"
          :selected="state.wbsSelected"
          :busy="busy"
          :empty-text="emptyText"
          @select="selectItem"
          @cancel="cancelItem"
          @delete="deleteItem"
          @open-session="openSession"
        />
        <WbsTreeView
          v-else
          :items="filtered"
          :selected="state.wbsSelected"
          :busy="busy"
          :empty-text="emptyText"
          @select="selectItem"
          @cancel="cancelItem"
          @delete="deleteItem"
        />
      </div>

      <WbsTodoPanel
        :todo="state.wbs.todo"
        :busy="busy"
        :scheduler-enabled="state.wbs.enabled"
        @select="selectItem"
        @approve="approve"
        @reject="reject"
        @complete="complete"
        @cancel="cancelItem"
        @retry="retry"
        @open-session="openSession"
      />
    </div>

    <WbsDetailDrawer
      v-if="detail"
      :wi="detail"
      @close="detail = null"
      @changed="onChanged"
      @open-session="openSession"
      @select="selectItem"
      @add-detailed="openDetailedCreate"
    />

    <WbsItemDialog
      :open="dialogOpen"
      :parent-wi="dialogParent"
      :project-filter="projectFilter"
      @close="dialogOpen = false"
      @created="onCreated"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useStore } from '../store'
import type { WbsItem } from '../types'
import WbsTableView from './wbs/WbsTableView.vue'
import WbsTreeView from './wbs/WbsTreeView.vue'
import WbsTodoPanel from './wbs/WbsTodoPanel.vue'
import WbsDetailDrawer from './wbs/WbsDetailDrawer.vue'
import WbsItemDialog from './wbs/WbsItemDialog.vue'

const {
  state,
  loadWbs,
  loadWbsItem,
  selectSession,
  setWbsScheduler,
  cancelWbsItem,
  closeWbsItem,
  deleteWbsItem,
  reviewWbsItem,
  retryWbsItem,
} = useStore()

type FilterType = 'name' | 'status' | 'role' | 'project'

interface Filter {
  type: FilterType
  value: string
  /** Keep the items that do *not* match (「状态 ≠ CLS」 = 未完成的). */
  negate: boolean
}

const STATUSES = ['ASN', 'WRK', 'CLS', 'CAN']
const FILTER_KEY = 'trilobite.wbs.filters'
const TAB_KEY = 'trilobite.wbs.tab'

function loadFilters(): Filter[] {
  try {
    const raw = localStorage.getItem(FILTER_KEY)
    if (!raw) return []
    const parsed: unknown = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    return (parsed as Filter[]).filter(
      (f): f is Filter =>
        !!f &&
        typeof f === 'object' &&
        typeof f.type === 'string' &&
        typeof f.value === 'string',
    ).map((f) => ({ type: f.type, value: f.value, negate: f.negate === true }))
  } catch {
    return []
  }
}

function loadTab(): 'table' | 'tree' {
  return localStorage.getItem(TAB_KEY) === 'tree' ? 'tree' : 'table'
}

const tab = ref<'table' | 'tree'>(loadTab())
const filters = ref<Filter[]>(loadFilters())
const projectFilter = ref<string | null>(null)
const addOpen = ref(false)
const newType = ref<FilterType>('name')
const newValue = ref('')
const newNegate = ref(false)
const detail = ref<WbsItem | null>(null)
const dialogOpen = ref(false)
const dialogParent = ref<number | null>(null)
const busy = ref(false)
const healthDismissed = ref(false)
const lastSync = ref('—')

watch(
  filters,
  (f) => localStorage.setItem(FILTER_KEY, JSON.stringify(f)),
  { deep: true },
)

function setTab(next: 'table' | 'tree') {
  tab.value = next
  localStorage.setItem(TAB_KEY, next)
}

function close() {
  state.view = 'chat'
}

// Every store write ends with a full reload and a wbsTick bump; that and the
// poll are the only moments the panel's data can change.
watch(
  () => state.wbsTick,
  () => {
    const d = new Date()
    const p = (n: number) => String(n).padStart(2, '0')
    lastSync.value = `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
    // Keep the open drawer in step with a change made elsewhere (a worker
    // session, another tab).
    if (detail.value) {
      const fresh = state.wbs.items.find((i) => i.wi_number === detail.value?.wi_number)
      if (fresh && fresh.status !== detail.value.status) void refreshDetail(detail.value.wi_number)
    }
  },
  { immediate: true },
)

onMounted(() => {
  void loadWbs()
})

const auto = computed(() => state.wbs.state?.auto_sessions ?? { running: 0, limit: 0, queued: 0 })
const autoFull = computed(() => auto.value.limit > 0 && auto.value.running >= auto.value.limit)

const healthBanner = computed(() => {
  const health = state.wbs.dbHealth
  if (!health || health.status === 'ok' || healthDismissed.value) return ''
  return health.detail || health.status
})

const emptyText = computed(() =>
  state.wbs.items.length
    ? '没有匹配的 WorkItem（检查过滤器）'
    : '还没有 WorkItem，点 [+ WorkItem] 新建',
)

const filtered = computed<WbsItem[]>(() => {
  let rows = state.wbs.items
  if (projectFilter.value) rows = rows.filter((i) => i.project_id === projectFilter.value)
  for (const f of filters.value) {
    const v = f.value.trim()
    if (!v) continue
    const lower = v.toLowerCase()
    rows = rows.filter((item) => {
      let hit: boolean
      switch (f.type) {
        case 'name':
          hit = item.name.toLowerCase().includes(lower)
          break
        case 'status':
          hit = item.status === v.toUpperCase()
          break
        case 'role':
          hit = (item.role ?? '').toLowerCase() === lower
          break
        case 'project':
          hit = item.project_id === v || (item.project_name ?? '').toLowerCase() === lower
          break
        default:
          hit = true
      }
      return f.negate ? !hit : hit
    })
  }
  return rows
})

function filterLabel(f: Filter): string {
  const names: Record<FilterType, string> = {
    name: '名称包含',
    status: '状态',
    role: '角色',
    project: '项目',
  }
  let value = f.value
  if (f.type === 'project') {
    value = state.wbs.projects.find((p) => p.id === f.value)?.name ?? f.value
  }
  if (!f.negate) return `${names[f.type]} ${value}`
  return f.type === 'name' ? `名称不含 ${value}` : `${names[f.type]} ≠ ${value}`
}

function addFilter() {
  const value = newValue.value.trim()
  if (!value) return
  filters.value = [...filters.value, { type: newType.value, value, negate: newNegate.value }]
  newValue.value = ''
  newNegate.value = false
  addOpen.value = false
}

function removeFilter(index: number) {
  filters.value = filters.value.filter((_, i) => i !== index)
}

async function reload() {
  await loadWbs()
}

async function toggleScheduler() {
  if (busy.value) return
  busy.value = true
  try {
    await setWbsScheduler(!state.wbs.enabled)
  } catch (e) {
    alert(e instanceof Error ? e.message : String(e))
  } finally {
    busy.value = false
  }
}

async function refreshDetail(wi: number) {
  try {
    detail.value = await loadWbsItem(wi)
  } catch {
    detail.value = null
  }
}

async function selectItem(wi: number) {
  await refreshDetail(wi)
}

function onChanged() {
  // The store already refetched the list; pull the drawer's detail too.
  if (detail.value) void refreshDetail(detail.value.wi_number)
}

function openSession(sessionId: string) {
  detail.value = null
  void selectSession(sessionId)
}

// "添加子任务（详细）": close the drawer so the dialog is not layered on top
// of it, then open the regular create dialog with this WI as the parent -- that
// is the only path that can add a decomposition node (children of children).
function openDetailedCreate(wi: number) {
  detail.value = null
  openDialog(wi)
}

function openDialog(parent: number | null) {
  dialogParent.value = parent
  dialogOpen.value = true
}

async function onCreated(rootWi: number) {
  dialogOpen.value = false
  await loadWbs()
  await refreshDetail(rootWi)
}

async function withBusy(fn: () => Promise<unknown>, confirmText?: string): Promise<void> {
  if (busy.value) return
  if (confirmText && !confirm(confirmText)) return
  busy.value = true
  try {
    await fn()
  } catch (e) {
    alert(e instanceof Error ? e.message : String(e))
  } finally {
    busy.value = false
  }
}

function cancelItem(wi: number) {
  const item = state.wbs.items.find((i) => i.wi_number === wi)
  const label = item ? `${item.display}「${item.name}」` : `WI${wi}`
  void withBusy(() => cancelWbsItem(wi), `取消 ${label}？未完成的子任务会一起取消。`)
}

function deleteItem(wi: number) {
  const item = state.wbs.items.find((i) => i.wi_number === wi)
  const label = item ? `${item.display}「${item.name}」` : `WI${wi}`
  void withBusy(
    () => deleteWbsItem(wi),
    `递归删除 ${label} 及其子树？\n已完成的任务也会一起删除，工作项的历史随之消失。`,
  )
}

function complete(wi: number) {
  void withBusy(() => closeWbsItem(wi))
}

function retry(wi: number) {
  void withBusy(() => retryWbsItem(wi))
}

function approve(wi: number) {
  const notes = prompt('通过备注（可空）')
  if (notes === null) return
  void withBusy(() => reviewWbsItem(wi, true, notes || undefined))
}

function reject(wi: number) {
  const notes = prompt('驳回原因（必填）：将复制上一评审之后的任务段作为下一轮迭代，后续任务序号顺延')
  if (notes === null) return
  if (!notes.trim()) {
    alert('驳回必须填写原因')
    return
  }
  void withBusy(() => reviewWbsItem(wi, false, notes.trim()))
}
</script>

<style scoped>
.wbs {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-width: 0;
  height: 100%;
  background: var(--bg);
}
.wbs-topbar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 12px;
  border-bottom: 1px solid var(--border);
  background: var(--bg-panel);
  flex-wrap: wrap;
  flex-shrink: 0;
}
.back {
  background: var(--bg-widget);
  color: var(--text);
  border: none;
  border-radius: 3px;
  padding: 4px 10px;
  cursor: pointer;
  font-size: 12px;
  font-family: inherit;
}
.back:hover {
  background: var(--bg-widget-hover);
}
.title {
  font-size: 13px;
  font-weight: 600;
  color: var(--accent-text);
}
.select {
  background: var(--bg-input);
  border: 1px solid var(--border-strong);
  color: var(--text);
  border-radius: 3px;
  padding: 3px 6px;
  font-size: 12px;
  font-family: inherit;
}
.select.small {
  font-size: 11px;
  padding: 2px 6px;
}
.sched {
  background: var(--bg-widget);
  border: 1px solid var(--border-widget);
  color: var(--text-muted);
  border-radius: 3px;
  padding: 3px 10px;
  font-size: 11px;
  font-family: inherit;
  cursor: pointer;
  white-space: nowrap;
}
.sched.on {
  color: var(--success);
  border-color: var(--chip-green-bg);
  background: var(--chip-green-bg);
}
.sched:hover:not(:disabled) {
  filter: brightness(1.15);
}
.sched:disabled {
  opacity: 0.5;
  cursor: default;
}
.concurrency {
  font-size: 11px;
  color: var(--text-muted);
  padding: 2px 6px;
  border-radius: 3px;
  background: var(--bg-inset);
  white-space: nowrap;
}
.concurrency.full {
  color: var(--amber);
  background: var(--chip-amber-bg);
}
.primary {
  display: flex;
  align-items: center;
  gap: 4px;
  background: var(--accent);
  border: 1px solid var(--accent);
  color: var(--text-contrast);
  border-radius: 3px;
  padding: 3px 10px;
  font-size: 12px;
  font-family: inherit;
  cursor: pointer;
}
.primary:hover {
  background: var(--accent-hover);
}
.primary .ms {
  font-size: 14px;
}
.tabs {
  display: flex;
  border: 1px solid var(--border-widget);
  border-radius: 3px;
  overflow: hidden;
}
.tabs button {
  background: var(--bg-inset);
  color: var(--text);
  border: none;
  border-left: 1px solid var(--border-widget);
  padding: 3px 12px;
  cursor: pointer;
  font-size: 12px;
  font-family: inherit;
}
.tabs button:first-child {
  border-left: none;
}
.tabs button:hover:not(.active) {
  background: var(--bg-widget);
}
.tabs button.active {
  background: var(--accent);
  color: var(--text-contrast);
  font-weight: 600;
}
.spacer {
  flex: 1;
}
.sync {
  font-size: 10px;
  color: var(--text-ghost);
  white-space: nowrap;
}
.reload {
  background: none;
  border: 1px solid var(--border-widget);
  color: var(--text-muted);
  border-radius: 3px;
  padding: 2px 6px;
  cursor: pointer;
  font-size: 13px;
}
.reload:hover:not(:disabled) {
  color: var(--text-bright);
  background: var(--bg-widget);
}
.reload:disabled {
  opacity: 0.5;
  cursor: default;
}
.banner {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 5px 12px;
  font-size: 12px;
  flex-shrink: 0;
}
.banner.danger {
  background: var(--danger-wash);
  color: var(--danger-text);
  border-bottom: 1px solid var(--danger-border);
}
.banner-text {
  flex: 1;
  word-break: break-word;
}
.banner-x {
  background: none;
  border: none;
  color: inherit;
  cursor: pointer;
  font-size: 13px;
  padding: 0 2px;
}
.wbs-main {
  flex: 1;
  min-height: 0;
  display: flex;
}
.wbs-left {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.filters {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  border-bottom: 1px solid var(--border-faint);
  background: var(--bg-panel);
  flex-wrap: wrap;
  flex-shrink: 0;
}
.chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  background: var(--chip-blue-bg);
  color: var(--accent-soft);
  border-radius: 10px;
  padding: 1px 4px 1px 9px;
  font-size: 11px;
}
.chip-x {
  background: none;
  border: none;
  color: inherit;
  cursor: pointer;
  font-size: 11px;
  padding: 0;
  opacity: 0.7;
}
.chip-x:hover {
  opacity: 1;
}
.add-panel .neg {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
  color: var(--text-muted);
  cursor: pointer;
  user-select: none;
}
.chip-add {
  background: var(--bg-inset);
  border: 1px dashed var(--border-widget);
  color: var(--text-muted);
  border-radius: 10px;
  padding: 0 6px;
  cursor: pointer;
  font-size: 13px;
  line-height: 16px;
}
.chip-add:hover {
  color: var(--text-bright);
  border-color: var(--accent-focus);
}
.add-panel {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 3px 6px;
  background: var(--bg-inset);
  border: 1px solid var(--border-widget);
  border-radius: 3px;
}
.input.small {
  background: var(--bg-input);
  border: 1px solid var(--border-strong);
  color: var(--text);
  border-radius: 3px;
  padding: 2px 6px;
  font-size: 11px;
  font-family: inherit;
  width: 120px;
}
.input.small:focus {
  outline: none;
  border-color: var(--accent-focus);
}
.btn {
  background: var(--bg-widget);
  border: 1px solid var(--border-widget);
  color: var(--text);
  border-radius: 3px;
  padding: 2px 8px;
  font-size: 11px;
  font-family: inherit;
  cursor: pointer;
}
.btn.primary {
  background: var(--accent);
  border-color: var(--accent);
  color: var(--text-contrast);
}
.btn.primary:hover:not(:disabled) {
  background: var(--accent-hover);
}
.btn:disabled {
  opacity: 0.45;
  cursor: default;
}
.count {
  margin-left: auto;
  font-size: 10px;
  color: var(--text-ghost);
}
.wbs-loading {
  padding: 20px;
  color: var(--text-ghost);
  font-size: 12px;
}
@media (max-width: 900px) {
  .wbs-main {
    flex-direction: column;
  }
}
</style>
