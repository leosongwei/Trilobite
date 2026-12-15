<template>
  <div v-if="open" class="dlg-overlay" @click.self="close">
    <div class="dlg">
      <header class="dlg-head">
        <span class="dlg-title">New WorkItem</span>
        <button class="dlg-close" title="Close" @click="close"><span class="ms ms-close"></span></button>
      </header>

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

          <div v-if="parentNum !== null" class="form-row">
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

        <div class="form-row">
          <label class="field-label required">Name</label>
          <input v-model="name" class="input" maxlength="200" placeholder="Task name" />
          <span class="counter">{{ name.length }}/200</span>
        </div>
        <div class="form-row">
          <label class="field-label">Description</label>
          <WbsDescriptionEditor v-model="description" v-model:images="images" :rows="3" />
          <span class="counter">{{ description.length }}/2000</span>
        </div>
        <div class="form-row">
          <label class="field-label">Role</label>
          <input v-model="role" class="input small" placeholder="leave empty = user (you do it)" />
          <div class="quick-roles">
            <button v-for="r in ROLE_PRESETS" :key="r" class="chip-btn" @click="role = r">{{ r }}</button>
          </div>
        </div>
        <div v-if="parentNum !== null" class="form-row">
          <label class="field-label">Seq</label>
          <input v-model="seqInput" class="input small" :placeholder="suggestedSeq === null ? '' : String(suggestedSeq)" />
        </div>
        <div v-else class="form-row">
          <label class="field-label">Order</label>
          <span class="field-hint">
            Top-level WIs have no seq: they are independent, each one runs as soon as a lane is free
          </span>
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

        <div v-if="error" class="dlg-error">{{ error }}</div>
      </div>

      <footer class="dlg-foot">
        <span class="foot-spacer"></span>
        <button class="btn primary" :disabled="busy" @click="submit">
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
import type { WbsImage } from '../../types'
import WbsChildTable from './WbsChildTable.vue'
import WbsDepEditor from './WbsDepEditor.vue'
import WbsDescriptionEditor from './WbsDescriptionEditor.vue'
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

const parentInput = ref('')
const projectId = ref<string | null>(null)
const place = ref<'end' | 'before' | 'after'>('end')
const anchorInput = ref('')

const name = ref('')
const description = ref('')
/** Images attached to the description (structured, saved with the item). */
const images = ref<WbsImage[]>([])
const role = ref('')
const seqInput = ref('')
const isReview = ref(false)
/** Sub-items of the WI being created; each row is an atomic task. */
const childRows = ref<ChildRow[]>([])
/** Prerequisites of the WI being created (existing WIs only). */
const dependsOn = ref<number[]>([])
const hasChildRows = computed(() => childRows.value.length > 0)

const busy = ref(false)
const error = ref('')

const projects = computed(() => state.wbs.projects)

watch(
  () => props.open,
  (open) => {
    if (!open) return
    parentInput.value = props.parentWi ? String(props.parentWi) : ''
    projectId.value = defaultProjectId.value
    place.value = 'end'
    anchorInput.value = ''
    name.value = ''
    description.value = ''
    images.value = []
    role.value = ''
    seqInput.value = ''
    isReview.value = false
    childRows.value = []
    dependsOn.value = []
    error.value = ''
  },
  { immediate: true },
)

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
    .sort((a, b) => (a.sequence_num ?? 0) - (b.sequence_num ?? 0) || a.wi_number - b.wi_number)
})

const SEQ_STEP = 100

// Top-level items are unordered: no sequence number is suggested for them.
const suggestedSeq = computed<number | null>(() => {
  if (parentNum.value === null) return null
  if (!siblings.value.length) return SEQ_STEP
  const max = Math.max(...siblings.value.map((s) => s.sequence_num ?? 0))
  return max + SEQ_STEP
})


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

const plannedSeqHint = computed(() => {
  if (place.value !== 'end') return ''
  const seq = seqInput.value.trim() ? Number(seqInput.value) : suggestedSeq.value
  return seq ? `Sequences to be used: ${seq}` : ''
})

function itemPayload(): Record<string, unknown>[] {
  // Top-level items have no sequence number: ignore a stale value from a
  // parent that was typed and then cleared.
  const seq = parentNum.value !== null && seqInput.value.trim() ? Number(seqInput.value) : null
  // A WI with children is a grouping node: it carries no role/review flag and
  // its children are the executable (atomic) tasks. Without children the WI is
  // itself a task; an empty role means "a human does it" (backend defaults it
  // to "user" too, so the tool/REST paths agree).
  if (hasChildRows.value) {
    return [
      {
        name: name.value.trim(),
        description: description.value,
        images: images.value,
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
      images: images.value,
      role: role.value.trim() || 'user',
      sequence_num: seq !== null && !Number.isNaN(seq) ? seq : null,
      is_review_wi: isReview.value,
      depends_on: dependsOn.value,
    },
  ]
}

function validate(): string {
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
      // Top-level items are unordered: no insertion point applies to them.
      place: parentNum.value === null ? 'end' : place.value,
      anchor: parentNum.value === null ? null : anchorNum.value,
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
}
</style>
