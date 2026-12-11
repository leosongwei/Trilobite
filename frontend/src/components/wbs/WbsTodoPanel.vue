<template>
  <div class="todo-panel">
    <div class="todo-head">
      <span class="todo-title">待办</span>
      <span v-if="schedulerEnabled === false" class="todo-paused">调度已暂停</span>
    </div>
    <div class="todo-body">
      <section class="todo-section">
        <button class="section-head" @click="toggle('need_you')">
          <span class="ms ms-expand section-arrow" :class="{ open: !collapsed.need_you }"></span>
          <span class="section-title">需要你处理</span>
          <span class="section-count" :class="{ hot: needYou.length > 0 }">{{ needYou.length }}</span>
        </button>
        <div v-if="!collapsed.need_you" class="section-body">
          <div v-if="!needYou.length" class="todo-hint">没有待处理项</div>
          <div v-for="item in needYou" :key="item.wi_number" class="todo-item">
            <div class="item-line" @click="emit('select', item.wi_number)">
              <span class="item-wi mono">{{ item.display }}</span>
              <span class="item-name" :title="item.description || item.name">{{ item.name }}</span>
              <WbsStatusBadge :status="item.status" :review-result="item.review_result" :attention="item.attention" />
            </div>
            <div class="item-meta">
              <span v-if="item.role" class="item-role">{{ item.role }}</span>
              <span v-if="item.attention" class="item-attention">{{ item.reason }}</span>
              <span v-if="item.is_review_wi" class="item-flag">评审</span>
            </div>
            <div class="item-actions">
              <template v-if="item.attention">
                <button class="act primary" :disabled="busy" @click="emit('retry', item.wi_number)">重试</button>
                <button class="act danger" :disabled="busy" @click="emit('cancel', item.wi_number)">取消</button>
              </template>
              <template v-else-if="item.is_review_wi">
                <button class="act primary" :disabled="busy" @click="emit('approve', item.wi_number)">通过</button>
                <button class="act danger" :disabled="busy" @click="emit('reject', item.wi_number)">驳回</button>
              </template>
              <template v-else>
                <button class="act primary" :disabled="busy" @click="emit('complete', item.wi_number)">完成</button>
                <button class="act" :disabled="busy" @click="emit('cancel', item.wi_number)">取消</button>
              </template>
              <button class="act ghost" @click="emit('select', item.wi_number)">详情</button>
            </div>
          </div>
        </div>
      </section>

      <section class="todo-section">
        <button class="section-head" @click="toggle('running')">
          <span class="ms ms-expand section-arrow" :class="{ open: !collapsed.running }"></span>
          <span class="section-title">进行中</span>
          <span class="section-count">{{ running.length }}</span>
        </button>
        <div v-if="!collapsed.running" class="section-body">
          <div v-if="!running.length" class="todo-hint">没有正在执行的任务</div>
          <div v-for="item in running" :key="item.wi_number" class="todo-item compact">
            <div class="item-line" @click="emit('select', item.wi_number)">
              <span class="item-wi mono">{{ item.display }}</span>
              <span class="item-name" :title="item.description || item.name">{{ item.name }}</span>
            </div>
            <div class="item-meta">
              <span v-if="item.lane_effective" class="item-role">#{{ item.lane_effective }}</span>
              <button
                v-if="item.sessions.length"
                class="session-link"
                :title="`跳转到会话 ${item.sessions[0].session_id}`"
                @click.stop="emit('openSession', item.sessions[0].session_id)"
              >
                {{ item.sessions[0].lane }}/{{ item.sessions[0].state }}
              </button>
              <span class="item-time">{{ duration(item.start_time) }}</span>
              <span v-if="item.parallel_peers.length" class="item-flag">并行</span>
            </div>
          </div>
        </div>
      </section>

      <section class="todo-section">
        <button class="section-head" @click="toggle('gated')">
          <span class="ms ms-expand section-arrow" :class="{ open: !collapsed.gated }"></span>
          <span class="section-title">等待人工闸口</span>
          <span class="section-count">{{ gated.length }}</span>
        </button>
        <div v-if="!collapsed.gated" class="section-body">
          <div v-if="!gated.length" class="todo-hint">没有等待中的人工任务</div>
          <div v-for="item in gated" :key="item.wi_number" class="todo-item compact">
            <div class="item-line" @click="emit('select', item.wi_number)">
              <span class="item-wi mono">{{ item.display }}</span>
              <span class="item-name" :title="item.description || item.name">{{ item.name }}</span>
            </div>
            <div class="item-meta">
              <span class="item-pending">等待前置任务</span>
              <span class="item-time">序号 {{ item.sequence_num }}</span>
            </div>
          </div>
        </div>
      </section>

      <section class="todo-section">
        <button class="section-head" @click="toggle('queued')">
          <span class="ms ms-expand section-arrow" :class="{ open: !collapsed.queued }"></span>
          <span class="section-title">排队中</span>
          <span class="section-count">{{ queued.length }}</span>
        </button>
        <div v-if="!collapsed.queued" class="section-body">
          <div v-if="!queued.length" class="todo-hint">没有排队中的任务</div>
          <div v-for="item in queued" :key="item.wi_number" class="todo-item compact">
            <div class="item-line" @click="emit('select', item.wi_number)">
              <span class="item-wi mono">{{ item.display }}</span>
              <span class="item-name" :title="item.description || item.name">{{ item.name }}</span>
              <span v-if="item.role" class="item-role">{{ item.role }}</span>
            </div>
            <div class="item-meta">
              <span class="item-pending">{{ queuedReason }}</span>
            </div>
          </div>
        </div>
      </section>

      <section v-if="issues.length" class="todo-section">
        <button class="section-head" @click="toggle('issues')">
          <span class="ms ms-expand section-arrow" :class="{ open: !collapsed.issues }"></span>
          <span class="section-title">问题</span>
          <span class="section-count hot">{{ issues.length }}</span>
        </button>
        <div v-if="!collapsed.issues" class="section-body">
          <div v-for="item in issues" :key="item.wi_number" class="todo-item">
            <div class="item-line" @click="emit('select', item.wi_number)">
              <span class="item-wi mono">{{ item.display }}</span>
              <span class="item-name">{{ item.name }}</span>
            </div>
            <div class="item-issue">{{ item.reason }}</div>
          </div>
        </div>
      </section>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import type { WbsItem, WbsTodo } from '../../types'
