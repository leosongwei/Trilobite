<template>
  <div v-if="open" class="dlg-overlay" @click.self="close">
    <div class="dlg">
      <header class="dlg-head">
        <span class="dlg-title">新建 WorkItem</span>
        <button class="dlg-close" title="关闭" @click="close"><span class="ms ms-close"></span></button>
      </header>

      <nav class="dlg-tabs">
        <button :class="{ active: tab === 'blank' }" @click="switchTab('blank')">空白</button>
        <button :class="{ active: tab === 'batch' }" @click="switchTab('batch')">批量</button>
        <button :class="{ active: tab === 'template' }" @click="switchTab('template')">
          从模板<span v-if="invalidTemplates" class="tab-dot" title="存在无效模板"></span>
        </button>
      </nav>

      <div class="dlg-body">
        <!-- shared: parent / project / insertion point -->
        <div class="shared">
          <div class="form-row">
            <label class="field-label">父 WI</label>
            <input
              v-model="parentInput"
              class="input small"
              placeholder="留空 = 顶层"
            />
            <span v-if="parentItem" class="field-hint">{{ parentItem.display }} {{ parentItem.name }}</span>
            <span v-else-if="parentInput.trim()" class="field-hint warn">找不到该 WI</span>
          </div>

          <div class="form-row">
            <label class="field-label">项目</label>
            <select v-if="!parentItem" v-model="projectId" class="select">
              <option :value="null">无项目</option>
              <option v-for="p in projects" :key="p.id" :value="p.id">
                {{ p.name }}{{ p.exists ? '' : '（目录不存在）' }}
              </option>
            </select>
            <span v-else class="field-hint">继承父：{{ parentItem.project_name || '无项目' }}</span>
          </div>

          <div class="form-row">
            <label class="field-label">插入位置</label>
            <select v-model="place" class="select">
              <option value="end">末尾</option>
              <option value="before">在…之前</option>
              <option value="after">在…之后</option>
            </select>
            <template v-if="place !== 'end'">
              <input v-model="anchorInput" class="input small" placeholder="兄弟 WI 号" />
              <span v-if="anchorError" class="field-hint warn">{{ anchorError }}</span>
            </template>
          </div>

          <div v-if="conflictHint" class="conflict" :class="conflictHint.level">{{ conflictHint.text }}</div>
          <div v-if="plannedSeqHint" class="field-hint seq-hint">{{ plannedSeqHint }}</div>
        </div>

        <!-- blank -->
        <template v-if="tab === 'blank'">
          <div class="form-row">
            <label class="field-label required">名称</label>
            <input v-model="name" class="input" maxlength="200" placeholder="任务名称" />
            <span class="counter">{{ name.length }}/200</span>
          </div>
          <div class="form-row">
            <label class="field-label">描述</label>
            <textarea v-model="description" class="textarea" maxlength="2000" rows="3"></textarea>
            <span class="counter">{{ description.length }}/2000</span>
          </div>
          <div class="form-row">
            <label class="field-label">角色</label>
            <input v-model="role" class="input small" placeholder="留空 = user（你来做）" />
            <div class="quick-roles">
              <button v-for="r in ROLE_PRESETS" :key="r" class="chip-btn" @click="role = r">{{ r }}</button>
            </div>
          </div>
          <div class="form-row">
            <label class="field-label">序号</label>
            <input v-model="seqInput" class="input small" :placeholder="suggestedSeq === null ? '' : String(suggestedSeq)" />
          </div>
          <div class="form-row">
            <label class="field-label">评审 WI</label>
            <input v-model="isReview" type="checkbox" :disabled="hasChildRows" />
            <span class="field-hint">
              {{
                hasChildRows
                  ? '有子 WI 时该 WI 是分解节点，不能当任务执行'
                  : '人工闸口：通过 / 驳回由你点'
              }}
            </span>
          </div>

          <!-- children: every row is an atomic task by default -->
          <WbsChildTable v-model="childRows" />
        </template>

        <!-- batch -->
        <template v-else-if="tab === 'batch'">
          <div class="batch-hint">
            每行 <code>名称 | 角色 | 序号 | review</code>，后三列可省略；序号留空按父下最大序号 +100 递增，写相同序号即让这几项同时开始。
          </div>
          <textarea
            v-model="batchText"
            class="textarea batch-input"
            rows="7"
            placeholder="拆解需求 | builder | 100&#10;写实现 | builder | 200&#10;代码评审 | reviewer | 300"
          ></textarea>
          <div v-if="batchRows.length" class="batch-preview">
            <div class="batch-preview-head">
              解析结果（{{ batchRows.length }} 行，{{ batchErrors }} 处有问题）
            </div>
            <div v-for="(row, i) in batchRows" :key="i" class="batch-row" :class="{ bad: row.error }">
              <span class="b-name">{{ row.name || '（空名称）' }}</span>
              <span class="b-role">{{ row.role || '-' }}</span>
              <span class="b-seq mono">{{ row.seq ?? `自动 ${autoSeq(i)}` }}</span>
              <span v-if="row.review" class="b-review">评审</span>
              <span v-if="row.error" class="b-error">{{ row.error }}</span>
            </div>
          </div>
        </template>

        <!-- template -->
        <template v-else>
          <div class="tpl-layout">
            <div class="tpl-list">
              <div v-if="!templates.length" class="field-hint">没有可用模板（~/.config/trilobite/wi_template/）</div>
              <button
                v-for="tpl in templates"
                :key="tpl.id"
                class="tpl-item"
                :class="{ active: tpl.id === templateId, bad: tpl.errors.length > 0 }"
                @click="templateId = tpl.id"
              >
                <span class="tpl-item-name">{{ tpl.name }}</span>
                <span class="tpl-item-id mono">{{ tpl.id }}</span>
                <span v-if="tpl.errors.length" class="tpl-item-bad">无效</span>
              </button>
            </div>
            <div class="tpl-right">
              <div v-if="selectedTemplate?.errors.length" class="tpl-fix">
                <div v-for="(err, i) in selectedTemplate.errors" :key="i" class="tpl-fix-line">{{ err }}</div>
                <div class="tpl-fix-hint">
                  修改 <code>~/.config/trilobite/wi_template/{{ selectedTemplate.id }}.yaml</code>，保存后自动重载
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

        <!-- dry-run preview (blank / batch) -->
        <div v-if="tab !== 'template'" class="preview">
          <div class="preview-head">
            <button class="preview-toggle" :disabled="!previewResult" @click="previewOpen = !previewOpen">
              <span class="ms ms-expand preview-arrow" :class="{ open: previewOpen && !!previewResult }"></span>
              预览（dry run）
            </button>
            <span v-if="previewResult" class="preview-count">{{ plannedRows.length }} 个节点</span>
            <span v-if="renumberCount" class="preview-warn">将重排 {{ renumberCount }} 个兄弟</span>
          </div>
          <div v-if="previewResult && previewOpen" class="preview-body">
            <div
              v-for="(row, i) in plannedRows"
              :key="i"
              class="preview-row"
              :style="{ paddingLeft: `${8 + row.depth * 16}px` }"
            >
              <span class="p-seq mono">{{ row.node.sequence_num }}</span>
              <span class="p-name">{{ row.node.name }}</span>
              <span v-if="row.node.role" class="p-role">
                {{ row.node.role }}
              </span>
              <span v-if="row.node.is_review_wi" class="p-review">评审</span>
            </div>
          </div>
          <div v-else-if="!previewResult" class="preview-empty">先预览计划，确认后再写入</div>
        </div>

        <div v-if="error" class="dlg-error">{{ error }}</div>
      </div>

      <footer class="dlg-foot">
        <span v-if="tab === 'template'" class="foot-hint">模板 Tab 用右侧按钮预览并写入</span>
        <span class="foot-spacer"></span>
        <template v-if="tab !== 'template'">
          <button class="btn" :disabled="busy" @click="preview">预览</button>
          <button class="btn primary" :disabled="busy || !previewResult" @click="submit">确认写入</button>
        </template>
        <button class="btn" @click="close">取消</button>
      </footer>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useStore } from '../../store'
