<template>
  <div v-if="open" class="dlg-overlay" @click.self="close">
    <div class="dlg">
      <header class="dlg-head">
        <span class="dlg-title">New WorkItem</span>
        <button class="dlg-close" title="Close" @click="close"><span class="ms ms-close"></span></button>
      </header>

      <nav class="dlg-tabs">
        <button :class="{ active: tab === 'blank' }" @click="switchTab('blank')">Blank</button>
        <button :class="{ active: tab === 'batch' }" @click="switchTab('batch')">Batch</button>
        <button :class="{ active: tab === 'template' }" @click="switchTab('template')">
          From template<span v-if="invalidTemplates" class="tab-dot" title="Some templates are invalid"></span>
        </button>
      </nav>

      <div class="dlg-body">
        <!-- shared: parent / project / insertion point -->
        <div class="shared">
          <div class="form-row">
            <label class="field-label">Parent WI</label>
            <input
              v-model="parentInput"
              class="input small"
              placeholder="leave empty = top level"
            />
            <span v-if="parentItem" class="field-hint">{{ parentItem.display }} {{ parentItem.name }}</span>
            <span v-else-if="parentInput.trim()" class="field-hint warn">WI not found</span>
          </div>

          <div class="form-row">
            <label class="field-label">Project</label>
            <select v-if="!parentItem" v-model="projectId" class="select">
              <option :value="null">No project</option>
              <option v-for="p in projects" :key="p.id" :value="p.id">
                {{ p.name }}{{ p.exists ? '' : ' (directory missing)' }}
              </option>
            </select>
            <span v-else class="field-hint">Inherited from parent: {{ parentItem.project_name || 'No project' }}</span>
          </div>

          <div class="form-row">
            <label class="field-label">Insert at</label>
            <select v-model="place" class="select">
              <option value="end">End</option>
              <option value="before">Before</option>
              <option value="after">After</option>
            </select>
            <template v-if="place !== 'end'">
              <input v-model="anchorInput" class="input small" placeholder="Sibling WI number" />
              <span v-if="anchorError" class="field-hint warn">{{ anchorError }}</span>
            </template>
          </div>

          <div v-if="conflictHint" class="conflict" :class="conflictHint.level">{{ conflictHint.text }}</div>
          <div v-if="plannedSeqHint" class="field-hint seq-hint">{{ plannedSeqHint }}</div>
        </div>

        <!-- blank -->
        <template v-if="tab === 'blank'">
          <div class="form-row">
            <label class="field-label required">Name</label>
            <input v-model="name" class="input" maxlength="200" placeholder="Task name" />
            <span class="counter">{{ name.length }}/200</span>
          </div>
          <div class="form-row">
            <label class="field-label">Description</label>
            <textarea v-model="description" class="textarea" maxlength="2000" rows="3"></textarea>
            <span class="counter">{{ description.length }}/2000</span>
          </div>
          <div class="form-row">
            <label class="field-label">Role</label>
            <input v-model="role" class="input small" placeholder="leave empty = user (you do it)" />
            <div class="quick-roles">
              <button v-for="r in ROLE_PRESETS" :key="r" class="chip-btn" @click="role = r">{{ r }}</button>
            </div>
          </div>
          <div class="form-row">
            <label class="field-label">Seq</label>
            <input v-model="seqInput" class="input small" :placeholder="suggestedSeq === null ? '' : String(suggestedSeq)" />
          </div>
          <div class="form-row">
            <label class="field-label">Review WI</label>
            <input v-model="isReview" type="checkbox" :disabled="hasChildRows" />
            <span class="field-hint">
              {{
                hasChildRows
                  ? 'With sub-WIs this WI is a breakdown node and cannot run as a task'
                  : 'Human gate: you approve or reject it'
              }}
            </span>
          </div>

          <!-- prerequisites: only existing WIs can be picked here -->
          <div class="form-row">
            <label class="field-label">Prerequisites</label>
            <WbsDepEditor
              v-model="dependsOn"
              :items="state.wbs.items"
              :self="parentNum"
              :readonly="false"
            />
          </div>

          <!-- children: every row is an atomic task by default -->
          <WbsChildTable v-model="childRows" />
        </template>

        <!-- batch -->
        <template v-else-if="tab === 'batch'">
          <div class="batch-hint">
            One item per line: <code>Name | Role | Seq | review</code>. The last three columns are optional. An empty seq continues from the largest seq under the parent, +100; giving several items the same seq starts them together.
          </div>
          <textarea
            v-model="batchText"
            class="textarea batch-input"
            rows="7"
            placeholder="Break down requirements | builder | 100&#10;Write implementation | builder | 200&#10;Code review | reviewer | 300"
          ></textarea>
          <div v-if="batchRows.length" class="batch-preview">
            <div class="batch-preview-head">
              Parsed {{ batchRows.length }} rows, {{ batchErrors }} with problems
            </div>
            <div v-for="(row, i) in batchRows" :key="i" class="batch-row" :class="{ bad: row.error }">
              <span class="b-name">{{ row.name || '(empty name)' }}</span>
              <span class="b-role">{{ row.role || '-' }}</span>
              <span class="b-seq mono">{{ row.seq ?? `auto ${autoSeq(i)}` }}</span>
              <span v-if="row.review" class="b-review">review</span>
              <span v-if="row.error" class="b-error">{{ row.error }}</span>
            </div>
          </div>
        </template>

        <!-- template -->
        <template v-else>
          <div class="tpl-layout">
            <div class="tpl-list">
              <div v-if="!templates.length" class="field-hint">No templates available (~/.config/trilobite/wi_template/)</div>
              <button
                v-for="tpl in templates"
                :key="tpl.id"
                class="tpl-item"
                :class="{ active: tpl.id === templateId, bad: tpl.errors.length > 0 }"
                @click="templateId = tpl.id"
              >
                <span class="tpl-item-name">{{ tpl.name }}</span>
                <span class="tpl-item-id mono">{{ tpl.id }}</span>
                <span v-if="tpl.errors.length" class="tpl-item-bad">invalid</span>
              </button>
            </div>
            <div class="tpl-right">
              <div v-if="selectedTemplate?.errors.length" class="tpl-fix">
                <div v-for="(err, i) in selectedTemplate.errors" :key="i" class="tpl-fix-line">{{ err }}</div>
                <div class="tpl-fix-hint">
                  Edit <code>~/.config/trilobite/wi_template/{{ selectedTemplate.id }}.yaml</code>; it reloads automatically after saving
                </div>
              </div>
              <WbsTemplateForm
                :template="selectedTemplate"
                :parent-wi="parentNum"
                :project-id="parentItem ? null : projectId"
                :place="place"
                :anchor="anchorNum"
                @applied="onApplied"
              />
            </div>
          </div>
        </template>

        <div v-if="error" class="dlg-error">{{ error }}</div>
      </div>

      <footer class="dlg-foot">
        <span v-if="tab === 'template'" class="foot-hint">Create from the template tab with the button on the right</span>
        <span class="foot-spacer"></span>
        <button v-if="tab !== 'template'" class="btn primary" :disabled="busy" @click="submit">
          Create
        </button>
        <button class="btn" @click="close">Cancel</button>
      </footer>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useStore } from '../../store'
