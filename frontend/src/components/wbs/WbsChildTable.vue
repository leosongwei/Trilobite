<template>
  <div class="child-table">
    <div class="ct-head">
      <span class="ct-title">{{ title }}</span>
      <span class="ct-hint">
        Every row is an atomic task (executable); leave Role empty = <code>user</code> (you do it)
      </span>
      <span v-if="dirty" class="ct-dirty">unsaved</span>
    </div>

    <div v-if="live.length || rows.length" class="ct-grid" :class="{ live: isLive }">
      <div class="ct-row ct-labels">
        <template v-if="isLive">
          <span>Seq</span>
          <span>Name</span>
          <span>Description</span>
          <span>Role</span>
          <span class="ct-mid">Review</span>
          <span>Status</span>
          <span>Session</span>
          <span></span>
        </template>
        <template v-else>
          <span>Name</span>
          <span>Description</span>
          <span>Role</span>
          <span>Seq</span>
          <span class="ct-mid">Review</span>
          <span></span>
        </template>
      </div>

      <!-- existing children: edited locally, written on Save -->
      <div
        v-for="(row, i) in live"
        :key="row.item.wi_number"
        class="ct-row live-row"
        :class="{ parallel: row.item.parallel_peers.length > 0, touched: rowDirty(row) }"
      >
        <div class="ct-cell" :class="{ dirty: seqDirty(row) }">
          <template v-if="isEditing(row, 'seq')">
            <input
              :ref="focusEditor"
              v-model="temp"
              class="input small ct-editor mono"
              type="number"
              min="1"
              @click.stop
              @keydown.enter.prevent="confirmCell"
              @keydown.esc.prevent="cancelCell"
            />
            <button class="ct-ok" title="Confirm this cell's edit" @click.stop="confirmCell"><span class="ms ms-check"></span></button>
            <button class="ct-undo" title="Discard this cell's edit" @click.stop="cancelCell"><span class="ms ms-back"></span></button>
          </template>
          <template v-else>
            <span
              class="ct-value mono"
              title="Double-click to change the sequence number"
              @dblclick.stop="startSeqCell(row)"
            >
              <span v-if="row.item.parallel_peers.length" class="ct-parallel" title="Parallel with tasks of the same seq">∥</span>{{ row.seq }}
            </span>
            <!-- Reordering lives next to the seq it changes. -->
            <template v-if="canReorder && row.item.status === 'ASN'">
              <button class="ct-btn" title="Move up" :disabled="busy || i === 0" @click.stop="moveRow(i, -1)">↑</button>
              <button
                class="ct-btn"
                title="Move down"
                :disabled="busy || i === live.length - 1"
                @click.stop="moveRow(i, 1)"
              >
                ↓
              </button>
            </template>
          </template>
        </div>
        <div
          v-for="field in FIELDS"
          :key="field"
          class="ct-cell"
          :class="{
            dirty: cellDirty(row, field),
            locked: field === 'role' && !roleEditable(row.item),
            name: field === 'name',
          }"
          @click="field === 'name' && !isEditing(row, field) && rowClick(row)"
        >
          <template v-if="isEditing(row, field)">
            <input
              :ref="focusEditor"
              v-model="temp"
              class="input small ct-editor"
              :maxlength="field === 'name' ? 200 : 2000"
              :list="field === 'role' ? 'wbs-role-presets' : undefined"
              @click.stop
              @keydown.enter.prevent="confirmCell"
              @keydown.esc.prevent="cancelCell"
            />
            <button class="ct-ok" title="Confirm this cell's edit" @click.stop="confirmCell"><span class="ms ms-check"></span></button>
            <button class="ct-undo" title="Discard this cell's edit" @click.stop="cancelCell"><span class="ms ms-back"></span></button>
          </template>
          <span
            v-else
            class="ct-value"
            :class="{ empty: !row[field].trim() }"
            :title="cellTitle(row, field)"
            @dblclick.stop="startCell(row, field)"
          >
            {{ cellText(row, field) }}
          </span>
        </div>
        <span class="ct-mid ct-dim">{{ row.item.is_review_wi ? '✓' : '' }}</span>
        <span>
          <WbsStatusBadge
            :status="row.item.status"
            :review-result="row.item.review_result"
            :attention="row.item.attention"
          />
        </span>
        <span>
          <button
            v-if="row.item.sessions.length"
            class="ct-link mono"
            :title="`Open session ${row.item.sessions[0].session_id}`"
            @click.stop="emit('openSession', row.item.sessions[0].session_id)"
          >
            {{ row.item.sessions[0].role }}
          </button>
          <span v-else class="ct-dim">-</span>
        </span>
        <span class="ct-actions">
          <button
            v-if="canReorder && row.item.status === 'ASN'"
            class="ct-btn"
            title="Move to another parent WI"
            :disabled="busy"
            @click.stop="emit('move', row.item)"
          >
            Move
          </button>
        </span>
      </div>

      <!-- being added: one row per new atomic task -->
      <div v-for="(row, i) in rows" :key="`new-${i}`" class="ct-row">
        <template v-if="isLive">
          <input v-model="row.seq" class="input small mono" placeholder="auto" @input="touch" />
          <input
            v-model="row.name"
            class="input small"
            maxlength="200"
            :placeholder="`Subtask ${i + 1}`"
            @input="touch"
          />
          <input
            v-model="row.description"
            class="input small"
            maxlength="2000"
            placeholder="Description (optional)"
            :title="row.description"
            @input="touch"
          />
          <input
            v-model="row.role"
            class="input small"
            list="wbs-role-presets"
            placeholder="user"
            @input="touch"
          />
          <label class="ct-mid ct-check">
            <input v-model="row.review" type="checkbox" @change="touch" />
          </label>
          <span class="ct-new">New</span>
          <span class="ct-dim">-</span>
          <button class="ct-del" title="Delete this row" @click="remove(i)">
            <span class="ms ms-close"></span>
          </button>
        </template>
        <template v-else>
          <input
            v-model="row.name"
            class="input small"
            maxlength="200"
            :placeholder="`Subtask ${i + 1}`"
            @input="touch"
          />
          <input
            v-model="row.description"
            class="input small"
            maxlength="2000"
            placeholder="Description (optional)"
            :title="row.description"
            @input="touch"
          />
          <input
            v-model="row.role"
            class="input small"
            list="wbs-role-presets"
            placeholder="user"
            @input="touch"
          />
          <input v-model="row.seq" class="input small mono" placeholder="auto" @input="touch" />
          <label class="ct-mid ct-check">
            <input v-model="row.review" type="checkbox" @change="touch" />
          </label>
          <button class="ct-del" title="Delete this row" @click="remove(i)">
            <span class="ms ms-close"></span>
          </button>
        </template>
      </div>
    </div>
    <div v-else class="ct-empty">No subtasks yet. A WI without subtasks is itself one atomic task.</div>

    <div class="ct-foot">
      <button class="ct-add" @click="add"><span class="ms ms-add"></span> Add subtask</button>
      <button v-if="detailedLabel" class="ct-add" @click="emit('addDetailed')">
        <span class="ms ms-add"></span> {{ detailedLabel }}
      </button>
      <span v-if="errors.length" class="ct-errors">{{ errors[0] }}</span>
      <span v-else-if="summary" class="ct-summary">{{ summary }}</span>
      <span class="ct-gap"></span>
      <button v-if="dirty" class="ct-reset" :disabled="busy" @click="reset">Discard</button>
      <button
        v-if="saveLabel"
        class="ct-submit"
        :disabled="busy || !dirty || errors.length > 0"
        @click="emit('save', payload())"
      >
        {{ saveLabel }}
      </button>
    </div>

    <datalist id="wbs-role-presets">
      <option value="user"></option>
      <option value="builder"></option>
      <option value="reviewer"></option>
    </datalist>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch, type ComponentPublicInstance } from 'vue'
