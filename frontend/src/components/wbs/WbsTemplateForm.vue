<template>
  <div class="tpl-form">
    <div v-if="!template" class="tpl-empty">选择左侧模板</div>
    <template v-else>
      <div class="tpl-head">
        <span class="tpl-name">{{ template.name }}</span>
        <span class="tpl-id mono">{{ template.id }}</span>
        <span v-if="template.node_count" class="tpl-count">{{ template.node_count }} 个节点</span>
      </div>
      <p v-if="template.description" class="tpl-desc">{{ template.description }}</p>

      <div v-if="template.errors.length" class="tpl-errors">
        <div v-for="(err, i) in template.errors" :key="i" class="tpl-error">{{ err }}</div>
      </div>

      <div v-if="template.params.length" class="params">
        <label v-for="param in template.params" :key="param.name" class="param">
          <span class="param-label">
            {{ param.name }}<span v-if="param.required" class="req">*</span>
          </span>
          <input
            v-model="values[param.name]"
            class="param-input"
            :placeholder="param.default ?? ''"
            :disabled="readonly"
          />
          <span v-if="param.description" class="param-help">{{ param.description }}</span>
        </label>
      </div>
      <div v-else class="tpl-hint">该模板没有参数</div>

      <div class="tpl-actions">
        <button class="act primary" :disabled="readonly || busy || !!missing" @click="preview">
          {{ previewResult ? '重新预览' : '预览' }}
        </button>
        <button
          v-if="previewResult"
          class="act primary"
          :disabled="readonly || busy"
          @click="apply"
        >
          确认写入
        </button>
        <span v-if="missing" class="tpl-hint warn">缺少必填参数：{{ missing.join(', ') }}</span>
      </div>

      <div v-if="error" class="tpl-error banner">{{ error }}</div>

      <div v-if="previewResult" class="preview">
        <div class="preview-head">
          <button class="preview-toggle" @click="previewOpen = !previewOpen">
            <span class="ms ms-expand preview-arrow" :class="{ open: previewOpen }"></span>
            结构预览（{{ plannedRows.length }} 个节点）
          </button>
          <span v-if="renumberCount" class="preview-warn">将重排 {{ renumberCount }} 个兄弟</span>
        </div>
        <div v-show="previewOpen" class="preview-body">
          <div
            v-for="(row, i) in plannedRows"
            :key="i"
            class="preview-row"
            :style="{ paddingLeft: `${8 + row.depth * 16}px` }"
          >
            <span class="p-seq mono">{{ row.node.sequence_num }}</span>
            <span class="p-name">{{ row.node.name }}</span>
            <span v-if="row.node.role" class="p-role">
              {{ row.node.role }}<span v-if="row.node.lane" class="lane-mark">#{{ row.node.lane }}</span>
            </span>
            <span v-if="row.node.is_review_wi" class="p-review">评审</span>
          </div>
        </div>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import type { WbsTemplate, WbsWriteResult } from '../../types'
import { useStore } from '../../store'

const props = withDefaults(
  defineProps<{
    template: WbsTemplate | null
    parentWi: number | null
    projectId: string | null
    place?: string
    anchor?: number | null
  }>(),
  { place: 'end', anchor: null },
)

const emit = defineEmits<{
  applied: [result: WbsWriteResult]
}>()

const { applyWbsTemplate } = useStore()

const values = reactive<Record<string, string>>({})
const previewResult = ref<WbsWriteResult | null>(null)
const previewOpen = ref(true)
const busy = ref(false)
const error = ref('')

const readonly = computed(() => !!props.template?.errors.length)

watch(
  () => props.template?.id,
  () => {
    for (const key of Object.keys(values)) delete values[key]
    for (const param of props.template?.params ?? []) {
      values[param.name] = param.default ?? ''
    }
    previewResult.value = null
    error.value = ''
  },
  { immediate: true },
)

const missing = computed(() =>
  (props.template?.params ?? [])
    .filter((p) => p.required && !(values[p.name] ?? '').trim())
    .map((p) => p.name),
)

// The preview belongs to the exact payload it was computed from.
watch(
  () =>
    JSON.stringify([props.template?.id, props.parentWi, props.projectId, props.place, props.anchor, { ...values }]),
  () => {
    previewResult.value = null
  },
)

interface PlannedNode {
  name: string
  role: string | null
  lane: string | null
  sequence_num: number
  is_review_wi?: boolean
  children?: PlannedNode[]
}

interface PlannedRow {
  node: PlannedNode
  depth: number
}

function readPlanned(result: WbsWriteResult | null): PlannedNode[] {
  return (result?.planned ?? []) as PlannedNode[]
}

const plannedRows = computed<PlannedRow[]>(() => {
  const out: PlannedRow[] = []
  const walk = (nodes: PlannedNode[], depth: number) => {
    for (const node of nodes) {
      out.push({ node, depth })
      if (node.children?.length) walk(node.children, depth + 1)
    }
  }
  walk(readPlanned(previewResult.value), 0)
  return out
})

