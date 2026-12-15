<template>
  <div class="wi-search">
    <div class="ws-bar">
      <select v-model="type" class="select small ws-type" title="Search field">
        <option v-for="t in TYPES" :key="t.value" :value="t.value">{{ t.label }}</option>
      </select>
      <input
        ref="inputEl"
        v-model="query"
        class="input small ws-input"
        :placeholder="hint"
        @focus="open = true"
        @keydown.esc="close"
      />
      <label class="ws-neg" title="Invert: exclude matching items">
        <input v-model="negate" type="checkbox" />
        Not
      </label>
    </div>
    <div v-if="open && results.length" class="ws-results">
      <button
        v-for="item in results"
        :key="item.wi_number"
        class="ws-row"
        :title="item.description || item.name"
        @mousedown.prevent="pick(item)"
      >
        <span class="ws-wi mono">{{ item.display }}</span>
        <span class="ws-name">{{ item.name }}</span>
        <span v-if="item.role" class="ws-role">{{ item.role }}</span>
        <WbsStatusBadge :status="item.status" :review-result="item.review_result" :attention="item.attention" />
      </button>
    </div>
    <div v-else-if="open && query.trim()" class="ws-empty">No matching WorkItem</div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import type { WbsItem } from '../../types'
import WbsStatusBadge from './WbsStatusBadge.vue'
import { matchesFilters, parseActivityDuration, type Filter, type FilterType } from './itemFilter'

/**
 * Reusable WorkItem search box: it speaks the same condition language as the
 * WorkItems filter bar (`itemFilter.ts`), so "find a WI" behaves the same
 * everywhere. The caller supplies the candidate list.
 */
const props = withDefaults(
  defineProps<{
    items: WbsItem[]
    /** WIs that must not be offered (already picked, itself, …). */
    exclude?: number[]
    placeholder?: string
    limit?: number
  }>(),
  { exclude: () => [], placeholder: 'Search WI (name/status/role/project)', limit: 8 },
)

const emit = defineEmits<{ (e: 'pick', item: WbsItem): void }>()

const TYPES: { value: FilterType; label: string }[] = [
  { value: 'name', label: 'Name' },
  { value: 'status', label: 'Status' },
  { value: 'role', label: 'Role' },
  { value: 'project', label: 'Project' },
  { value: 'activity', label: 'Activity' },
]

const type = ref<FilterType>('name')
const query = ref('')
const negate = ref(false)
const open = ref(false)
const inputEl = ref<HTMLInputElement | null>(null)

// "Last activity" takes a duration ("30m" / "6h" / "7d") instead of a name.
const hint = computed(() => (type.value === 'activity' ? 'Active within (30m / 6h / 7d)' : props.placeholder))

// A single condition, expressed with the shared filter model.
const conditions = computed<Filter[]>(() => {
  const value = query.value.trim()
  if (!value) return []
  if (type.value === 'activity' && parseActivityDuration(value) === null) return []
  return [{ type: type.value, value, negate: negate.value }]
})

const results = computed<WbsItem[]>(() => {
  if (!conditions.value.length) return []
  return props.items
    .filter((item) => !props.exclude.includes(item.wi_number))
    .filter((item) => matchesFilters(item, conditions.value))
    .slice(0, props.limit)
})

function pick(item: WbsItem) {
  emit('pick', item)
  query.value = ''
  open.value = false
}

function close() {
  open.value = false
  inputEl.value?.blur()
}

defineExpose({ focus: () => inputEl.value?.focus() })
</script>

<style scoped>
.wi-search {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.ws-bar {
  display: flex;
  align-items: center;
  gap: 6px;
}
.ws-type {
  flex-shrink: 0;
}
.ws-input {
  flex: 1;
  min-width: 120px;
}
.ws-neg {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  font-size: 11px;
  color: var(--text-muted);
  cursor: pointer;
  user-select: none;
  flex-shrink: 0;
}
.ws-results {
  position: absolute;
  top: 100%;
  left: 0;
  right: 0;
  z-index: 20;
  margin-top: 2px;
  max-height: 220px;
  overflow-y: auto;
  background: var(--bg-panel);
  border: 1px solid var(--border);
  border-radius: 6px;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
}
.ws-row {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  background: none;
  border: none;
  border-bottom: 1px solid var(--border-faint);
  color: var(--text);
  font-size: 12px;
  font-family: inherit;
  text-align: left;
  padding: 5px 8px;
  cursor: pointer;
}
.ws-row:last-child {
  border-bottom: none;
}
.ws-row:hover {
  background: var(--bg-hover);
}
.ws-wi {
  color: var(--accent-text);
  flex-shrink: 0;
}
.ws-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-bright);
}
.ws-role {
  font-size: 11px;
  color: var(--text-ghost);
  flex-shrink: 0;
}
.ws-empty {
  position: absolute;
  top: 100%;
  left: 0;
  right: 0;
  z-index: 20;
  margin-top: 2px;
  padding: 6px 8px;
  font-size: 11px;
  color: var(--text-ghost);
  background: var(--bg-panel);
  border: 1px solid var(--border);
  border-radius: 6px;
}
/* Phone widths: field select + query + "Not" no longer fit on one line, so
   wrap them instead of letting the checkbox fall off the right edge. */
@media (max-width: 768px) {
  .ws-bar {
    flex-wrap: wrap;
  }
  .ws-input {
    flex: 1 1 120px;
    min-width: 0;
  }
}
</style>