import type { WbsItem } from '../../types'
import WbsStatusBadge from './WbsStatusBadge.vue'
import { emptyChildRow, type ChildRow } from './childRows'

/** A child row being edited locally; nothing is written until Save. */
interface LiveRow {
  item: WbsItem
  name: string
  description: string
  role: string
  /** Draft grade, as typed; the table writes it back only on Save. */
  seq: string
  touched: boolean
}

const props = withDefaults(
  defineProps<{
    /** New rows still being written (v-model). */
    modelValue: ChildRow[]
    /** Children that already exist; edits stay local until Save. */
    existing?: WbsItem[]
    busy?: boolean
    title?: string
    canReorder?: boolean
    /** When set, the footer shows a Save button that writes the whole table. */
    saveLabel?: string
    /** When set, the footer shows a button that opens the full create dialog. */
    detailedLabel?: string
  }>(),
  {
    existing: () => [],
    busy: false,
    title: 'Sub-WI',
    canReorder: true,
    saveLabel: '',
    detailedLabel: '',
  },
)

const emit = defineEmits<{
  (e: 'update:modelValue', rows: ChildRow[]): void
  (e: 'select', wi: number): void
  (e: 'openSession', sessionId: string): void
  (e: 'move', child: WbsItem): void
  (e: 'save', items: Record<string, unknown>[]): void
  (e: 'addDetailed'): void
}>()