import type { WbsWriteResult } from '../../types'
import WbsTemplateForm from './WbsTemplateForm.vue'
import WbsChildTable from './WbsChildTable.vue'
import WbsDepEditor from './WbsDepEditor.vue'
import { childRowsToItems, type ChildRow } from './childRows'

const props = defineProps<{
  open: boolean
  parentWi: number | null
  /** Project filter currently applied to the view, if any. */
  projectFilter?: string | null
}>()

const emit = defineEmits<{
  close: []
  created: [rootWi: number]
}>()

const { state, createWbsItems } = useStore()

/**
 * Which project a new top-level WI lands in by default. The session's own
 * project wins -- that is "where I am working"; the view filter is only a
 * browsing aid and is often "all projects". Falls back to the filter, then
 * to no project.
 */
const defaultProjectId = computed<string | null>(() => {
  const session = state.sessions.find((s) => s.id === state.currentSession)
  const known = (id: string | null | undefined) =>
    !!id && state.wbs.projects.some((p) => p.id === id)
  if (known(session?.project_id)) return session?.project_id ?? null
  if (known(props.projectFilter)) return props.projectFilter ?? null
  return null
})

const ROLE_PRESETS = ['builder', 'reviewer', 'user']

type Tab = 'blank' | 'batch' | 'template'

