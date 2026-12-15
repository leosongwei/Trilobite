<template>
  <div class="wbs">
    <div class="wbs-topbar">
      <button class="back" @click="close"><span class="ms ms-back"></span> Back</button>
      <span class="title">WorkItems</span>

      <select v-model="projectFilter" class="select" title="Filter by project">
        <option :value="null">All projects</option>
        <option v-for="p in state.wbs.projects" :key="p.id" :value="p.id">{{ p.name }}</option>
      </select>

      <button
        class="sched"
        :class="{ on: state.wbs.enabled }"
        :disabled="busy"
        :title="state.wbs.enabled ? 'Pause dispatching (running tasks are not interrupted)' : 'Resume dispatching'"
        @click="toggleScheduler"
      >
        {{ state.wbs.enabled ? 'Running ●' : 'Paused' }}
      </button>

      <span
        class="concurrency"
        :class="{ full: autoFull }"
        :title="autoFull ? 'max_auto_sessions reached; queued WIs dispatch when a slot frees up' : 'Auto session concurrency'"
      >
        Auto sessions {{ auto.running }}/{{ auto.limit }}
      </span>

      <button class="primary" @click="openDialog(null)">
        <span class="ms ms-add"></span> WorkItem
      </button>

      <div class="tabs">
        <button :class="{ active: tab === 'table' }" @click="setTab('table')">Table</button>
        <button :class="{ active: tab === 'tree' }" @click="setTab('tree')">Tree</button>
      </div>

      <span class="spacer"></span>
      <span class="sync" :title="`data version ${state.wbs.version}`">synced {{ lastSync }}</span>
      <button class="reload" :disabled="state.wbs.loading" title="Reload" @click="reload">
        <span class="ms ms-schedule"></span>
      </button>
    </div>

    <div v-if="healthBanner" class="banner danger">
      <span class="banner-text">Library status: {{ healthBanner }}</span>
      <button class="banner-x" @click="healthDismissed = true"><span class="ms ms-close"></span></button>
    </div>
    <div v-if="state.wbs.error" class="banner danger">
      <span class="banner-text">{{ state.wbs.error }}</span>
    </div>

    <div class="wbs-main">
      <div class="wbs-left">
        <div class="filters">
          <div class="filter-row presets-row">
            <span class="row-label">presets:</span>
            <span v-for="(preset, pi) in presets" :key="pi" class="preset">
              <span class="bracket">[</span>
              <span v-for="(f, fi) in preset" :key="fi" class="chip chip-preset">{{ chipLabel(f) }}</span>
              <button
                class="preset-act apply"
                title="Apply this preset (replaces the current filter group)"
                @click="applyPreset(pi)"
              ><span class="ms ms-check"></span></button>
              <button class="preset-act" title="Delete this preset" @click="deletePreset(pi)">
                <span class="ms ms-close"></span>
              </button>
              <span class="bracket">]</span>
            </span>
          </div>
          <div class="filter-row">
            <span v-for="(f, i) in filters" :key="i" class="chip">
              <span class="chip-label">{{ chipLabel(f) }}</span>
              <button class="chip-x" title="Remove" @click="removeFilter(i)"><span class="ms ms-close"></span></button>
            </span>
            <button class="chip-add" title="Add filter" @click="addOpen = !addOpen">
              <span class="ms ms-add"></span>
            </button>
            <div v-if="addOpen" class="add-panel">
              <select v-model="newType" class="select small">
                <option value="name">Name contains</option>
                <option value="status">Status</option>
                <option value="role">Role</option>
                <option value="project">Project</option>
                <option value="activity">Last activity</option>
              </select>
              <select v-if="newType === 'status'" v-model="newValue" class="select small">
                <option v-for="s in STATUSES" :key="s" :value="s">{{ s }}</option>
              </select>
              <select v-else-if="newType === 'project'" v-model="newValue" class="select small">
                <option v-for="p in state.wbs.projects" :key="p.id" :value="p.id">{{ p.name }}</option>
              </select>
              <template v-else-if="newType === 'activity'">
                <input
                  v-model="newDuration"
                  class="input small duration"
                  type="number"
                  min="1"
                  placeholder="Within"
                  title="Duration of the window: keep items active within the last…"
                  @keyup.enter="addFilter"
                />
                <select v-model="newUnit" class="select small" title="Unit of the duration">
                  <option v-for="u in ACTIVITY_UNITS" :key="u.value" :value="u.value">{{ u.label }}</option>
                </select>
              </template>
              <input v-else v-model="newValue" class="input small" placeholder="Value" @keyup.enter="addFilter" />
              <label class="neg" title="Invert: keep the items that do not match">
                <input v-model="newNegate" type="checkbox" />
                Not
              </label>
              <button class="btn primary" :disabled="!canAdd" @click="addFilter">Add</button>
              <button class="btn" @click="addOpen = false">Cancel</button>
            </div>
            <span class="count">{{ filtered.length }} / {{ state.wbs.items.length }}</span>
            <button
              class="save-preset"
              :disabled="!filters.length || presetSaved"
              :title="presetSaved ? 'This filter group is already a preset' : 'Save the current filter group as a preset'"
              @click="savePreset"
            >
              <span class="ms ms-save"></span>
            </button>
          </div>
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
import { getWbsFilters, setWbsFilters, type WbsListFilter } from '../api'
import type { WbsItem } from '../types'
import WbsTableView from './wbs/WbsTableView.vue'
import WbsTreeView from './wbs/WbsTreeView.vue'
import WbsTodoPanel from './wbs/WbsTodoPanel.vue'
import WbsDetailDrawer from './wbs/WbsDetailDrawer.vue'
import WbsItemDialog from './wbs/WbsItemDialog.vue'
import {
  ACTIVITY_UNITS,
  FILTER_TYPES,
  filterLabel,
  matchesFilters,
  parseActivityDuration,
  STATUSES,
  type ActivityUnit,
  type Filter,
  type FilterType,
} from './wbs/itemFilter'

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