const rows = computed(() => props.modelValue)
const isLive = computed(() => props.existing.length > 0)

const live = ref<LiveRow[]>([])

/** Editable cells of an existing row; each one commits on its own ✅. */
type Field = 'name' | 'description' | 'role' | 'seq'
const FIELDS: Field[] = ['name', 'description', 'role']

const editing = ref<{ wi: number; field: Field } | null>(null)
const temp = ref('')
/** How long a lone click waits to find out whether it is half of a double click. */
const DOUBLE_CLICK_MS = 220
let clickTimer: ReturnType<typeof setTimeout> | null = null
onBeforeUnmount(cancelRowClick)
/** The single open cell editor gets focus + its text selected. A function template
 *  ref runs on every patch of the cell, so only a freshly mounted input takes it:
 *  re-selecting on each keystroke would make the next digit replace the typed one. */
let focusedEditor: HTMLInputElement | null = null
function focusEditor(el: Element | ComponentPublicInstance | null) {
  const input = el as HTMLInputElement | null
  if (!input || input === focusedEditor) return
  focusedEditor = input
  nextTick(() => {
    input.focus()
    input.select()
  })
}

function isEditing(row: LiveRow, field: Field): boolean {
  return editing.value?.wi === row.item.wi_number && editing.value?.field === field
}

function cellText(row: LiveRow, field: Field): string {
  const value = row[field].trim()
  if (value) return value
  if (field === 'role') return row.item.is_atomic ? 'user' : '(grouped node)'
  return field === 'description' ? '(no description)' : '(unnamed)'
}

function cellTitle(row: LiveRow, field: Field): string {
  if (field === 'role' && !roleEditable(row.item)) {
    return 'Only atomic tasks in ASN (awaiting dispatch) can change role'
  }
  return `${row[field] || cellText(row, field)}\nDouble-click to edit`
}

function cellDirty(row: LiveRow, field: Field): boolean {
  const original =
    field === 'name' ? row.item.name : field === 'role' ? (row.item.role ?? '') : (row.item.description ?? '')
  return row[field] !== original
}

function startCell(row: LiveRow, field: Field) {
  if (field === 'role' && !roleEditable(row.item)) return
  cancelRowClick()
  editing.value = { wi: row.item.wi_number, field }
  temp.value = row[field]
}

function seqDirty(row: LiveRow): boolean {
  return row.seq.trim() !== String(row.item.sequence_num ?? '')
}

function startSeqCell(row: LiveRow) {
  cancelRowClick()
  editing.value = { wi: row.item.wi_number, field: 'seq' }
  temp.value = row.seq
}

/** A changed grade moves that row to its new place right away, so the table
 *  keeps reading top-to-bottom as the order the tasks will run in. */