interface BatchRow {
  name: string
  role: string
  seq: number | null
  review: boolean
  error: string
}

const tab = ref<Tab>('blank')
const parentInput = ref('')
const projectId = ref<string | null>(null)
const place = ref<'end' | 'before' | 'after'>('end')
const anchorInput = ref('')

const name = ref('')
const description = ref('')
const role = ref('')
const seqInput = ref('')
const isReview = ref(false)
/** Sub-items of the WI being created; each row is an atomic task. */
const childRows = ref<ChildRow[]>([])
/** Prerequisites of the WI being created (existing WIs only). */
const dependsOn = ref<number[]>([])
const hasChildRows = computed(() => childRows.value.length > 0)

const batchText = ref('')
const templateId = ref<string | null>(null)

const busy = ref(false)
const error = ref('')

const projects = computed(() => state.wbs.projects)
const templates = computed(() => state.wbs.templates)
const invalidTemplates = computed(() => templates.value.filter((t) => t.errors.length > 0).length)
const selectedTemplate = computed(
  () => templates.value.find((t) => t.id === templateId.value) ?? null,
)

watch(
  () => props.open,
  (open) => {
    if (!open) return
    tab.value = 'blank'
    parentInput.value = props.parentWi ? String(props.parentWi) : ''
    projectId.value = defaultProjectId.value
    place.value = 'end'
    anchorInput.value = ''
    name.value = ''
    description.value = ''
    role.value = ''
    seqInput.value = ''
    isReview.value = false
    childRows.value = []
    dependsOn.value = []
    batchText.value = ''
    error.value = ''
    templateId.value = templates.value[0]?.id ?? null
  },
  { immediate: true },
)

// Templates are loaded with the store slice; pick the first one once they land.
watch(
  () => state.wbs.templates.length,
  () => {
    if (!templateId.value) templateId.value = templates.value[0]?.id ?? null
  },
)

function switchTab(next: Tab) {
  tab.value = next
  error.value = ''
}

function close() {
  emit('close')
}

// `WI00123` and `123` both address an item.
function parseWi(raw: string): number | null {
  const text = raw.trim().replace(/^wi/i, '')
  if (!text) return null
  const n = Number(text)
  return Number.isInteger(n) && n > 0 ? n : null
}

const parentNum = computed(() => parseWi(parentInput.value))
const anchorNum = computed(() => parseWi(anchorInput.value))
const parentItem = computed(() =>
  parentNum.value === null
    ? null
    : state.wbs.items.find((i) => i.wi_number === parentNum.value) ?? null,
)

const anchorError = computed(() => {
  if (place.value === 'end' || !anchorInput.value.trim()) return ''
  const anchor = anchorNum.value
  if (anchor === null) return 'Malformed WI number'
  if (!state.wbs.items.some((i) => i.wi_number === anchor)) return 'WI not found'
  return ''
})

// Direct children of the target parent, ordered the way the backend orders
// them: (sequence_num, wi_number).
const siblings = computed(() => {
  const parent = parentNum.value
  return state.wbs.items
    .filter((i) => (parent === null ? i.parent_wi === null : i.parent_wi === parent))
    .sort((a, b) => a.sequence_num - b.sequence_num || a.wi_number - b.wi_number)
})

const SEQ_STEP = 100

const suggestedSeq = computed<number | null>(() => {
  if (!siblings.value.length) return SEQ_STEP
  const max = Math.max(...siblings.value.map((s) => s.sequence_num))
  return max + SEQ_STEP
})

function autoSeq(index: number): number | null {
  if (suggestedSeq.value === null) return null
  return suggestedSeq.value + index * SEQ_STEP
}