const renumberCount = computed(() => previewResult.value?.renumber?.length ?? 0)

// The values the backend receives: blank optional params are dropped so the
// template's own default applies.
function filledValues(): Record<string, string> {
  const out: Record<string, string> = {}
  for (const [key, value] of Object.entries(values)) {
    if (value.trim()) out[key] = value.trim()
  }
  return out
}

function body(dryRun: boolean) {
  return {
    values: filledValues(),
    parent_wi: props.parentWi,
    project: props.projectId,
    place: props.place,
    anchor: props.anchor,
    dry_run: dryRun,
  }
}

async function preview() {
  if (!props.template || busy.value) return
  busy.value = true
  error.value = ''
  try {
    previewResult.value = await applyWbsTemplate(props.template.id, body(true))
    previewOpen.value = true
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    busy.value = false
  }
}

async function apply() {
  if (!props.template || busy.value) return
  busy.value = true
  error.value = ''
  try {
    const result = await applyWbsTemplate(props.template.id, body(false))
    previewResult.value = null
    emit('applied', result)
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    busy.value = false
  }
}
</script>

<style scoped>
.tpl-form {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-height: 0;
}
.tpl-empty {
  color: var(--text-ghost);
  font-size: 12px;
  padding: 12px 0;
}
.tpl-head {
  display: flex;
  align-items: baseline;
  gap: 8px;
}
.tpl-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-bright);
}
.tpl-id {
  font-size: 10px;
  color: var(--text-ghost);
}
.tpl-count {
  font-size: 10px;
  color: var(--text-muted);
}
.tpl-desc {
  margin: 0;
  font-size: 11px;
  color: var(--text-faint);
  line-height: 1.5;
}
.tpl-errors {
  border: 1px solid var(--danger-border);
  background: var(--danger-wash);
  border-radius: 3px;
  padding: 6px 8px;
}
.tpl-error {
  font-size: 11px;
  color: var(--danger-text);
}
.tpl-error.banner {
  padding: 6px 8px;
  background: var(--danger-wash);
  border-radius: 3px;
}
.params {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: 8px;
}
.param {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.param-label {
  font-size: 11px;
  color: var(--text-faint);
}
.req {
  color: var(--amber);
  margin-left: 2px;
}
.param-input {
  background: var(--bg-input);
  border: 1px solid var(--border-strong);
  color: var(--text-bright);
  border-radius: 3px;
  padding: 4px 8px;
  font-size: 12px;
  font-family: inherit;
}
.param-input:focus {
  outline: none;
  border-color: var(--accent-focus);
}
.param-help {
  font-size: 10px;
  color: var(--text-ghost);
}
.tpl-hint {
  font-size: 11px;
  color: var(--text-ghost);
}
.tpl-hint.warn {
  color: var(--amber);
}
.tpl-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.act {
  background: var(--bg-widget);
  border: 1px solid var(--border-widget);
  color: var(--text);
  border-radius: 3px;
  padding: 3px 10px;
  font-size: 11px;
  font-family: inherit;
  cursor: pointer;
}
.act:hover:not(:disabled) {
  background: var(--bg-widget-hover);
}
.act.primary {
  background: var(--accent);
  border-color: var(--accent);
  color: var(--text-contrast);
}
.act.primary:hover:not(:disabled) {
  background: var(--accent-hover);
}
.act:disabled {
  opacity: 0.45;
  cursor: default;
}
.preview {
  border: 1px solid var(--border);
  border-radius: 3px;
  background: var(--bg-inset);
}
.preview-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 8px;
  border-bottom: 1px solid var(--border-faint);
}
.preview-toggle {
  display: flex;
  align-items: center;
  gap: 4px;
  background: none;
  border: none;
  color: var(--text);
  font-size: 11px;
  font-family: inherit;
  cursor: pointer;
  padding: 0;
}
.preview-arrow {
  font-size: 13px;
  color: var(--text-muted);
  transition: transform 0.12s;
}
.preview-arrow.open {
  transform: rotate(90deg);
}
.preview-warn {
  font-size: 10px;
  color: var(--amber);
  margin-left: auto;
}
.preview-body {
  max-height: 240px;
  overflow-y: auto;
  padding: 4px 0;
}
.preview-row {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 2px 8px;
  font-size: 11px;
}
.p-seq {
  color: var(--text-faint);
  width: 46px;
  flex-shrink: 0;
  text-align: right;
}
.p-name {
  color: var(--text-bright);
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.p-role {
  color: var(--text-muted);
  font-size: 10px;
}
.lane-mark {
  color: var(--accent-soft);
  margin-left: 2px;
}
.p-review {
  font-size: 9px;
  padding: 0 4px;
  border-radius: 2px;
  background: var(--chip-blue-bg);
  color: var(--accent-soft);
}
.mono {
  font-family: ui-monospace, 'Cascadia Code', monospace;
}
</style>