function placeBySeq(row: LiveRow) {
  const rest = live.value.filter((other) => other !== row)
  const grade = Number(row.seq)
  const index = rest.findIndex(
    (other) => (seqDirty(other) ? Number(other.seq) : other.item.sequence_num ?? 0) >= grade,
  )
  rest.splice(index === -1 ? rest.length : index, 0, row)
  live.value = rest
}

function findRow(wi: number): LiveRow | undefined {
  return live.value.find((row) => row.item.wi_number === wi)
}

/** ✅ commits the cell into the local draft (still needs the bottom Save). */
function confirmCell() {
  const target = editing.value
  if (target) {
    const row = findRow(target.wi)
    if (row && target.field === 'seq') {
      // An empty or non-positive grade falls back to the number on the server.
      row.seq =
        Number(temp.value) > 0
          ? String(Math.round(Number(temp.value)))
          : String(row.item.sequence_num ?? '')
      if (seqDirty(row)) placeBySeq(row)
    } else if (row) {
      row[target.field] = temp.value
      if (target.field === 'name' && !temp.value.trim()) row.name = row.item.name
    }
  }
  editing.value = null
}

/** ↩ drops this cell's edit. */
function cancelCell() {
  editing.value = null
}

function seed(row: WbsItem): LiveRow {
  return {
    item: row,
    name: row.name,
    description: row.description ?? '',
    role: row.role ?? '',
    seq: String(row.sequence_num ?? ''),
    touched: false,
  }
}

// Keep the local copy in sync with the server, but never overwrite edits the
// user has not saved yet: only rows we do not know about get added.
watch(
  () => props.existing,
  (items) => {
    const known = new Map(live.value.map((row) => [row.item.wi_number, row]))
    const next: LiveRow[] = items.map((item) => {
      const existing = known.get(item.wi_number)
      if (!existing) return seed(item)
      existing.item = item
      return existing
    })
    // A row removed elsewhere disappears; rows the user just added stay.
    live.value = next.filter((row) => items.some((i) => i.wi_number === row.item.wi_number))
    if (!live.value.length) live.value = items.map(seed)
  },
  { immediate: true },
)

const anyReview = computed(
  () => props.existing.some((c) => c.is_review_wi) || rows.value.some((row) => row.review),
)

const errors = computed(() => {
  const out: string[] = []
  live.value.forEach((row, i) => {
    if (!row.name.trim()) out.push(`Row ${i + 1} is missing a name`)
    if (seqDirty(row) && !(Number(row.seq) > 0)) out.push(`Row ${i + 1} needs a positive seq`)
  })
  rows.value.forEach((row, i) => {
    if (!row.name.trim()) out.push(`New subtask row ${i + 1} is missing a name`)
    const seq = row.seq.trim()
    if (seq && !(Number(seq) > 0)) out.push(`New subtask row ${i + 1} needs a positive seq`)
  })
  return out
})

const summary = computed(() => {
  const count = live.value.length + rows.value.length
  if (!count) return ''
  const humans =
    live.value.filter((row) => !row.role.trim() || row.role.trim() === 'user').length +
    rows.value.filter((row) => !row.role.trim() || row.role.trim() === 'user').length
  const parts = [`${count} subtasks`]
  if (humans) parts.push(`${humans} for you`)
  if (anyReview.value) parts.push('includes review')
  const added = rows.value.length
  if (added) parts.push(`${added} new`)
  return parts.join(' · ')
})

/** Anything typed, added or reordered since the last save. */
const dirty = computed(() => {
  if (rows.value.length) return true
  if (!props.existing.length) return false
  const order = props.existing.map((item) => item.wi_number).join(',')
  if (live.value.map((row) => row.item.wi_number).join(',') !== order) return true
  return live.value.some(rowDirty)
})

/**
 * Clicking a row's name opens that WI -- but never while the table has unsaved
 * edits, which would throw them away.
 */
function openRow(row: LiveRow) {
  if (dirty.value) return
  emit('select', row.item.wi_number)
}

