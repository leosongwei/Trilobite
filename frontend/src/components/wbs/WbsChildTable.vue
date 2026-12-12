<template>
  <div class="child-table">
    <div class="ct-head">
      <span class="ct-title">子 WI</span>
      <span class="ct-hint">
        表格里每一行都是一个原子任务（可执行）；留空角色 = <code>user</code>（你来做）
      </span>
    </div>

    <div v-if="rows.length" class="ct-grid" :class="{ 'with-review': anyReview }">
      <div class="ct-row ct-labels">
        <span>名称</span>
        <span>描述</span>
        <span>角色</span>
        <span>序号</span>
        <span>评审</span>
        <span></span>
      </div>
      <div v-for="(row, i) in rows" :key="i" class="ct-row">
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
        <input
          v-model="row.seq"
          class="input small mono"
          placeholder="自动"
          @input="touch"
        />
        <label class="ct-check">
          <input v-model="row.review" type="checkbox" @change="touch" />
        </label>
        <button class="ct-del" title="删除这一行" @click="remove(i)">
          <span class="ms ms-close"></span>
        </button>
      </div>
    </div>
    <div v-else class="ct-empty">还没有子任务。没有子任务的 WI 自己就是一个原子任务。</div>

    <div class="ct-foot">
      <button class="ct-add" @click="add">
        <span class="ms ms-add"></span> 添加子任务
      </button>
      <span v-if="errors.length" class="ct-errors">{{ errors[0] }}</span>
      <span v-else-if="summary" class="ct-summary">{{ summary }}</span>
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

export interface ChildRow {
  name: string
  description: string
  role: string
  seq: string
  review: boolean
}

const props = defineProps<{ modelValue: ChildRow[] }>()
const emit = defineEmits<{ (e: 'update:modelValue', rows: ChildRow[]): void }>()

const rows = computed(() => props.modelValue)

const anyReview = computed(() => rows.value.some((row) => row.review))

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
  const count = rows.value.length
  if (!count) return ''
  const humans = rows.value.filter((row) => !row.role.trim() || row.role.trim() === 'user').length
  const parts = [`${count} 个子任务`]
  if (humans) parts.push(`${humans} 个由你完成`)
  if (anyReview.value) parts.push('含评审节点')
  return parts.join(' · ')
})

function emitRows(next: ChildRow[]) {
  emit('update:modelValue', next)
}

function add() {
  emitRows([...rows.value, { name: '', description: '', role: '', seq: '', review: false }])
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
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.4fr) 92px 64px 32px 24px;
  gap: 6px;
  align-items: center;
}
.ct-row.ct-labels span {
  font-size: 11px;
  color: var(--text-ghost);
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
  gap: 10px;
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
.ct-errors {
  font-size: 11px;
  color: var(--danger, #e06c75);
}
.ct-summary {
  font-size: 11px;
  color: var(--text-ghost);
}
</style>
