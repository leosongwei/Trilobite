<template>
  <div class="wbs-table-wrap">
    <table v-if="sorted.length" class="wbs-table">
      <thead>
        <tr>
          <th class="col-wi sortable" @click="sortBy('wi_number')">
            WI<span class="sort-mark">{{ mark('wi_number') }}</span>
          </th>
          <th class="col-name">Name</th>
          <th class="col-role">Role</th>
          <th class="col-status sortable" @click="sortBy('status')">
            Status<span class="sort-mark">{{ mark('status') }}</span>
          </th>
          <th class="col-seq sortable" @click="sortBy('sequence_num')">
            Seq<span class="sort-mark">{{ mark('sequence_num') }}</span>
          </th>
          <th class="col-project">Project</th>
          <th class="col-session">Session</th>
          <th class="col-time">Updated</th>
          <th class="col-actions"></th>
        </tr>
      </thead>
      <tbody>
        <tr
          v-for="item in sorted"
          :key="item.wi_number"
          class="wbs-row"
          :class="{
            parallel: item.parallel_peers.length > 0,
            selected: item.wi_number === selected,
            working: isWorking(item),
            attention: !!item.attention,
            todo: isTodo(item),
          }"
          @click="emit('select', item.wi_number)"
        >
          <td class="col-wi mono">{{ item.display }}</td>
          <td class="col-name">
            <span class="name-text" :title="item.description || item.name">{{ item.name }}</span>
            <span v-if="!item.is_atomic" class="decomposed" title="Grouped node, not executable">grouped</span>
            <span v-if="item.is_review_wi" class="review-mark" title="Review WI">review</span>
            <span
              v-if="item.depends_on?.length"
              class="dep-mark"
              :title="depTitle(item)"
            >
              {{ item.depends_on.length }} prereq
            </span>
          </td>
          <td class="col-role">{{ roleLabel(item) }}</td>
          <td class="col-status">
            <WbsStatusBadge :status="item.status" :review-result="item.review_result" :attention="item.attention" />
          </td>
          <td class="col-seq mono">
            <span v-if="item.parallel_peers.length" class="parallel-mark" title="Runs in parallel with the same seq">∥</span>
            {{ item.sequence_num ?? '-' }}
          </td>
          <td class="col-project">{{ item.project_name || '-' }}</td>
          <td class="col-session">
            <button
              v-if="item.sessions.length"
              class="session-link"
              :title="`Jump to session ${item.sessions[0].session_id}`"
              @click.stop="emit('openSession', item.sessions[0].session_id)"
            >
              {{ item.sessions[0].state }}
            </button>
            <span v-else class="muted">-</span>
          </td>
          <td class="col-time mono">{{ fmtTime(item.updated_at) }}</td>
          <td class="col-actions">
            <button class="row-btn" title="Details" @click.stop="emit('select', item.wi_number)">
              <span class="ms ms-description"></span>
            </button>
            <button
              v-if="isTerminal(item)"
              class="row-btn danger text"
              title="Delete recursively (including completed subtasks)"
              :disabled="busy"
              @click.stop="emit('delete', item.wi_number)"
            >
              Delete
            </button>
            <button
              v-else
              class="row-btn danger"
              title="Cancel WI"
              :disabled="busy"
              @click.stop="emit('cancel', item.wi_number)"
            >
              <span class="ms ms-close"></span>
            </button>
          </td>
        </tr>
      </tbody>
    </table>
    <div v-else class="wbs-empty">{{ emptyText }}</div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import type { WbsItem } from '../../types'
import WbsStatusBadge from './WbsStatusBadge.vue'

const props = withDefaults(
  defineProps<{
    items: WbsItem[]
    selected?: number | null
    busy?: boolean
    emptyText?: string
  }>(),
  { selected: null, busy: false, emptyText: 'No matching WorkItem' },
)

const emit = defineEmits<{
  select: [wi: number]
  cancel: [wi: number]
  delete: [wi: number]
  openSession: [sessionId: string]
}>()

/** Why a WI with prerequisites is not running yet. */
function depTitle(item: WbsItem): string {
  const all = (item.depends_on ?? []).map((d) => `WI${String(d).padStart(5, '0')}`)
  const pending = (item.pending_deps ?? []).map((d) => `WI${String(d).padStart(5, '0')}`)
  const head = `Prerequisites: ${all.join(', ')}`
  return pending.length ? `${head}\nNot done yet: ${pending.join(', ')}` : head
}

/** A closed item can no longer be cancelled -- it gets a delete action instead. */
function isTerminal(item: WbsItem): boolean {
  return item.status === 'CLS' || item.status === 'CAN'
}

type SortKey = 'wi_number' | 'sequence_num' | 'status'

const sortKey = ref<SortKey>('wi_number')
const sortDir = ref<'asc' | 'desc'>('desc')

function sortBy(key: SortKey) {
  if (sortKey.value === key) {
    sortDir.value = sortDir.value === 'asc' ? 'desc' : 'asc'
  } else {
    sortKey.value = key
    // Item ids and sequence numbers are most useful newest/largest first;
    // status reads alphabetically (ASN → CAN → CLS → WRK).
    sortDir.value = key === 'status' ? 'asc' : 'desc'
  }
}