/** The first click of a double click arrives as a plain click, so opening the
 *  WI is held back for the double-click window: a cell edit (or a second
 *  click) drops it, and a lone click still opens the row. */
function rowClick(row: LiveRow) {
  cancelRowClick()
  clickTimer = setTimeout(() => {
    clickTimer = null
    openRow(row)
  }, DOUBLE_CLICK_MS)
}

function cancelRowClick() {
  if (clickTimer === null) return
  clearTimeout(clickTimer)
  clickTimer = null
}

function rowDirty(row: LiveRow): boolean {
  return seqDirty(row) || FIELDS.some((field) => cellDirty(row, field))
}

function roleEditable(item: WbsItem): boolean {
  return item.is_atomic && item.status === 'ASN'
}

function emitRows(next: ChildRow[]) {
  emit('update:modelValue', next)
}

function add() {
  emitRows([...rows.value, emptyChildRow()])
}

function remove(index: number) {
  emitRows(rows.value.filter((_, i) => i !== index))
}

function touch() {
  // v-model mutates the objects in place; re-emit so the parent re-renders
  emitRows([...rows.value])
}

function moveRow(index: number, dir: -1 | 1) {
  const next = [...live.value]
  const target = index + dir
  if (target < 0 || target >= next.length) return
  ;[next[index], next[target]] = [next[target], next[index]]
  live.value = next
}

function reset() {
  live.value = props.existing.map(seed)
  editing.value = null
  emitRows([])
}

/** The whole child list, in the order shown -- one request carries all of it. */
function payload(): Record<string, unknown>[] {
  const out: Record<string, unknown>[] = live.value.map((row) => ({
    wi: row.item.wi_number,
    name: row.name.trim(),
    description: row.description.trim(),
    ...(roleEditable(row.item) ? { role: row.role.trim() || 'user' } : {}),
    ...(seqDirty(row) ? { seq: Number(row.seq) } : {}),
  }))
  for (const row of rows.value) {
    out.push({
      name: row.name.trim(),
      description: row.description.trim(),
      role: row.role.trim() || 'user',
      seq: row.seq.trim() ? Number(row.seq) : null,
      review: row.review,
    })
  }
  return out
}

defineExpose({ errors })
</script>