import WbsStatusBadge from './WbsStatusBadge.vue'

const props = withDefaults(
  defineProps<{
    todo: WbsTodo | null
    busy?: boolean
    schedulerEnabled?: boolean
  }>(),
  { busy: false, schedulerEnabled: true },
)

const emit = defineEmits<{
  select: [wi: number]
  approve: [wi: number]
  reject: [wi: number]
  complete: [wi: number]
  cancel: [wi: number]
  retry: [wi: number]
  openSession: [sessionId: string]
}>()

type Section = 'need_you' | 'running' | 'gated' | 'queued' | 'issues'

const collapsed = reactive<Record<Section, boolean>>({
  need_you: false,
  running: false,
  gated: true,
  queued: true,
  issues: false,
})

function toggle(section: Section) {
  collapsed[section] = !collapsed[section]
}

// One shared clock so the running-time column advances without a store read.
const now = ref(Date.now() / 1000)
let timer: ReturnType<typeof setInterval> | null = null
onMounted(() => {
  timer = setInterval(() => (now.value = Date.now() / 1000), 10000)
})
onUnmounted(() => {
  if (timer !== null) clearInterval(timer)
})

// The buckets come straight from the backend; the panel only adds the
// reason text it wants to show next to them.
function withReason(item: WbsItem): WbsItem & { reason: string } {
  const reason = item.last_error || item.attention || item.name
  return { ...item, reason }
}

const needYou = computed(() => (props.todo?.need_you ?? []).map(withReason))
const running = computed(() => props.todo?.running ?? [])
const gated = computed(() => props.todo?.gated ?? [])
const queued = computed(() => props.todo?.queued ?? [])
const issues = computed(() => (props.todo?.issues ?? []).map(withReason))