import type { WbsWriteResult } from '../../types'
import WbsTemplateForm from './WbsTemplateForm.vue'
import WbsChildTable, { type ChildRow } from './WbsChildTable.vue'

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

interface PlannedNode {
  name: string
  role: string | null
  sequence_num: number
  is_review_wi?: boolean
  children?: PlannedNode[]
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
const hasChildRows = computed(() => childRows.value.length > 0)

const batchText = ref('')
const templateId = ref<string | null>(null)

const previewResult = ref<WbsWriteResult | null>(null)
const previewOpen = ref(true)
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
    batchText.value = ''
    previewResult.value = null
    previewOpen.value = true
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
  previewResult.value = null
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
  if (anchor === null) return 'WI 号格式不对'
  if (!state.wbs.items.some((i) => i.wi_number === anchor)) return '找不到该 WI'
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
    return { level: 'error', text: '父 WI 不存在' }
  }
  if (!parent) return null
  const hasChildren = state.wbs.items.some((i) => i.parent_wi === parent.wi_number)
  if (parent.status === 'CAN') {
    return { level: 'error', text: '已取消的 WI 不接受追加' }
  }
  if (!hasChildren && parent.status === 'WRK') {
    return { level: 'error', text: '正在执行，改成分解节点会让归属说不清' }
  }
  if (!hasChildren && parent.status === 'CLS') {
    return { level: 'error', text: '终态不可改造' }
  }
  if (!hasChildren && parent.status === 'ASN') {
    return {
      level: 'info',
      text: '添加后该 WI 变为非原子，角色与评审标记将被清除',
    }
  }
  if (hasChildren && parent.status === 'CLS') {
    return { level: 'info', text: '追加后该父将重新打开（状态回到 ASN）' }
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
      review: /^(1|true|y|yes|review|是)$/i.test(parts[3] ?? ''),
      error: '',
    }
    if (!row.name) row.error = '缺少名称'
    const rawSeq = parts[2] ?? ''
    if (rawSeq) {
      const n = Number(rawSeq)
      if (!Number.isInteger(n) || n <= 0) row.error = '序号必须是正整数'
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
    return seqs.length ? `本次将使用的序号：${seqs.join(', ')}` : ''
  }
  const seq = seqInput.value.trim() ? Number(seqInput.value) : suggestedSeq.value
  return seq ? `本次将使用的序号：${seq}` : ''
})