// §2.1 append rules rendered as a hint instead of a fixed sentence: the
// backend still enforces them, this just tells the user before submitting.
const conflictHint = computed<{ level: 'error' | 'info'; text: string } | null>(() => {
  const parent = parentItem.value
  if (parentInput.value.trim() && !parent) {
    return { level: 'error', text: 'Parent WI does not exist' }
  }
  if (!parent) return null
  const hasChildren = state.wbs.items.some((i) => i.parent_wi === parent.wi_number)
  if (parent.status === 'CAN') {
    return { level: 'error', text: 'A cancelled WI cannot take new items' }
  }
  if (!hasChildren && parent.status === 'WRK') {
    return {
      level: 'error',
      text: 'It is running; making it a breakdown node would blur who owns the work',
    }
  }
  if (!hasChildren && parent.status === 'CLS') {
    return { level: 'error', text: 'A terminal WI cannot be restructured' }
  }
  if (!hasChildren && parent.status === 'ASN') {
    return {
      level: 'info',
      text: 'Adding items makes this WI non-atomic; its role and review flag are cleared',
    }
  }
  if (hasChildren && parent.status === 'CLS') {
    return { level: 'info', text: 'After adding, the parent reopens (status back to ASN)' }
  }
  return null
})

const batchRows = computed<BatchRow[]>(() => {
  const rows: BatchRow[] = []
  for (const rawLine of batchText.value.split('\n')) {
    const line = rawLine.trim()
    if (!line || line.startsWith('#')) continue
    const parts = line.split('|').map((p) => p.trim())
    const row: BatchRow = {
      name: parts[0] ?? '',
      role: parts[1] ?? '',
      seq: null,
      review: /^(1|true|y|yes|review)$/i.test(parts[3] ?? ''),
      error: '',
    }
    if (!row.name) row.error = 'Missing name'
    const rawSeq = parts[2] ?? ''
    if (rawSeq) {
      const n = Number(rawSeq)
      if (!Number.isInteger(n) || n <= 0) row.error = 'Seq must be a positive integer'
      else row.seq = n
    }
    rows.push(row)
  }
  return rows
})

const batchErrors = computed(() => batchRows.value.filter((r) => r.error).length)

const plannedSeqHint = computed(() => {
  if (place.value !== 'end' || tab.value === 'template') return ''
  if (tab.value === 'batch') {
    const rows = batchRows.value.filter((r) => !r.error)
    if (!rows.length) return ''
    const seqs = rows.map((r, i) => r.seq ?? autoSeq(i)).filter((s): s is number => s !== null)
    return seqs.length ? `Sequences to be used: ${seqs.join(', ')}` : ''
  }
  const seq = seqInput.value.trim() ? Number(seqInput.value) : suggestedSeq.value
  return seq ? `Sequences to be used: ${seq}` : ''
})

// Items payload shared by the blank and batch tabs.
function itemPayload(): Record<string, unknown>[] {
  if (tab.value === 'batch') {
    return batchRows.value.map((row) => ({
      name: row.name,
      role: row.role || null,
      sequence_num: row.seq,
      is_review_wi: row.review,
    }))
  }
  const seq = seqInput.value.trim() ? Number(seqInput.value) : null
  // A WI with children is a grouping node: it carries no role/review flag and
  // its children are the executable (atomic) tasks. Without children the WI is
  // itself a task; an empty role means "a human does it" (backend defaults it
  // to "user" too, so the tool/REST paths agree).
  if (hasChildRows.value) {
    return [
      {
        name: name.value.trim(),
        description: description.value,
        sequence_num: seq !== null && !Number.isNaN(seq) ? seq : null,
        depends_on: dependsOn.value,
        children: childRowsToItems(childRows.value),
      },
    ]
  }
  return [
    {
      name: name.value.trim(),
      description: description.value,
      role: role.value.trim() || 'user',
      sequence_num: seq !== null && !Number.isNaN(seq) ? seq : null,
      is_review_wi: isReview.value,
      depends_on: dependsOn.value,
    },
  ]
}

function validate(): string {
  if (tab.value === 'batch') {
    if (!batchRows.value.length) return 'No rows to create'
    const bad = batchRows.value.find((r) => r.error)
    if (bad) return `Line ${batchRows.value.indexOf(bad) + 1}: ${bad.error}`
    return ''
  }
  if (!name.value.trim()) return 'Name is required'
  if (name.value.length > 200) return 'Name must be 200 characters or fewer'
  if (description.value.length > 2000) return 'Description must be 2000 characters or fewer'
  return ''
}

