<template>
  <div class="child-table">
    <div class="ct-head">
      <span class="ct-title">{{ title }}</span>
      <span class="ct-hint">
        表格里每一行都是一个原子任务（可执行）；留空角色 = <code>user</code>（你来做）
      </span>
    </div>

    <div v-if="existing.length || rows.length" class="ct-grid" :class="{ live: existing.length > 0 }">
      <div class="ct-row ct-labels">
        <template v-if="live">
          <span>序号</span>
          <span>名称</span>
          <span>描述</span>
          <span>角色</span>
          <span class="ct-mid">评审</span>
          <span>状态</span>
          <span>会话</span>
          <span></span>
        </template>
        <template v-else>
          <span>名称</span>
          <span>描述</span>
          <span>角色</span>
          <span>序号</span>
          <span class="ct-mid">评审</span>
          <span></span>
        </template>
      </div>

      <!-- already created: read-only summary + reorder/move -->
      <div
        v-for="child in existing"
        :key="child.wi_number"
        class="ct-row live-row"
        :class="{ parallel: child.parallel_peers.length > 0 }"
        @click="emit('select', child.wi_number)"
      >
        <span class="mono ct-dim">
          <span v-if="child.parallel_peers.length" class="ct-parallel" title="与同序号任务并行">∥</span>{{ child.sequence_num }}
        </span>
        <span class="ct-text" :title="child.name">{{ child.name }}</span>
        <span class="ct-text ct-dim" :title="child.description">{{ oneLine(child.description) }}</span>
        <span class="ct-dim">{{ child.role || '-' }}</span>
        <span class="ct-mid ct-dim">{{ child.is_review_wi ? '✓' : '' }}</span>
        <span>
          <WbsStatusBadge :status="child.status" :review-result="child.review_result" :attention="child.attention" />
        </span>
        <span>
          <button
            v-if="child.sessions.length"
            class="ct-link mono"
            :title="`跳转到会话 ${child.sessions[0].session_id}`"
            @click.stop="emit('openSession', child.sessions[0].session_id)"
          >
            {{ child.sessions[0].role }}
          </button>
          <span v-else class="ct-dim">-</span>
        </span>
        <span class="ct-actions">
          <template v-if="canReorder && child.status === 'ASN'">
            <button class="ct-btn" title="上移" :disabled="busy" @click.stop="emit('reorder', child, -1)">↑</button>
            <button class="ct-btn" title="下移" :disabled="busy" @click.stop="emit('reorder', child, 1)">↓</button>
            <button class="ct-btn" title="移动到其它父 WI" :disabled="busy" @click.stop="emit('move', child)">
              移动
            </button>
          </template>
        </span>
      </div>

      <!-- being added: one row per new atomic task -->
      <div v-for="(row, i) in rows" :key="`new-${i}`" class="ct-row">
        <template v-if="live">
          <input v-model="row.seq" class="input small mono" placeholder="自动" @input="touch" />
          <input
            v-model="row.name"
            class="input small"
            maxlength="200"
            :placeholder="`子任务 ${i + 1}`"
            @input="touch"
          />
          <input
            v-model="row.description"
            class="input small"
            maxlength="2000"
            placeholder="描述（可选）"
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
          <span class="ct-new">新</span>
          <span class="ct-dim">-</span>
          <button class="ct-del" title="删除这一行" @click="remove(i)">
            <span class="ms ms-close"></span>
          </button>
        </template>
        <template v-else>
          <input
            v-model="row.name"
            class="input small"
            maxlength="200"
            :placeholder="`子任务 ${i + 1}`"
            @input="touch"
          />
          <input
            v-model="row.description"
            class="input small"
            maxlength="2000"
            placeholder="描述（可选）"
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
          <input v-model="row.seq" class="input small mono" placeholder="自动" @input="touch" />
          <label class="ct-mid ct-check">
            <input v-model="row.review" type="checkbox" @change="touch" />
          </label>
          <button class="ct-del" title="删除这一行" @click="remove(i)">
            <span class="ms ms-close"></span>
          </button>
        </template>
      </div>
    </div>
    <div v-else class="ct-empty">还没有子任务。没有子任务的 WI 自己就是一个原子任务。</div>

    <div class="ct-foot">
      <button class="ct-add" @click="add"><span class="ms ms-add"></span> 添加子任务</button>
      <button v-if="detailedLabel" class="ct-add" @click="emit('addDetailed')">
        <span class="ms ms-add"></span> {{ detailedLabel }}
      </button>
      <span v-if="errors.length" class="ct-errors">{{ errors[0] }}</span>
      <span v-else-if="summary" class="ct-summary">{{ summary }}</span>
      <span class="ct-gap"></span>
      <button
        v-if="actionLabel"
        class="ct-submit"
        :disabled="busy || !rows.length || errors.length > 0"
        @click="emit('submit')"
      >
        {{ actionLabel }}{{ rows.length ? ` ${rows.length} 项` : '' }}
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
import { computed } from 'vue'
import type { WbsItem } from '../../types'
import WbsStatusBadge from './WbsStatusBadge.vue'
import { emptyChildRow, type ChildRow } from './childRows'