const plannedRows = computed<{ node: PlannedNode; depth: number }[]>(() => {
  const out: { node: PlannedNode; depth: number }[] = []
  const walk = (nodes: PlannedNode[], depth: number) => {
    for (const node of nodes) {
      out.push({ node, depth })
      if (node.children?.length) walk(node.children, depth + 1)
    }
  }
  walk((previewResult.value?.planned ?? []) as PlannedNode[], 0)
  return out
})

const renumberCount = computed(() => previewResult.value?.renumber?.length ?? 0)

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
        children: childRows.value.map((row) => ({
          name: row.name.trim(),
          description: row.description.trim(),
          role: row.role.trim() || 'user',
          sequence_num: row.seq.trim() ? Number(row.seq) : null,
          is_review_wi: row.review,
        })),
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
    },
  ]
}

function validate(): string {
  if (tab.value === 'batch') {
    if (!batchRows.value.length) return '没有可创建的行'
    const bad = batchRows.value.find((r) => r.error)
    if (bad) return `第 ${batchRows.value.indexOf(bad) + 1} 行：${bad.error}`
    return ''
  }
  if (!name.value.trim()) return '名称不能为空'
  if (name.value.length > 200) return '名称不能超过 200 字'
  if (description.value.length > 2000) return '描述不能超过 2000 字'
  return ''
}

// A preview is only good for the exact payload it was computed from: any edit
// drops it so "确认写入" can never write something the user did not see.
watch(
  () =>
    JSON.stringify([
      parentNum.value,
      projectId.value,
      place.value,
      anchorNum.value,
      tab.value,
      itemPayload(),
    ]),
  () => {
    previewResult.value = null
  },
)

async function preview() {
  if (busy.value) return
  const problem = validate()
  if (problem) {
    error.value = problem
    return
  }
  busy.value = true
  error.value = ''
  try {
    previewResult.value = await createWbsItems({
      parent_wi: parentNum.value,
      project: parentItem.value ? null : projectId.value,
      place: place.value,
      anchor: anchorNum.value,
      items: itemPayload(),
      dry_run: true,
    })
    previewOpen.value = true
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
    previewResult.value = null
  } finally {
    busy.value = false
  }
}

async function submit() {
  if (busy.value || !previewResult.value) return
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
  /* ms-expand points down; rotate to point right when collapsed. */
  transform: rotate(-90deg);
}
.preview-arrow.open {
  transform: none;
}
.preview-count {
  font-size: 10px;
  color: var(--text-muted);
}
.preview-warn {
  font-size: 10px;
  color: var(--amber);
  margin-left: auto;
}
.preview-body {
  max-height: 200px;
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
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-bright);
}
.p-role {
  color: var(--text-muted);
  font-size: 10px;
}
.p-review {
  font-size: 9px;
  padding: 0 4px;
  border-radius: 2px;
  background: var(--chip-blue-bg);
  color: var(--accent-soft);
}
.preview-empty {
  padding: 10px 8px;
  font-size: 11px;
  color: var(--text-ghost);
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
