<template>
  <div class="drawer-overlay" @click.self="emit('close')">
    <aside class="drawer">
      <header class="drawer-head">
        <div class="head-title">
          <span class="head-wi mono">{{ wi?.display }}</span>
          <span class="head-sep">·</span>
          <span class="head-name" :title="wi?.name">{{ wi?.name }}</span>
        </div>
        <WbsStatusBadge
          v-if="wi"
          :status="wi.status"
          :review-result="wi.review_result"
          :attention="wi.attention"
        />
        <div class="head-actions">
          <button class="hbtn" :disabled="busy || !canEdit" title="编辑名称/描述" @click="startEdit">
            <span class="ms ms-edit-square"></span>
          </button>
          <button
            class="hbtn danger"
            :disabled="busy || !wi || wi.status === 'CAN' || wi.status === 'CLS'"
            title="取消 WI（级联未终态子孙）"
            @click="cancelItem"
          >
            <span class="ms ms-close"></span>
          </button>
          <button
            class="hbtn danger"
            :disabled="busy || !detail || hasRunning"
            :title="hasRunning ? '子树里有正在执行的任务，先取消或等它结束' : '递归删除整棵子树（含已完成的）'"
            @click="removeItem"
          >
            删除
          </button>
          <button class="hbtn" title="关闭" @click="emit('close')"><span class="ms ms-close"></span></button>
        </div>
      </header>

      <div v-if="error" class="drawer-error">{{ error }}</div>
      <div v-if="!detail" class="drawer-empty">loading&#8230;</div>
      <div v-else class="drawer-body">
        <!-- fields -->
        <section class="block">
          <div class="fields">
            <div class="field"><label>角色</label><span>{{ detail.role || '-' }}</span></div>
            <div class="field"><label>序号</label><span class="mono">{{ detail.sequence_num }}</span></div>
            <div class="field"><label>项目</label><span>{{ detail.project_name || '-' }}</span></div>
            <div class="field"><label>创建</label><span class="mono">{{ fmtTime(detail.create_time) }}</span></div>
            <div class="field"><label>开始</label><span class="mono">{{ fmtTime(detail.start_time) }}</span></div>
            <div class="field"><label>完成</label><span class="mono">{{ fmtTime(detail.complete_time) }}</span></div>
            <div class="field"><label>尝试次数</label><span class="mono">{{ detail.attempts }}</span></div>
            <div class="field">
              <label>迭代次数</label><span class="mono">{{ detail.iteration }}</span>
            </div>
            <div class="field">
              <label>来源 WI</label>
              <span>
                <button v-if="detail.iteration_of" class="link" @click="emit('select', detail.iteration_of!)">
                  {{ formatWi(detail.iteration_of) }}
                </button>
                <span v-else>-</span>
              </span>
            </div>
            <div class="field"><label>原子</label><span>{{ detail.is_atomic ? '是' : '否' }}</span></div>
            <div class="field">
              <label>评审 WI</label>
              <span>{{ detail.is_review_wi ? `是${detail.review_result ? ` (${detail.review_result})` : ''}` : '否' }}</span>
            </div>
          </div>
          <div v-if="detail.last_error" class="last-error">{{ detail.last_error }}</div>
        </section>

        <!-- description / edit -->
        <section class="block">
          <div class="block-head">
            <span class="block-title">描述</span>
            <template v-if="editing">
              <button class="act primary" :disabled="busy" @click="saveEdit">保存</button>
              <button class="act" :disabled="busy" @click="editing = false">取消</button>
            </template>
            <span v-else-if="!canEdit" class="block-hint">非 ASN 状态不可编辑</span>
          </div>
          <template v-if="editing">
            <div class="edit-row">
              <input v-model="form.name" class="edit-input" maxlength="200" placeholder="名称" />
            </div>
            <textarea v-model="form.description" class="edit-area" maxlength="2000" rows="4" placeholder="描述"></textarea>
            <div v-if="detail.is_atomic" class="edit-row">
              <input v-model="form.role" class="edit-input small" placeholder="角色" />
              <input v-model.number="form.sequence_num" class="edit-input tiny" type="number" placeholder="序号" />
            </div>
          </template>
          <div v-else-if="detail.description" class="description">{{ detail.description }}</div>
          <div v-else class="block-hint">（无描述）</div>
        </section>

        <!-- actions -->
        <section v-if="hasActions" class="block">
          <div class="block-head"><span class="block-title">动作</span></div>
          <div class="action-row">
            <template v-if="isUserTodo">
              <template v-if="detail.is_review_wi">
                <button class="act primary" :disabled="busy" @click="approve">通过</button>
                <button class="act danger" :disabled="busy" @click="reject">驳回</button>
              </template>
              <template v-else>
                <button class="act primary" :disabled="busy" @click="complete">完成</button>
                <button class="act" :disabled="busy" @click="cancelItem">取消</button>
              </template>
            </template>
            <button v-if="detail.attention" class="act" :disabled="busy" @click="retry">重试</button>
            <button
              v-if="detail.status === 'WRK' || detail.status === 'ASN'"
              class="act"
              :disabled="busy"
              @click="forceComplete"
            >
              强制完成
            </button>
            <button
              v-if="detail.status !== 'CAN' && detail.status !== 'CLS'"
              class="act danger"
              :disabled="busy"
              @click="forceCancel"
            >
              强制取消
            </button>
          </div>
        </section>

        <!-- children -->
        <section class="block">
          <div class="block-head">
            <span class="block-title">子任务</span>
            <span class="block-hint">{{ (detail.children ?? []).length }} 项</span>
          </div>
          <div v-if="(detail.children ?? []).length" class="child-table">
            <div class="child-row head">
              <span class="c-seq">序号</span>
              <span class="c-role">角色</span>
              <span class="c-wi">WI</span>
              <span class="c-name">名称</span>
              <span class="c-status">状态</span>
              <span class="c-session">会话</span>
              <span class="c-actions"></span>
            </div>
            <div
              v-for="child in detail.children"
              :key="child.wi_number"
              class="child-row"
              :class="{ parallel: child.parallel_peers.length > 0 }"
              @click="emit('select', child.wi_number)"
            >
              <span class="c-seq mono">
                <span v-if="child.parallel_peers.length" class="parallel-mark">∥</span>{{ child.sequence_num }}
              </span>
              <span class="c-role">
                {{ child.role || '-' }}
              </span>
              <span class="c-wi mono">{{ child.display }}</span>
              <span class="c-name" :title="child.name">{{ child.name }}</span>
              <span class="c-status">
                <WbsStatusBadge :status="child.status" :review-result="child.review_result" :attention="child.attention" />
              </span>
              <span class="c-session">
                <button
                  v-if="child.sessions.length"
                  class="link mono"
                  @click.stop="emit('openSession', child.sessions[0].session_id)"
                >
                  {{ child.sessions[0].role }}
                </button>
                <span v-else class="muted">-</span>
              </span>
              <span class="c-actions">
                <button
                  class="row-btn"
                  title="上移"
                  :disabled="busy || child.status !== 'ASN'"
                  @click.stop="reorder(child, -1)"
                >
                  ↑
                </button>
                <button
                  class="row-btn"
                  title="下移"
                  :disabled="busy || child.status !== 'ASN'"
                  @click.stop="reorder(child, 1)"
                >
                  ↓
                </button>
                <button
                  class="row-btn"
                  title="移动到其它父 WI"
                  :disabled="busy || child.status !== 'ASN'"
                  @click.stop="startMove(child)"
                >
                  移动
                </button>
              </span>
            </div>
            <div v-if="moving" class="move-bar">
              <span>把 <span class="mono">{{ formatWi(moving) }}</span> 移动到</span>
              <select v-model.number="moveTarget" class="move-select">
                <option :value="0" disabled>选择目标父 WI</option>
                <option v-for="t in moveTargets" :key="t.wi_number" :value="t.wi_number">
                  {{ t.display }} {{ t.name }}
                </option>
              </select>
              <button class="act primary" :disabled="busy || !moveTarget" @click="confirmMove">确认</button>
              <button class="act" @click="moving = null">取消</button>
            </div>
          </div>
          <div v-else class="block-hint">原子任务，无子任务</div>
        </section>

        <!-- notes -->
        <section class="block">
          <div class="block-head">
            <span class="block-title">Notes</span>
            <span class="block-hint">{{ sortedNotes.length }} 条</span>
          </div>
          <div class="notes">
            <div v-if="!sortedNotes.length" class="block-hint">还没有记录</div>
            <div v-for="note in sortedNotes" :key="note.id" class="note">
              <div class="note-meta">
                <span class="note-author" :class="{ user: note.author === 'user' }">
                  {{ note.author === 'user' ? 'you' : note.author }}
                </span>
                <span class="note-kind">{{ note.kind }}</span>
                <span class="note-time mono">{{ fmtTime(note.created_at) }}</span>
              </div>
              <div class="note-text">{{ note.text }}</div>
            </div>
          </div>
          <div class="note-add">
            <textarea
              v-model="comment"
              class="edit-area"
              rows="2"
              maxlength="2000"
              placeholder="追加评论（不改变 WI 状态，供角色会话读取）"
            ></textarea>
            <button class="act primary" :disabled="busy || !comment.trim()" @click="addComment">评论</button>
          </div>
        </section>

        <!-- lineage -->
        <section v-if="detail.iteration > 0 && (detail.lineage ?? []).length" class="block">
          <div class="block-head"><span class="block-title">迭代历史</span></div>
          <div class="lineage">
            <template v-for="(node, i) in lineageNodes" :key="node.wi_number">
              <span v-if="i > 0" class="lineage-arrow">→</span>
              <button class="link lineage-node" :class="{ current: node.wi_number === detail.wi_number }" @click="emit('select', node.wi_number)">
                {{ node.display }}
                <span v-if="node.iteration > 0" class="mono">-iter {{ node.iteration }}</span>
              </button>
            </template>
          </div>
        </section>
      </div>
    </aside>
  </div>