const props = withDefaults(
  defineProps<{
    /** Rows still being written (v-model). */
    modelValue: ChildRow[]
    /** Children that already exist; they are listed above the drafts. */
    existing?: WbsItem[]
    busy?: boolean
    title?: string
    canReorder?: boolean
    /** When set, the footer shows this submit button (append mode). */
    actionLabel?: string
    /** When set, the footer shows a button that opens the full create dialog. */
    detailedLabel?: string
  }>(),
  {
    existing: () => [],
    busy: false,
    title: '子 WI',
    canReorder: true,
    actionLabel: '',
    detailedLabel: '',
  },
)

const emit = defineEmits<{
  (e: 'update:modelValue', rows: ChildRow[]): void
  (e: 'select', wi: number): void
  (e: 'openSession', sessionId: string): void
  (e: 'reorder', child: WbsItem, dir: -1 | 1): void
  (e: 'move', child: WbsItem): void
  (e: 'submit'): void
  (e: 'addDetailed'): void
}>()

const rows = computed(() => props.modelValue)
const live = computed(() => props.existing.length > 0)

const anyReview = computed(
  () => props.existing.some((c) => c.is_review_wi) || rows.value.some((row) => row.review),
)

const errors = computed(() => {
  const out: string[] = []
  rows.value.forEach((row, i) => {
    if (!row.name.trim()) out.push(`第 ${i + 1} 行缺少名称`)
    const seq = row.seq.trim()
    if (seq && !(Number(seq) > 0)) out.push(`第 ${i + 1} 行的序号必须是正数`)
  })
  return out
})

const summary = computed(() => {
  const count = props.existing.length + rows.value.length
  if (!count) return ''
  const humans =
    props.existing.filter((c) => !c.role || c.role === 'user').length +
    rows.value.filter((row) => !row.role.trim() || row.role.trim() === 'user').length
  const parts = [`${count} 个子任务`]
  if (humans) parts.push(`${humans} 个由你完成`)
  if (anyReview.value) parts.push('含评审节点')
  return parts.join(' · ')
})

function oneLine(text: string, limit = 60): string {
  const flat = (text || '').replace(/\s+/g, ' ').trim()
  if (!flat) return '-'
  return flat.length <= limit ? flat : `${flat.slice(0, limit)}…`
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
  grid-template-columns: 56px minmax(0, 1fr) minmax(0, 1.2fr) 84px 34px 64px 52px 78px;
}
.ct-row.ct-labels span {
  font-size: 11px;
  color: var(--text-ghost);
}
.ct-mid {
  text-align: center;
}
.ct-row.live-row {
  cursor: pointer;
  font-size: 12px;
  padding: 2px 0;
  border-radius: 4px;
}
.ct-row.live-row:hover {
  background: var(--bg-widget);
}
.ct-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-bright);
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
</style>