const TAB_KEY = 'trilobite.wbs.tab'

/** Keep only well-formed conditions; anything else the server sent is dropped. */
function normalizeFilters(raw: unknown): Filter[] {
  if (!Array.isArray(raw)) return []
  return (raw as WbsListFilter[])
    .filter(
      (f): f is WbsListFilter =>
        !!f &&
        typeof f === 'object' &&
        typeof f.value === 'string' &&
        FILTER_TYPES.includes(f.type as FilterType),
    )
    .map((f) => ({ type: f.type as FilterType, value: f.value, negate: f.negate === true }))
}

function loadTab(): 'table' | 'tree' {
  return localStorage.getItem(TAB_KEY) === 'tree' ? 'tree' : 'table'
}

const tab = ref<'table' | 'tree'>(loadTab())
const filters = ref<Filter[]>([])
const presets = ref<Filter[][]>([])
const projectFilter = ref<string | null>(null)
const addOpen = ref(false)
const newType = ref<FilterType>('name')
const newValue = ref('')
const newDuration = ref('1')
const newUnit = ref<ActivityUnit>('d')
const newNegate = ref(false)
const detail = ref<WbsItem | null>(null)
const dialogOpen = ref(false)
const dialogParent = ref<number | null>(null)
const busy = ref(false)
const healthDismissed = ref(false)
const lastSync = ref('—')

// The active group and the presets live in the wbs db, so every browser tab
// and every restart starts from the same list.
let savedSnapshot = ''

function filtersSnapshot(): string {
  return JSON.stringify({ active: filters.value, presets: presets.value })
}

async function loadFiltersFromDb() {
  try {
    const saved = await getWbsFilters()
    filters.value = normalizeFilters(saved.active)
    presets.value = (saved.presets ?? []).map(normalizeFilters)
  } catch {
    // The panel still works without saved filters.
  }
  savedSnapshot = filtersSnapshot()
}

function persistFilters() {
  const snap = filtersSnapshot()
  if (snap === savedSnapshot) return
  savedSnapshot = snap
  void setWbsFilters({ active: filters.value, presets: presets.value }).catch(() => {
    savedSnapshot = '' // let the next change retry
  })
}

watch([filters, presets], persistFilters, { deep: true })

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

// Another view (the current session's WI banner) asked for a WI: show its
// detail and consume the request so the same click works again later.
watch(
  () => state.wbsFocusWi,
  (wi) => {
    if (wi == null) return
    state.wbsFocusWi = null
    void refreshDetail(wi)
  },
  { immediate: true },
)