const queuedReason = computed(() =>
  props.schedulerEnabled ? '等待并发空位' : '调度已暂停，恢复后派发',
)

function duration(start: number | null): string {
  if (!start) return '-'
  const seconds = Math.max(0, Math.floor(now.value - start))
  if (seconds < 60) return `${seconds}s`
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`
  return `${Math.floor(seconds / 3600)}h${Math.floor((seconds % 3600) / 60)}m`
}
</script>

<style scoped>
.todo-panel {
  width: 320px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  min-height: 0;
  border-left: 1px solid var(--border);
  background: var(--bg-panel);
}
.todo-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--border);
}
.todo-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-bright);
}
.todo-paused {
  font-size: 10px;
  color: var(--amber);
  background: var(--chip-amber-bg);
  padding: 1px 6px;
  border-radius: 2px;
}
.todo-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
}
.todo-section {
  border-bottom: 1px solid var(--border-faint);
}
.section-head {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  background: none;
  border: none;
  color: var(--text);
  padding: 7px 10px;
  cursor: pointer;
  font-size: 12px;
  font-family: inherit;
  text-align: left;
}
.section-head:hover {
  background: var(--bg-hover);
}
.section-arrow {
  font-size: 14px;
  color: var(--text-muted);
  transition: transform 0.12s;
}
.section-arrow.open {
  transform: rotate(90deg);
}
.section-title {
  flex: 1;
  font-weight: 600;
}
.section-count {
  font-size: 10px;
  min-width: 16px;
  text-align: center;
  padding: 0 5px;
  border-radius: 8px;
  background: var(--bg-widget);
  color: var(--text-faint);
}
.section-count.hot {
  background: var(--chip-amber-bg);
  color: var(--amber);
}
.section-body {
  padding: 0 10px 8px 10px;
}
.todo-hint {
  font-size: 11px;
  color: var(--text-ghost);
  padding: 4px 0;
}
.todo-item {
  padding: 6px 8px;
  margin-bottom: 4px;
  background: var(--bg-inset);
  border-radius: 3px;
  border-left: 2px solid var(--border-strong);
}
.todo-item.compact {
  padding: 5px 8px;
}
.item-line {
  display: flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
}
.item-line:hover .item-name {
  color: var(--accent-soft);
}
.item-wi {
  font-size: 10px;
  color: var(--accent-text);
  flex-shrink: 0;
}
.item-name {
  flex: 1;
  min-width: 0;
  font-size: 12px;
  color: var(--text-bright);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.item-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 3px;
  font-size: 10px;
  color: var(--text-muted);
  flex-wrap: wrap;
}
.item-role {
  padding: 0 4px;
  border-radius: 2px;
  background: var(--bg-widget);
  color: var(--text-faint);
}
.item-flag {
  padding: 0 4px;
  border-radius: 2px;
  background: var(--chip-blue-bg);
  color: var(--accent-soft);
}
.item-attention,
.item-pending {
  color: var(--amber);
}
.item-issue {
  margin-top: 3px;
  font-size: 11px;
  color: var(--danger-text);
  word-break: break-word;
}
.session-link {
  background: none;
  border: none;
  padding: 0;
  color: var(--accent-link);
  font-size: 10px;
  cursor: pointer;
  font-family: ui-monospace, 'Cascadia Code', monospace;
}
.session-link:hover {
  text-decoration: underline;
}
.item-actions {
  display: flex;
  gap: 4px;
  margin-top: 5px;
}
.act {
  background: var(--bg-widget);
  border: 1px solid var(--border-widget);
  color: var(--text);
  border-radius: 3px;
  padding: 2px 8px;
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
.act.ghost {
  background: none;
  border-color: transparent;
  color: var(--text-muted);
}
.act.ghost:hover {
  color: var(--text-bright);
}
.act:disabled {
  opacity: 0.5;
  cursor: default;
}
.mono {
  font-family: ui-monospace, 'Cascadia Code', monospace;
}
@media (max-width: 1100px) {
  .todo-panel {
    width: 260px;
  }
}
</style>