</template>

<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import type { WbsItem } from '../../types'
import type { WbsUpdateBody } from '../../api'
import { useStore } from '../../store'
import WbsStatusBadge from './WbsStatusBadge.vue'

const props = defineProps<{ wi: WbsItem | null }>()

const emit = defineEmits<{
  close: []
  changed: []
  openSession: [sessionId: string]
  select: [wi: number]
}>()

const {
  state,
  loadWbsItem,
  patchWbsItem,
  moveWbsItem,
  closeWbsItem,
  cancelWbsItem,
  reviewWbsItem,
  retryWbsItem,
  commentWbsItem,
  deleteWbsItem,
} = useStore()

const detail = ref<WbsItem | null>(null)
const busy = ref(false)
const error = ref('')
const editing = ref(false)
const comment = ref('')
const moving = ref<number | null>(null)
const moveTarget = ref(0)

const form = reactive({ name: '', description: '', role: '', sequence_num: 0 })

function msg(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

function formatWi(n: number): string {
  return `WI${String(n).padStart(5, '0')}`
}

function pad(n: number): string {
  return String(n).padStart(2, '0')
}

function fmtTime(ts: number | null | undefined): string {
  if (!ts) return '-'
  const d = new Date(ts * 1000)
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

// The list row is a summary; the drawer needs children/notes/lineage, so it
// pulls the detail whenever the prop lacks them.
watch(
  () => props.wi,
  async (wi) => {
    const previous = detail.value?.wi_number
    detail.value = wi
    // Only a switch of subject resets the local editing state; a refresh of
    // the same item must not wipe a half-typed comment.
    if (previous !== wi?.wi_number) {
      editing.value = false
      moving.value = null
      error.value = ''
      comment.value = ''
    }
    if (wi && wi.children === undefined) await refresh()
  },
  { immediate: true },
)

async function refresh() {
  if (!detail.value) return
  try {
    detail.value = await loadWbsItem(detail.value.wi_number)
  } catch (e) {
    error.value = msg(e)
  }
}

// Mutations end with `changed`: the parent reloads the store slice (every
// write does) and feeds the fresh item back in through the `wi` prop.
async function run(fn: () => Promise<unknown>): Promise<boolean> {
  if (!detail.value || busy.value) return false
  busy.value = true
  error.value = ''
  try {
    await fn()
    emit('changed')
    return true
  } catch (e) {
    error.value = msg(e)
    return false
  } finally {
    busy.value = false
  }
}

const canEdit = computed(() => detail.value?.status === 'ASN')

const isUserTodo = computed(
  () => detail.value?.role === 'user' && detail.value?.status === 'ASN',
)

const hasActions = computed(() => {
  const d = detail.value
  if (!d) return false
  return isUserTodo.value || !!d.attention || d.status === 'WRK' || d.status === 'ASN'
})

function startEdit() {
  const d = detail.value
  if (!d) return
  form.name = d.name
  form.description = d.description
  form.role = d.role ?? ''
  form.sequence_num = d.sequence_num
  editing.value = true
}

async function saveEdit() {
  const d = detail.value
  if (!d) return
  if (!form.name.trim()) {
    error.value = '名称不能为空'
    return
  }
  const body: WbsUpdateBody = { name: form.name.trim(), description: form.description }
  if (d.is_atomic) {
    body.role = form.role.trim()
  }
  if (form.sequence_num !== d.sequence_num) body.sequence_num = form.sequence_num
  if (await run(() => patchWbsItem(d.wi_number, body))) editing.value = false
}

async function complete() {
  const d = detail.value
  if (!d) return
  await run(() => closeWbsItem(d.wi_number))
}

async function cancelItem() {
  const d = detail.value
  if (!d) return
  if (!confirm(`取消 ${d.display}「${d.name}」？其未完成的子任务会一起取消。`)) return
  await run(() => cancelWbsItem(d.wi_number))
}

async function forceComplete() {
  const d = detail.value
  if (!d) return
  if (!confirm(`强制完成 ${d.display}？正在执行的会话不会被中断。`)) return
  const notes = prompt('备注（可空）')
  if (notes === null) return
  await run(() => closeWbsItem(d.wi_number, notes || undefined))
}

async function forceCancel() {
  const d = detail.value
  if (!d) return
  if (!confirm(`强制取消 ${d.display} 及其未完成子任务？`)) return
  const notes = prompt('备注（可空）')
  if (notes === null) return
  await run(() => cancelWbsItem(d.wi_number, notes || undefined))
}

async function approve() {
  const d = detail.value
  if (!d) return
  const notes = prompt('通过备注（可空）')
  if (notes === null) return
  await run(() => reviewWbsItem(d.wi_number, true, notes || undefined))
}

async function reject() {
  const d = detail.value
  if (!d) return
  const notes = prompt('驳回原因（必填）：将复制上一评审之后的任务段作为下一轮迭代')
  if (notes === null) return
  if (!notes.trim()) {
    error.value = '驳回必须填写原因'
    return
  }
  await run(() => reviewWbsItem(d.wi_number, false, notes.trim()))
}

async function retry() {
  const d = detail.value
  if (!d) return
  await run(() => retryWbsItem(d.wi_number))
}

function countSubtree(item: WbsItem): number {
  return 1 + (item.children || []).reduce((sum, child) => sum + countSubtree(child), 0)
}

/** A running atomic task anywhere below (or on) this item blocks deletion. */
const hasRunning = computed(() => {
  const walk = (item: WbsItem): boolean => {
    if (item.status === 'WRK' && !(item.children && item.children.length)) return true
    return (item.children || []).some(walk)
  }
  return detail.value ? walk(detail.value) : false
})

async function removeItem() {
  const d = detail.value
  if (!d) return
  const count = countSubtree(d)
  const scope = count > 1 ? `及其 ${count - 1} 个子任务` : ''
  if (
    !confirm(
      `递归删除 ${d.display}「${d.name}」${scope}？\n已完成的任务也会一起删除，工作项的历史随之消失。`,
    )
  )
    return
  busy.value = true
  error.value = ''
  try {
    await deleteWbsItem(d.wi_number)
    emit('changed')
    emit('close')
  } catch (e) {
    error.value = msg(e)
  } finally {
    busy.value = false
  }
}

async function addComment() {
  const d = detail.value
  const text = comment.value.trim()
  if (!d || !text) return
  if (await run(() => commentWbsItem(d.wi_number, text))) comment.value = ''
}

// Reordering swaps the sequence numbers of two siblings; items sharing a
// sequence number form a parallel grade and cannot be ordered against each
// other, so the button does nothing there.
async function reorder(child: WbsItem, dir: -1 | 1) {
  const kids = detail.value?.children ?? []
  const index = kids.findIndex((k) => k.wi_number === child.wi_number)
  const other = kids[index + dir]
  if (!other || other.sequence_num === child.sequence_num) return
  await run(() => patchWbsItem(child.wi_number, { sequence_num: other.sequence_num }))
}

function startMove(child: WbsItem) {
  moving.value = child.wi_number
  moveTarget.value = 0
}

// Valid destinations: every item except the moved one and its own subtree.
const moveTargets = computed<WbsItem[]>(() => {
  const from = moving.value
  const d = detail.value
  if (!from || !d) return []
  const parentOf = new Map<number, number | null>()
  for (const item of state.wbs.items) parentOf.set(item.wi_number, item.parent_wi)
  const blocked = new Set<number>([from])
  for (const item of state.wbs.items) {
    let cur: number | null | undefined = item.wi_number
    while (cur != null) {
      if (cur === from) {
        blocked.add(item.wi_number)
        break
      }
      cur = parentOf.get(cur) ?? null
    }
  }
  return state.wbs.items.filter((i) => !blocked.has(i.wi_number))
})

async function confirmMove() {
  const from = moving.value
  if (!from || !moveTarget.value) return
  if (await run(() => moveWbsItem(from, { move_to: moveTarget.value, place: 'end' }))) {
    moving.value = null
  }
}

const sortedNotes = computed(() => {
  const notes = detail.value?.notes ?? []
  return [...notes].sort((a, b) => a.created_at - b.created_at || a.id - b.id)
})

// Lineage is the ancestor chain of the iteration family; the current item is
// appended so the chain reads "origin → … → this".
const lineageNodes = computed<WbsItem[]>(() => {
  const d = detail.value
  if (!d) return []
  return [...(d.lineage ?? []), d]
})
</script>

<style scoped>
.drawer-overlay {
  position: fixed;
  inset: 0;
  background: var(--overlay);
  z-index: 900;
  display: flex;
  justify-content: flex-end;
}
.drawer {
  width: 640px;
  max-width: 96vw;
  height: 100%;
  background: var(--bg-panel);
  border-left: 1px solid var(--border);
  display: flex;
  flex-direction: column;
  box-shadow: -8px 0 32px rgba(0, 0, 0, 0.45);
}
.drawer-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--border);
  flex-shrink: 0;
}
.head-title {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  flex: 1;
}
.head-wi {
  color: var(--accent-text);
  font-size: 12px;
}
.head-sep {
  color: var(--text-ghost);
}
.head-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-bright);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.head-actions {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}
.hbtn {
  background: var(--bg-widget);
  border: 1px solid var(--border-widget);
  color: var(--text);
  border-radius: 3px;
  padding: 3px 8px;
  font-size: 11px;
  font-family: inherit;
  cursor: pointer;
}
.hbtn:hover:not(:disabled) {
  background: var(--bg-widget-hover);
}
.hbtn.danger:hover:not(:disabled) {
  background: var(--red-btn-bg);
  color: var(--text-contrast);
  border-color: var(--red-btn-bg);
}
.hbtn:disabled {
  opacity: 0.45;
  cursor: default;
}
.drawer-error {
  padding: 6px 12px;
  background: var(--danger-wash);
  color: var(--danger-text);
  border-bottom: 1px solid var(--danger-border);
  font-size: 12px;
}
.drawer-empty {
  padding: 20px;
  color: var(--text-ghost);
  font-size: 12px;
}
.drawer-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 4px 0 24px;
}
.block {
  padding: 10px 14px;
  border-bottom: 1px solid var(--border-faint);
}
.block-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}
.block-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-bright);
}
.block-hint {
  font-size: 11px;
  color: var(--text-ghost);
}
.fields {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(190px, 1fr));
  gap: 4px 14px;
}
.field {
  display: flex;
  gap: 8px;
  font-size: 12px;
  align-items: baseline;
}
.field label {
  color: var(--text-muted);
  font-size: 11px;
  min-width: 58px;
  flex-shrink: 0;
}
.field span {
  color: var(--text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.last-error {
  margin-top: 8px;
  padding: 6px 8px;
  background: var(--danger-wash);
  border: 1px solid var(--danger-border);
  border-radius: 3px;
  color: var(--danger-text);
  font-size: 11px;
  white-space: pre-wrap;
  word-break: break-word;
}
.description {
  font-size: 12px;
  color: var(--text);
  white-space: pre-wrap;
  line-height: 1.6;
}
.edit-row {
  display: flex;
  gap: 6px;
  margin-bottom: 6px;
}
.edit-input {
  flex: 1;
  background: var(--bg-input);
  border: 1px solid var(--border-strong);
  color: var(--text-bright);
  border-radius: 3px;
  padding: 4px 8px;
  font-size: 12px;
  font-family: inherit;
}
.edit-input.small {
  flex: 1;
}
.edit-input.tiny {
  width: 90px;
  flex: none;
}
.edit-input:focus,
.edit-area:focus {
  outline: none;
  border-color: var(--accent-focus);
}
.edit-area {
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
.action-row {
  display: flex;
  gap: 6px;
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
.act.danger:hover:not(:disabled) {
  background: var(--red-btn-bg);
  color: var(--text-contrast);
  border-color: var(--red-btn-bg);
}
.act:disabled {
  opacity: 0.45;
  cursor: default;
}
.child-table {
  font-size: 12px;
}
.child-row {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 3px 4px;
  border-radius: 3px;
  cursor: pointer;
}
.child-row:hover {
  background: var(--bg-hover);
}
.child-row.head {
  color: var(--text-muted);
  font-size: 10px;
  cursor: default;
  border-bottom: 1px solid var(--border-faint);
}
.child-row.head:hover {
  background: none;
}
.child-row.parallel .c-seq {
  border-left: 2px solid var(--accent-focus);
  padding-left: 3px;
}
.c-seq {
  width: 58px;
  flex-shrink: 0;
  color: var(--text-faint);
}
.c-role {
  width: 96px;
  flex-shrink: 0;
  color: var(--text-faint);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.c-wi {
  width: 68px;
  flex-shrink: 0;
  color: var(--accent-text);
}
.c-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-bright);
}
.c-status {
  width: 84px;
  flex-shrink: 0;
}
.c-session {
  width: 76px;
  flex-shrink: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.c-actions {
  display: flex;
  gap: 2px;
  width: 84px;
  justify-content: flex-end;
  flex-shrink: 0;
}
.parallel-mark {
  color: var(--accent-link);
  margin-right: 2px;
}
.row-btn {
  background: none;
  border: none;
  color: var(--text-muted);
  cursor: pointer;
  font-size: 11px;
  padding: 0 3px;
  opacity: 0;
}
.child-row:hover .row-btn {
  opacity: 1;
}
.row-btn:hover:not(:disabled) {
  color: var(--text-bright);
}
.row-btn:disabled {
  opacity: 0.2;
  cursor: default;
}
.move-bar {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 6px;
  padding: 6px 8px;
  background: var(--bg-inset);
  border-radius: 3px;
  font-size: 11px;
  color: var(--text-faint);
  flex-wrap: wrap;
}
.move-select {
  background: var(--bg-input);
  color: var(--text);
  border: 1px solid var(--border-strong);
  border-radius: 3px;
  padding: 3px 6px;
  font-size: 11px;
  font-family: inherit;
  max-width: 240px;
}
.notes {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 260px;
  overflow-y: auto;
}
.note {
  padding: 5px 8px;
  background: var(--bg-inset);
  border-radius: 3px;
}
.note-meta {
  display: flex;
  gap: 6px;
  font-size: 10px;
  color: var(--text-muted);
  margin-bottom: 2px;
}
.note-author {
  color: var(--accent-soft);
  font-weight: 600;
}
.note-author.user {
  color: var(--amber);
}
.note-kind {
  color: var(--text-ghost);
}
.note-text {
  font-size: 12px;
  color: var(--text);
  white-space: pre-wrap;
  word-break: break-word;
}
.note-add {
  display: flex;
  gap: 6px;
  align-items: flex-end;
  margin-top: 8px;
}
.lineage {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px;
  font-size: 11px;
}
.lineage-arrow {
  color: var(--text-ghost);
}
.link {
  background: none;
  border: none;
  padding: 0;
  color: var(--accent-link);
  cursor: pointer;
  font-size: 11px;
  font-family: inherit;
}
.link:hover {
  text-decoration: underline;
}
.lineage-node.current {
  color: var(--text-bright);
  font-weight: 600;
}
.mono {
  font-family: ui-monospace, 'Cascadia Code', monospace;
}
.muted {
  color: var(--text-ghost);
}
@media (max-width: 768px) {
  .drawer {
    width: 100%;
  }
}
</style>