async function submit() {
  if (busy.value) return
  const problem = validate()
  if (problem) {
    error.value = problem
    return
  }
  busy.value = true
  error.value = ''
  try {
    const result = await createWbsItems({
      parent_wi: parentNum.value,
      project: parentItem.value ? null : projectId.value,
      place: place.value,
      anchor: anchorNum.value,
      items: itemPayload(),
    })
    const root = result.root_wi ?? result.created?.[0]
    if (root) emit('created', root)
    emit('close')
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    busy.value = false
  }
}

function onApplied(result: WbsWriteResult) {
  const root = result.root_wi ?? result.created?.[0]
  if (root) emit('created', root)
  emit('close')
}
</script>

<style scoped>
.dlg-overlay {
  position: fixed;
  inset: 0;
  background: var(--overlay);
  z-index: 950;
  display: flex;
  align-items: center;
  justify-content: center;
}
.dlg {
  width: 860px;
  max-width: 94vw;
  max-height: 88vh;
  display: flex;
  flex-direction: column;
  background: var(--bg-panel);
  border: 1px solid var(--border);
  border-radius: 6px;
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.5);
}
.dlg-head {
  display: flex;
  align-items: center;
  padding: 10px 14px;
  border-bottom: 1px solid var(--border);
}
.dlg-title {
  flex: 1;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-bright);
}
.dlg-close {
  background: none;
  border: none;
  color: var(--text-muted);
  cursor: pointer;
  font-size: 14px;
  padding: 2px;
}
.dlg-close:hover {
  color: var(--text-bright);
}
.dlg-tabs {
  display: flex;
  border-bottom: 1px solid var(--border);
  padding: 0 10px;
}
.dlg-tabs button {
  background: none;
  border: none;
  border-bottom: 2px solid transparent;
  color: var(--text-muted);
  padding: 7px 12px;
  font-size: 12px;
  font-family: inherit;
  cursor: pointer;
  position: relative;
}
.dlg-tabs button:hover {
  color: var(--text-bright);
}
.dlg-tabs button.active {
  color: var(--text-bright);
  border-bottom-color: var(--accent-focus);
  font-weight: 600;
}
.tab-dot {
  display: inline-block;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--amber);
  margin-left: 4px;
  vertical-align: middle;
}
.dlg-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.shared {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 8px 10px;
  background: var(--bg-inset);
  border-radius: 4px;
}
.form-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.field-label {
  font-size: 11px;
  color: var(--text-faint);
  min-width: 56px;
  flex-shrink: 0;
}
/* The prerequisite editor stretches across the row next to its label. */
.form-row .dep-editor {
  flex: 1;
  min-width: 0;
}
.field-label.required::after {
  content: ' *';
  color: var(--amber);
}
.field-hint {
  font-size: 10px;
  color: var(--text-ghost);
}
.field-hint.warn {
  color: var(--amber);
}
.seq-hint {
  color: var(--text-muted);
}
.input {
  flex: 1;
  min-width: 120px;
  background: var(--bg-input);
  border: 1px solid var(--border-strong);
  color: var(--text-bright);
  border-radius: 3px;
  padding: 4px 8px;
  font-size: 12px;
  font-family: inherit;
}
.input.small {
  flex: 0 1 260px;
}
.input:focus,
.textarea:focus,
.select:focus {
  outline: none;
  border-color: var(--accent-focus);
}
.textarea {
  width: 100%;
  box-sizing: border-box;
  background: var(--bg-input);
  border: 1px solid var(--border-strong);
  color: var(--text-bright);
  border-radius: 3px;
  padding: 6px 8px;
  font-size: 12px;
  font-family: inherit;
  resize: vertical;
}
.batch-input {
  font-family: ui-monospace, 'Cascadia Code', monospace;
}
.select {
  background: var(--bg-input);
  border: 1px solid var(--border-strong);
  color: var(--text);
  border-radius: 3px;
  padding: 4px 8px;
  font-size: 12px;
  font-family: inherit;
}
.counter {
  font-size: 10px;
  color: var(--text-ghost);
  margin-left: auto;
}
.quick-roles {
  display: flex;
  gap: 4px;
}
.chip-btn {
  background: var(--bg-widget);
  border: 1px solid var(--border-widget);
  color: var(--text-faint);
  border-radius: 10px;
  padding: 1px 8px;
  font-size: 10px;
  font-family: inherit;
  cursor: pointer;
}
.chip-btn:hover {
  background: var(--bg-widget-hover);
  color: var(--text-bright);
}
.conflict {
  font-size: 11px;
  padding: 4px 8px;
  border-radius: 3px;
}
.conflict.error {
  background: var(--danger-wash);
  color: var(--danger-text);
  border: 1px solid var(--danger-border);
}
.conflict.info {
  background: var(--chip-amber-bg);
  color: var(--amber);
}
.batch-hint {
  font-size: 11px;
  color: var(--text-muted);
  line-height: 1.5;
}
.batch-hint code,
.tpl-fix-hint code {
  font-family: ui-monospace, 'Cascadia Code', monospace;
  background: var(--bg-widget);
  padding: 0 3px;
  border-radius: 2px;
}
.batch-preview {
  border: 1px solid var(--border);
  border-radius: 3px;
  overflow: hidden;
}
.batch-preview-head {
  padding: 4px 8px;
  font-size: 10px;
  color: var(--text-muted);
  background: var(--bg-inset);
  border-bottom: 1px solid var(--border-faint);
}
.batch-row {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 2px 8px;
  font-size: 11px;
}
.batch-row.bad {
  background: var(--danger-wash);
}
.b-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-bright);
}
.b-role,
.b-seq {
  width: 70px;
  color: var(--text-faint);
  flex-shrink: 0;
}
.b-review {
  font-size: 9px;
  padding: 0 4px;
  border-radius: 2px;
  background: var(--chip-blue-bg);
  color: var(--accent-soft);
}
.b-error {
  color: var(--danger-text);
  font-size: 10px;
}
.tpl-layout {
  display: flex;
  gap: 12px;
  min-height: 0;
}
.tpl-list {
  width: 210px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
  max-height: 380px;
  overflow-y: auto;
}
.tpl-item {
  display: flex;
  align-items: center;
  gap: 6px;
  background: var(--bg-inset);
  border: 1px solid transparent;
  border-radius: 3px;
  padding: 5px 8px;
  font-size: 11px;
  font-family: inherit;
  color: var(--text);
  cursor: pointer;
  text-align: left;
}
.tpl-item:hover {
  background: var(--bg-hover);
}
.tpl-item.active {
  border-color: var(--accent-focus);
  background: var(--bg-selected);
}
.tpl-item.bad {
  color: var(--danger-text);
}
.tpl-item-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tpl-item-id {
  font-size: 9px;
  color: var(--text-ghost);
}
.tpl-item-bad {
  font-size: 9px;
  padding: 0 3px;
  border-radius: 2px;
  background: var(--chip-red-bg);
}
.tpl-right {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.tpl-fix {
  border: 1px solid var(--danger-border);
  background: var(--danger-wash);
  border-radius: 3px;
  padding: 6px 8px;
}
.tpl-fix-line {
  font-size: 11px;
  color: var(--danger-text);
}
.tpl-fix-hint {
  margin-top: 4px;
  font-size: 10px;
  color: var(--text-muted);
}
.dlg-error {
  padding: 6px 8px;
  background: var(--danger-wash);
  color: var(--danger-text);
  border: 1px solid var(--danger-border);
  border-radius: 3px;
  font-size: 11px;
}
.dlg-foot {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 14px;
  border-top: 1px solid var(--border);
}
.foot-spacer {
  flex: 1;
}
.foot-hint {
  font-size: 10px;
  color: var(--text-ghost);
}
.btn {
  background: var(--bg-widget);
  border: 1px solid var(--border-widget);
  color: var(--text);
  border-radius: 3px;
  padding: 4px 12px;
  font-size: 12px;
  font-family: inherit;
  cursor: pointer;
}
.btn:hover:not(:disabled) {
  background: var(--bg-widget-hover);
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
.mono {
  font-family: ui-monospace, 'Cascadia Code', monospace;
}
@media (max-width: 768px) {
  .dlg {
    width: 100%;
    max-height: 100vh;
    height: 100%;
    border-radius: 0;
  }
  .tpl-layout {
    flex-direction: column;
  }
  .tpl-list {
    width: 100%;
    max-height: 140px;
  }
}
</style>
