<template>
  <div class="dep-editor">
    <div v-if="current.length" class="dep-chips">
      <span v-for="dep in current" :key="dep" class="dep-chip" :title="chipTitle(dep)">
        <span class="dep-wi mono">{{ label(dep) }}</span>
        <span class="dep-name">{{ itemName(dep) }}</span>
        <WbsStatusBadge v-if="find(dep)" :status="find(dep)!.status" :review-result="find(dep)!.review_result" :attention="find(dep)!.attention" />
        <span v-else class="dep-gone">deleted</span>
        <button v-if="!readonly" class="dep-x" title="Remove this prerequisite" @click="drop(dep)">
          <span class="ms ms-close"></span>
        </button>
      </span>
    </div>
    <div v-else class="dep-empty">No prerequisites: it starts when its turn comes.</div>

    <WbsItemSearch
      v-if="!readonly"
      :items="available"
      :exclude="excluded"
      placeholder="Search WI to add as prerequisite"
      @pick="add"
    />

    <div v-if="saveLabel && dirty" class="dep-foot">
      <span class="dep-dirty">Prerequisites modified</span>
      <span class="dep-gap"></span>
      <button class="dep-btn" :disabled="busy" @click="reset">Discard</button>
      <button class="dep-btn primary" :disabled="busy || !!error" @click="save">{{ saveLabel }}</button>
    </div>
    <div v-if="error" class="dep-error">{{ error }}</div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { WbsItem } from '../../types'
import WbsItemSearch from './WbsItemSearch.vue'
import WbsStatusBadge from './WbsStatusBadge.vue'

/**
 * Prerequisite editor (``depends_on``). Used by the create dialog (plain
 * v-model, written with the rest of the WI) and by the detail drawer, where
 * changes stay local until the caller's Save is clicked.
 */
const props = withDefaults(
  defineProps<{
    modelValue: number[]
    /** Every WI in the library, for the search box and the chip labels. */
    items: WbsItem[]
    /** The WI being edited: excluded from its own prerequisites. */
    self?: number | null
    readonly?: boolean
    busy?: boolean
    /** When set, a Save button appears and edits are staged. */
    saveLabel?: string
  }>(),
  { self: null, readonly: false, busy: false, saveLabel: '' },
)

const emit = defineEmits<{
  (e: 'update:modelValue', deps: number[]): void
  (e: 'save', deps: number[]): void
}>()

const draft = ref<number[]>([...props.modelValue])
const error = ref('')

const byNumber = computed(() => new Map(props.items.map((item) => [item.wi_number, item])))
const current = computed(() => (props.saveLabel ? draft.value : props.modelValue))
const excluded = computed(() => [...current.value, ...(props.self ? [props.self] : [])])
// Descendants cannot be prerequisites either (that would close a loop through
// the tree); the backend rejects it, we just do not offer them.
const available = computed(() => props.items.filter((item) => item.wi_number !== props.self))

const dirty = computed(() => {
  const a = [...draft.value].sort((x, y) => x - y).join(',')
  const b = [...props.modelValue].sort((x, y) => x - y).join(',')
  return a !== b
})

watch(
  () => props.modelValue,
  (deps) => {
    // Never clobber unsaved edits from a background refresh.
    if (!dirty.value) draft.value = [...deps]
  },
)

function find(wi: number): WbsItem | undefined {
  return byNumber.value.get(wi)
}

function label(wi: number): string {
  return `WI${String(wi).padStart(5, '0')}`
}

function itemName(wi: number): string {
  return find(wi)?.name ?? '(missing)'
}

function chipTitle(wi: number): string {
  const item = find(wi)
  return item ? `${label(wi)} ${item.name} [${item.status}]` : `${label(wi)} missing`
}

function commit(next: number[]) {
  draft.value = next
  error.value = ''
  emit('update:modelValue', next)
}

function add(item: WbsItem) {
  if (current.value.includes(item.wi_number)) return
  commit([...current.value, item.wi_number])
}

function drop(wi: number) {
  commit(current.value.filter((dep) => dep !== wi))
}

function reset() {
  draft.value = [...props.modelValue]
  error.value = ''
}

function save() {
  if (!dirty.value) return
  emit('save', draft.value)
}
</script>

<style scoped>
.dep-editor {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.dep-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.dep-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  background: var(--bg-widget);
  border: 1px solid var(--border);
  border-radius: 999px;
  padding: 2px 8px;
  font-size: 11px;
}
.dep-wi {
  color: var(--accent-text);
}
.dep-name {
  color: var(--text-muted);
  max-width: 220px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.dep-gone {
  color: var(--danger, #e06c75);
}
.dep-x {
  background: none;
  border: none;
  color: var(--text-ghost);
  cursor: pointer;
  padding: 0;
  font-size: 12px;
  line-height: 1;
}
.dep-x:hover {
  color: var(--danger, #e06c75);
}
.dep-empty {
  font-size: 11px;
  color: var(--text-ghost);
}
.dep-foot {
  display: flex;
  align-items: center;
  gap: 8px;
}
.dep-dirty {
  font-size: 11px;
  color: var(--amber);
}
.dep-gap {
  flex: 1;
}
.dep-btn {
  background: none;
  border: 1px solid var(--border);
  border-radius: 6px;
  color: var(--text-muted);
  font-size: 12px;
  padding: 4px 10px;
  cursor: pointer;
  font-family: inherit;
}
.dep-btn.primary {
  background: var(--accent, #2f6feb);
  border-color: transparent;
  color: #fff;
}
.dep-btn:disabled {
  opacity: 0.45;
  cursor: default;
}
.dep-error {
  font-size: 11px;
  color: var(--danger, #e06c75);
}
</style>