<style scoped>
.child-table {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 12px 8px;
  background: var(--bg-inset, transparent);
}
.ct-head {
  display: flex;
  align-items: baseline;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 6px;
}
.ct-title {
  font-size: 12px;
  color: var(--text-muted);
  text-transform: uppercase;
  letter-spacing: 0.06em;
}
.ct-hint {
  font-size: 11px;
  color: var(--text-ghost);
}
.ct-hint code {
  font-size: 11px;
  color: var(--accent-soft);
}
.ct-dirty {
  font-size: 10px;
  color: var(--amber);
  background: var(--chip-amber-bg);
  padding: 1px 6px;
  border-radius: 2px;
}
.ct-grid {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.ct-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.4fr) 92px 64px 34px 24px;
  gap: 6px;
  align-items: center;
}
.ct-grid.live .ct-row {
  grid-template-columns: 92px minmax(0, 0.9fr) minmax(0, 1.2fr) 84px 34px 64px 52px 78px;
}
.ct-row.ct-labels span {
  font-size: 11px;
  color: var(--text-ghost);
}
.ct-mid {
  text-align: center;
}
.ct-row.live-row {
  cursor: default;
  font-size: 12px;
  padding: 1px 0;
  border-radius: 4px;
}
.ct-row.live-row.touched {
  background: color-mix(in srgb, var(--amber) 6%, transparent);
}
/* A cell is read-only until it is opened; a changed one keeps a yellow frame. */
.ct-cell {
  display: flex;
  align-items: center;
  gap: 2px;
  min-width: 0;
  border: 1px solid transparent;
  border-radius: 4px;
  padding: 1px 3px;
}
.ct-cell.dirty {
  border-color: var(--amber);
}
/* The name is the only way into the child WI, so it reads as a link. */
.ct-cell.name {
  cursor: pointer;
}
.ct-cell.name .ct-value {
  cursor: pointer;
}
.ct-value {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  cursor: text;
  flex: 1;
  min-width: 0;
}
.ct-value.empty {
  color: var(--text-ghost);
  font-style: italic;
}
.ct-cell.locked .ct-value {
  cursor: default;
  color: var(--text-faint);
}
.ct-editor {
  flex: 1;
  min-width: 0;
}
/* The seq editor shares a narrow cell with the ✅/↩ buttons. */
.ct-editor.mono {
  text-align: center;
  padding: 2px 3px;
}
.ct-ok,
.ct-undo {
  background: none;
  border: none;
  cursor: pointer;
  padding: 0 1px;
  font-size: 14px;
  line-height: 1;
  flex-shrink: 0;
}
.ct-ok {
  color: var(--green, #4caf72);
}
.ct-undo {
  color: var(--text-ghost);
}
.ct-ok:hover,
.ct-undo:hover {
  filter: brightness(1.3);
}
.ct-dim {
  color: var(--text-ghost);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ct-parallel {
  color: var(--accent-link);
  font-weight: 700;
  margin-right: 2px;
}
.ct-link {
  background: none;
  border: none;
  padding: 0;
  color: var(--accent-link);
  font-size: 11px;
  cursor: pointer;
}
.ct-link:hover {
  text-decoration: underline;
}
.ct-new {
  font-size: 9px;
  padding: 1px 4px;
  border-radius: 2px;
  background: var(--chip-blue-bg);
  color: var(--accent-soft);
  justify-self: start;
}
.ct-actions {
  display: flex;
  gap: 2px;
  justify-content: flex-end;
}
.ct-btn {
  background: none;
  border: none;
  color: var(--text-muted);
  cursor: pointer;
  font-size: 11px;
  padding: 0 2px;
  font-family: inherit;
}
.ct-btn:hover:not(:disabled) {
  color: var(--text-bright);
}
.ct-btn:disabled {
  opacity: 0.3;
  cursor: default;
}
.ct-check {
  display: flex;
  justify-content: center;
}
.ct-del {
  background: none;
  border: none;
  color: var(--text-ghost);
  cursor: pointer;
  padding: 0;
  font-size: 14px;
  line-height: 1;
}
.ct-del:hover {
  color: var(--danger, #e06c75);
}
.ct-empty {
  font-size: 12px;
  color: var(--text-ghost);
  padding: 6px 0;
}
.ct-foot {
  display: flex;
  align-items: center;
  gap: 8px;
  row-gap: 6px;
  flex-wrap: wrap;
  margin-top: 8px;
}
.ct-add {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  background: none;
  border: 1px dashed var(--border);
  border-radius: 6px;
  color: var(--text-muted);
  font-size: 12px;
  padding: 4px 8px;
  cursor: pointer;
}
.ct-add:hover {
  color: var(--text);
  border-color: var(--accent-soft);
}
.ct-gap {
  flex: 1;
}
.ct-reset {
  background: none;
  border: 1px solid var(--border);
  border-radius: 6px;
  color: var(--text-muted);
  font-size: 12px;
  padding: 4px 10px;
  cursor: pointer;
  font-family: inherit;
}
.ct-reset:hover:not(:disabled) {
  color: var(--text-bright);
}
.ct-submit {
  background: var(--accent, #2f6feb);
  border: none;
  border-radius: 6px;
  color: #fff;
  font-size: 12px;
  padding: 5px 12px;
  cursor: pointer;
  font-family: inherit;
}
.ct-submit:disabled {
  opacity: 0.45;
  cursor: default;
}
.ct-errors {
  font-size: 11px;
  color: var(--danger, #e06c75);
}
.ct-summary {
  font-size: 11px;
  color: var(--text-ghost);
}
/* Phone widths: the column set is wider than the drawer, so scroll the grid
   sideways instead of squeezing the labels into each other. */
@media (max-width: 768px) {
  .ct-grid {
    overflow-x: auto;
  }
  .ct-row {
    min-width: 680px;
  }
}
</style>
