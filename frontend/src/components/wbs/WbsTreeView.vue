<template>
  <div class="wbs-tree">
    <template v-if="rows.length">
      <div
        v-for="row in rows"
        :key="row.item.wi_number"
        class="tree-row"
        :class="{
          selected: row.item.wi_number === selected,
          working: isWorking(row.item),
          todo: isTodo(row.item),
          attention: !!row.item.attention,
          leaf: !row.hasChildren,
        }"
        @click="emit('select', row.item.wi_number)"
      >
        <!-- Only the first cell is indented: the trailing columns are shared
             tracks, so role / status / seq line up across every row. -->
        <span class="tree-main" :style="{ paddingLeft: `${8 + row.depth * 16}px` }">
          <span
            class="tree-arrow ms ms-expand"
            :class="{ open: isExpanded(row.item.wi_number), hidden: !row.hasChildren }"
            @click.stop="row.hasChildren && toggle(row.item.wi_number)"
          ></span>
          <span class="tree-wi mono">{{ row.item.display }}</span>
          <span class="tree-name" :title="row.item.description || row.item.name">
            <span v-if="row.item.iteration > 0" class="iter-mark" title="Task copied by iteration">↳</span>
            {{ row.item.name }}
          </span>
        </span>
        <span
          class="tree-role"
          :class="{ muted: !row.item.role }"
          :title="row.item.role ? `role ${row.item.role}` : 'Grouped node, not executable'"
        >
          {{ row.item.role || 'grouped' }}
        </span>
        <WbsStatusBadge :status="row.item.status" :review-result="row.item.review_result" :attention="row.item.attention" />
        <!-- The cell stays even without prerequisites: it holds the track. -->
        <span class="tree-dep-cell">
          <span v-if="row.item.depends_on?.length" class="tree-dep" :title="depTitle(row.item)">
            {{ row.item.depends_on.length }} prereq
          </span>
        </span>
        <span class="tree-seq mono">{{ row.item.sequence_num ?? '' }}</span>
        <span class="tree-actions">
          <button class="row-btn" title="Details" @click.stop="emit('select', row.item.wi_number)">
            <span class="ms ms-description"></span>
          </button>
          <button
            v-if="isTerminal(row.item)"
            class="row-btn danger text"
            title="Delete recursively (including completed subtasks)"
            :disabled="busy"
            @click.stop="emit('delete', row.item.wi_number)"
          >
            Delete
          </button>
          <button
            v-else
            class="row-btn danger"
            title="Cancel WI"
            :disabled="busy"
            @click.stop="emit('cancel', row.item.wi_number)"
          >
            <span class="ms ms-close"></span>
          </button>
        </span>
      </div>
    </template>
    <div v-else class="wbs-empty">{{ emptyText }}</div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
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

const STORAGE_KEY = 'trilobite.wbs.tree'

function loadExpanded(): Set<number> {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    if (!raw) return new Set()
    const parsed: unknown = JSON.parse(raw)
    return new Set(Array.isArray(parsed) ? parsed.filter((x): x is number => typeof x === 'number') : [])
  } catch {
    return new Set()
  }
}

const expanded = ref<Set<number>>(loadExpanded())

watch(
  expanded,
  (s) => localStorage.setItem(STORAGE_KEY, JSON.stringify([...s])),
  { deep: true },
)

function isExpanded(wi: number): boolean {
  return expanded.value.has(wi)
}

function toggle(wi: number) {
  const next = new Set(expanded.value)
  if (next.has(wi)) next.delete(wi)
  else next.add(wi)
  expanded.value = next
}

interface TreeRow {
  item: WbsItem
  depth: number
  hasChildren: boolean
}

// The whole item list arrives in one response, so the tree is built here
// rather than by walking /tree: a children map plus a depth-first flatten of
// the expanded nodes. An item whose parent is missing from the list (a filter
// hid it) is promoted to a root so it does not vanish.
const tree = computed<{ children: Map<number, WbsItem[]>; roots: WbsItem[] }>(() => {
  const known = new Set(props.items.map((i) => i.wi_number))
  const children = new Map<number, WbsItem[]>()
  const roots: WbsItem[] = []
  for (const item of props.items) {
    const parent = item.parent_wi
    if (parent === null || !known.has(parent)) {
      roots.push(item)
      continue
    }
    const list = children.get(parent)
    if (list) list.push(item)
    else children.set(parent, [item])
  }
  // Top-level items have no sequence number; within one parent they all have
  // one, so the fallback simply keeps the order total.
  const byOrder = (a: WbsItem, b: WbsItem) =>
    (a.sequence_num ?? 0) - (b.sequence_num ?? 0) || a.wi_number - b.wi_number
  roots.sort(byOrder)
  for (const list of children.values()) list.sort(byOrder)
  return { children, roots }
})