function mark(key: SortKey): string {
  if (sortKey.value !== key) return ''
  return sortDir.value === 'asc' ? '▲' : '▼'
}

const sorted = computed<WbsItem[]>(() => {
  const dir = sortDir.value === 'asc' ? 1 : -1
  const rows = [...props.items]
  rows.sort((a, b) => {
    let cmp = 0
    if (sortKey.value === 'status') cmp = a.status.localeCompare(b.status)
    // Top-level items carry no sequence number: they sort as the first grade.
    else cmp = (a[sortKey.value] ?? 0) - (b[sortKey.value] ?? 0)
    // wi_number keeps the order total (parallel peers share a sequence_num).
    return cmp * dir || b.wi_number - a.wi_number
  })
  return rows
})

// A user-owned item is waiting for a human: mark the row like the to-do list.
function isTodo(item: WbsItem): boolean {
  return item.role === 'user' && item.status !== 'CAN' && item.status !== 'CLS'
}

// Working or blocked on a human: the row gets the green highlight.
function isWorking(item: WbsItem): boolean {
  return item.status === 'WRK' || !!item.attention
}

function roleLabel(item: WbsItem): string {
  // lane is an internal scheduling detail: the UI shows the role only.
  return item.role || '-'
}

function pad(n: number): string {
  return String(n).padStart(2, '0')
}

function fmtTime(ts: number | null | undefined): string {
  if (!ts) return '-'
  const d = new Date(ts * 1000)
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}
</script>

<style scoped>
.wbs-table-wrap {
  flex: 1;
  min-height: 0;
  overflow: auto;
}
.wbs-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}
.wbs-table thead th {
  position: sticky;
  top: 0;
  z-index: 1;
  background: var(--bg-panel);
  color: var(--text-muted);
  font-weight: 600;
  text-align: left;
  padding: 6px 8px;
  border-bottom: 1px solid var(--border);
  white-space: nowrap;
  font-size: 11px;
}
.wbs-table thead th.sortable {
  cursor: pointer;
  user-select: none;
}
.wbs-table thead th.sortable:hover {
  color: var(--text-bright);
}
.sort-mark {
  color: var(--accent-text);
  font-size: 9px;
  margin-left: 2px;
}
.wbs-row td {
  padding: 5px 8px;
  border-bottom: 1px solid var(--border-faint);
  color: var(--text);
  vertical-align: middle;
}
.wbs-row {
  cursor: pointer;
}
.wbs-row:hover td {
  background: var(--bg-hover);
}
.wbs-row.working td {
  background: var(--row-working-bg);
}
.wbs-row.selected td {
  background: var(--bg-selected);
}
/* Selected while working: the two highlights alternate as diagonal stripes. */
.wbs-row.working.selected td {
  background: repeating-linear-gradient(
    135deg,
    var(--bg-selected) 0 6px,
    var(--row-working-bg) 6px 12px
  );
}
.wbs-row.parallel td.col-wi {
  border-left: 2px solid var(--accent-focus);
}
.wbs-row.todo td.col-name {
  border-left: 2px solid var(--amber);
}
.mono {
  font-family: ui-monospace, 'Cascadia Code', monospace;
}
.col-wi {
  color: var(--accent-text);
  white-space: nowrap;
}
.parallel-mark {
  color: var(--accent-link);
  font-weight: 700;
  margin-right: 2px;
}
.col-name {
  max-width: 340px;
}
.name-text {
  display: inline-block;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  vertical-align: bottom;
  color: var(--text-bright);
}
.decomposed,
.dep-mark {
  margin-left: 5px;
  font-size: 9px;
  padding: 1px 4px;
  border-radius: 2px;
  background: var(--chip-amber-bg);
  color: var(--amber);
}
.review-mark {
  margin-left: 5px;
  font-size: 9px;
  padding: 1px 4px;
  border-radius: 2px;
  background: var(--bg-widget);
  color: var(--text-muted);
}
.review-mark {
  background: var(--chip-blue-bg);
  color: var(--accent-soft);
}
.col-role,
.col-project,
.col-time {
  color: var(--text-faint);
  white-space: nowrap;
}
.col-seq {
  color: var(--text-faint);
  white-space: nowrap;
}
.col-session {
  white-space: nowrap;
}
.session-link {
  background: none;
  border: none;
  padding: 0;
  color: var(--accent-link);
  font-size: 11px;
  cursor: pointer;
  font-family: ui-monospace, 'Cascadia Code', monospace;
}
.session-link:hover {
  text-decoration: underline;
}
.muted {
  color: var(--text-ghost);
}
.col-actions {
  width: 52px;
  white-space: nowrap;
  text-align: right;
}
.row-btn {
  background: none;
  border: none;
  color: var(--text-muted);
  cursor: pointer;
  font-size: 12px;
  padding: 1px 3px;
  opacity: 0;
}
.wbs-row:hover .row-btn {
  opacity: 1;
}
.row-btn:hover {
  color: var(--text-bright);
}
.row-btn.danger:hover:not(:disabled) {
  color: var(--danger-text);
}
.row-btn.text {
  font-size: 11px;
  padding: 1px 2px;
}
.row-btn:disabled {
  opacity: 0.25;
  cursor: default;
}
.wbs-empty {
  padding: 24px 16px;
  color: var(--text-ghost);
  font-size: 13px;
}
</style>