onMounted(() => {
  void loadWbs()
  void loadFiltersFromDb()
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
    ? 'No matching WorkItem (check the filters)'
    : 'No WorkItems yet -- use [+ WorkItem] to create one',
)

const filtered = computed<WbsItem[]>(() => {
  let rows = state.wbs.items
  if (projectFilter.value) rows = rows.filter((i) => i.project_id === projectFilter.value)
  return rows.filter((item) => matchesFilters(item, filters.value))
})

function chipLabel(f: Filter): string {
  return filterLabel(f, (id) => state.wbs.projects.find((p) => p.id === id)?.name)
}

/** The value a condition of the current type would be created with. */
const newFilterValue = computed(() =>
  newType.value === 'activity' ? `${newDuration.value}${newUnit.value}` : newValue.value.trim(),
)

const canAdd = computed(() =>
  newType.value === 'activity'
    ? parseActivityDuration(newFilterValue.value) !== null
    : !!newFilterValue.value,
)

function addFilter() {
  const value = newFilterValue.value
  if (!canAdd.value) return
  filters.value = [...filters.value, { type: newType.value, value, negate: newNegate.value }]
  newValue.value = ''
  newNegate.value = false
  addOpen.value = false
}

function removeFilter(index: number) {
  filters.value = filters.value.filter((_, i) => i !== index)
}

const presetSaved = computed(() =>
  presets.value.some((p) => JSON.stringify(p) === JSON.stringify(filters.value)),
)

function applyPreset(index: number) {
  filters.value = presets.value[index].map((f) => ({ ...f }))
}

function deletePreset(index: number) {
  presets.value = presets.value.filter((_, i) => i !== index)
}

function savePreset() {
  if (!filters.value.length || presetSaved.value) return
  presets.value = [...presets.value, filters.value.map((f) => ({ ...f }))]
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

// "Add subtask (detailed)": close the drawer so the dialog is not layered on top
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
  const label = item ? `${item.display} "${item.name}"` : `WI${wi}`
  void withBusy(() => cancelWbsItem(wi), `Cancel ${label}? Unfinished subtasks are cancelled with it.`)
}

function deleteItem(wi: number) {
  const item = state.wbs.items.find((i) => i.wi_number === wi)
  const label = item ? `${item.display} "${item.name}"` : `WI${wi}`
  void withBusy(
    () => deleteWbsItem(wi),
    `Delete ${label} and its subtree?\nCompleted tasks go too, and the work-item history disappears with them.`,
  )
}

function complete(wi: number) {
  void withBusy(() => closeWbsItem(wi))
}

function retry(wi: number) {
  void withBusy(() => retryWbsItem(wi))
}

function approve(wi: number) {
  const notes = prompt('Approval note (optional)')
  if (notes === null) return
  void withBusy(() => reviewWbsItem(wi, true, notes || undefined))
}

function reject(wi: number) {
  const notes = prompt('Rejection reason (required): the tasks since the last review are copied as the next iteration and later seqs shift down')
  if (notes === null) return
  if (!notes.trim()) {
    alert('A rejection needs a reason')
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
  flex-direction: column;
  gap: 4px;
  padding: 5px 10px;
  border-bottom: 1px solid var(--border-faint);
  background: var(--bg-panel);
  flex-shrink: 0;
}
.filter-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.row-label {
  font-size: 10px;
  color: var(--text-ghost);
  letter-spacing: 0.04em;
}
.preset {
  display: inline-flex;
  align-items: center;
  gap: 3px;
}
.bracket {
  font-size: 11px;
  color: var(--text-ghost);
}
.preset-act {
  background: none;
  border: none;
  color: var(--text-ghost);
  cursor: pointer;
  font-size: 14px;
  line-height: 1;
  padding: 0 1px;
  display: inline-flex;
  align-items: center;
}
.preset-act.apply {
  color: var(--green, #4caf72);
}
.preset-act:hover {
  filter: brightness(1.3);
}
.save-preset {
  background: var(--bg-widget);
  border: 1px solid var(--border-widget);
  color: var(--text-muted);
  border-radius: 3px;
  padding: 2px 5px;
  font-size: 13px;
  line-height: 1;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
}
.save-preset:hover:not(:disabled) {
  color: var(--accent);
}
.save-preset:disabled {
  opacity: 0.4;
  cursor: default;
}
.chip.chip-preset {
  background: var(--bg-inset);
  color: var(--text-muted);
  padding: 1px 8px;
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
.add-panel .input.small {
  width: 120px;
}
.add-panel .input.duration {
  width: 64px;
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
  /* The table/tree pane is the scrolling one; the todo panel below it sizes
     to its content (see WbsTodoPanel). */
  .wbs-left {
    min-height: 0;
  }

  /* Left to wrap on its own the toolbar breaks into a cramped jumble of
     half-filled lines. Reorder it into two deliberate rows -- actions on top,
     status/filter controls below -- and drop the labels that only add noise
     there (the view title above the Back button, the sync timestamp). The
     document order still rules on wider screens. */
  .wbs-topbar > * {
    order: 7; /* second row (status / filter group) by default */
  }
  .back {
    order: 1;
  }
  .title {
    display: none;
  }
  .tabs {
    order: 3;
  }
  .spacer {
    order: 4;
  }
  .primary {
    order: 5;
  }
  /* Zero-height full-width item: forces the wrap between the two rows. */
  .wbs-topbar::after {
    content: '';
    order: 6;
    flex: 0 0 100%;
    height: 0;
  }
  .sync {
    display: none;
  }
  .reload {
    order: 9;
    margin-left: auto;
  }
  /* The filter editor is one long row (field select, value, Not, Add,
     Cancel): let it wrap so Add stays reachable. */
  .add-panel {
    flex-wrap: wrap;
  }
  .add-panel .select.small,
  .add-panel .input.small {
    flex: 1 1 120px;
    width: auto;
    min-width: 0;
  }
}

/* Phone widths: shrink the toolbar controls so both rows fit side by side. */
@media (max-width: 768px) {
  .wbs-topbar {
    gap: 6px 4px;
    padding: 6px 8px;
  }
  .tabs button {
    padding: 3px 10px;
  }
  .select {
    font-size: 11px;
    padding: 2px 4px;
  }
  .sched {
    font-size: 10px;
    padding: 2px 8px;
  }
  .concurrency {
    font-size: 10px;
    padding: 1px 3px;
  }
}
</style>