const rows = computed<TreeRow[]>(() => {
  const out: TreeRow[] = []
  const walk = (items: WbsItem[], depth: number) => {
    for (const item of items) {
      const kids = tree.value.children.get(item.wi_number) ?? []
      out.push({ item, depth, hasChildren: kids.length > 0 })
      if (kids.length && expanded.value.has(item.wi_number)) walk(kids, depth + 1)
    }
  }
  walk(tree.value.roots, 0)
  return out
})

function isTodo(item: WbsItem): boolean {
  return item.role === 'user' && item.status !== 'CAN' && item.status !== 'CLS'
}

// Working or blocked on a human: the row gets the green highlight.
function isWorking(item: WbsItem): boolean {
  return item.status === 'WRK' || !!item.attention
}
</script>

<style scoped>
.wbs-tree {
  flex: 1;
  min-height: 0;
  overflow: auto;
  padding: 4px 0;
  /* The whole tree is one grid and every row subgrids it, so the trailing
     columns (role / status / prereq / seq / actions) share their tracks and
     line up vertically no matter how long the name or how deep the indent.
     The px template is the fallback for browsers without subgrid. */
  display: grid;
  grid-template-columns: minmax(0, 1fr) 52px 92px 46px 40px 44px;
  grid-template-columns: minmax(0, 1fr) repeat(5, max-content);
  align-content: start;
  column-gap: 6px;
}
.tree-row {
  grid-column: 1 / -1;
  display: grid;
  grid-template-columns: minmax(0, 1fr) 52px 92px 46px 40px 44px;
  grid-template-columns: subgrid;
  align-items: center;
  column-gap: 6px;
  padding: 3px 0;
  cursor: pointer;
  font-size: 12px;
  /* Inset shadow instead of a border: a border on the subgrid would inset its
     tracks away from the ones the other rows share. */
  box-shadow: inset 2px 0 0 transparent;
}
.tree-row:hover {
  background: var(--bg-hover);
}
.tree-row.working {
  background: var(--row-working-bg);
}
.tree-row.selected {
  background: var(--bg-selected);
}
/* Selected while working: the two highlights alternate as diagonal stripes. */
.tree-row.working.selected {
  background: repeating-linear-gradient(
    135deg,
    var(--bg-selected) 0 6px,
    var(--row-working-bg) 6px 12px
  );
}
.tree-row.todo {
  box-shadow: inset 2px 0 0 var(--amber);
}
.tree-row.attention {
  box-shadow: inset 2px 0 0 var(--warning);
}
.tree-main {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.tree-arrow {
  width: 16px;
  flex-shrink: 0;
  color: var(--text-muted);
  font-size: 14px;
  text-align: center;
  transition: transform 0.12s;
  /* ms-expand points down; rotate to point right when collapsed. */
  transform: rotate(-90deg);
}
.tree-arrow.open {
  transform: none;
}
.tree-arrow.hidden {
  visibility: hidden;
}
.tree-wi {
  color: var(--accent-text);
  flex-shrink: 0;
  font-size: 11px;
}
.tree-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-bright);
}
.iter-mark {
  color: var(--text-muted);
  margin-right: 2px;
}
.tree-role {
  font-size: 10px;
  padding: 1px 5px;
  border-radius: 2px;
  background: var(--bg-widget);
  color: var(--text-faint);
  justify-self: start;
  white-space: nowrap;
}
.tree-role.muted {
  background: none;
  color: var(--text-ghost);
}
.tree-dep-cell {
  justify-self: start;
}
.tree-dep {
  display: block;
  font-size: 9px;
  padding: 1px 4px;
  border-radius: 2px;
  background: var(--chip-amber-bg);
  color: var(--amber);
  white-space: nowrap;
}
.tree-seq {
  color: var(--text-ghost);
  font-size: 11px;
  text-align: right;
  justify-self: end;
}
.tree-actions {
  display: flex;
  gap: 2px;
  justify-content: flex-end;
  justify-self: end;
  padding-right: 8px;
}
.mono {
  font-family: ui-monospace, 'Cascadia Code', monospace;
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
.tree-row:hover .row-btn {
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
  grid-column: 1 / -1;
  padding: 24px 16px;
  color: var(--text-ghost);
  font-size: 13px;
}
</style>
