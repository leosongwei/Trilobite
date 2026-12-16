<template>
  <aside class="sidebar" :style="{ '--sidebar-width': sidebarWidth + 'px' }">
    <div class="sidebar-header">
      <div class="sidebar-title-row">
        <h1>Trilobite<span v-if="version" class="version"> v{{ version }}</span></h1>
        <div class="title-actions">
          <button class="icon-btn title-icon" title="Clean old sessions" @click="cleanOpen = true">
            <span class="ms ms-delete"></span>
          </button>
          <button
            class="icon-btn title-icon"
            :title="theme === 'beige' ? 'Switch to dark theme' : 'Switch to beige theme'"
            @click="toggleTheme"
          >
            <span class="ms" :class="theme === 'beige' ? 'ms-dark-mode' : 'ms-light-mode'"></span>
          </button>
        </div>
      </div>
      <label>Working directory:</label>
      <input v-model="workingDir" type="text" placeholder="/home/user/project" />
      <div class="header-buttons">
        <button @click="handleCreate">+ Session</button>
        <button class="secondary" @click="handleCreateChat">+ Chat</button>
        <button class="secondary" @click="handleCreateProject">+ Project</button>
      </div>
      <div class="header-buttons">
        <button
          class="secondary"
          :class="{ active: state.view === 'wbs' }"
          title="Work Items (WBS task tree)"
          @click="openWbs"
        >
          WorkItems
        </button>
      </div>
    </div>
    <div class="sessions" :style="{ height: sessionsHeight + 'px' }">
      <template v-for="item in sessionRows" :key="item.key">
        <div
          v-if="item.kind === 'project'"
          class="session-item project-row"
          :title="item.project.working_dir"
          @click="toggleProject(item.project.id)"
        >
          <span class="session-label">
            <span class="status-dot" :class="statusDot(item.dot).cls" :title="statusDot(item.dot).title"></span>
            <span class="tree-arrow ms ms-expand" :class="{ open: isProjectEntered(item.project.id) }"></span>
            <span class="tree-icon ms ms-folder"></span>
            <input
              v-if="editingProjectId === item.project.id"
              v-model="editProjectName"
              class="project-rename-input"
              @click.stop
              @keydown.enter="saveProjectName(item.project.id)"
              @keydown.esc="cancelProjectEdit"
            />
            <span v-else class="project-name">{{ item.project.name }}</span>
          </span>
          <span class="project-actions">
            <template v-if="editingProjectId === item.project.id">
              <button class="project-rename editing" type="button" title="Save" @click.stop="saveProjectName(item.project.id)"><span class="ms ms-check"></span></button>
              <button class="project-rename editing" type="button" title="Cancel" @click.stop="cancelProjectEdit"><span class="ms ms-close"></span></button>
            </template>
            <template v-else>
              <button class="project-rename" type="button" title="Rename project" @click.stop="startEditProject(item.project)"><span class="ms ms-edit-square"></span></button>
              <button class="project-add" type="button" title="New session in project" @click.stop="handleCreateInProject(item.project)"><span class="ms ms-add"></span></button>
              <button class="delete" type="button" title="Delete project" @click.stop="handleDeleteProject(item.project)"><span class="ms ms-close"></span></button>
            </template>
          </span>
        </div>
        <div
          v-else-if="item.kind === 'session'"
          class="session-item"
          :class="[item.project ? 'project-session' : '', { active: item.session.id === state.currentSession }]"
          @click="handleSelect(item.session.id)"
        >
          <span class="session-label">
            <span class="status-dot" :class="statusDot(item.dot).cls" :title="statusDot(item.dot).title"></span>
            <span
              v-if="item.kind === 'session' && item.children.length"
              class="tree-arrow ms ms-expand"
              :class="{ open: isSessionExpanded(item.session.id) }"
              :title="isSessionExpanded(item.session.id) ? 'Collapse subagents' : `Expand subagents (${item.children.length})`"
              @click.stop="toggleSessionChildren(item.session.id)"
            ></span>
            <span v-if="item.kind === 'session' && item.children.length && !isSessionExpanded(item.session.id)" class="child-count">{{ item.children.length }}</span>
            <span v-if="item.session.wbs_role" class="wbs-role-badge" :title="wbsRoleTitle(item.session)">
              {{ wbsRoleLabel(item.session) }}
            </span>
            <span v-if="item.session.wbs_current_wi" class="wbs-wi-badge">{{ formatWi(item.session.wbs_current_wi) }}</span>
            {{ item.session.name }}
          </span>
          <span class="delete" @click.stop="handleDelete(item.session.id)"><span class="ms ms-close"></span></span>
        </div>
        <template v-if="sessionChildrenExpanded(item)">
          <div
            v-for="c in item.children"
            :key="c.id"
            class="session-item child"
            :class="[item.project ? 'project-child' : '', { active: c.id === state.currentSession }]"
            @click="handleSelect(c.id)"
          >
            <span class="session-label" :title="childLabel(c)">
              <span v-if="c.is_running" class="running-dot" title="running"></span>
              <span v-if="c.subagent_type" class="child-badge" :class="{ explore: c.subagent_type === 'explore' }" :title="c.subagent_type">
                {{ (c.subagent_type || '').slice(0, 2) }}
              </span>
              <span v-if="c.has_sleep" class="pending-dot" title="suspended (sleep_until)"></span>
              <span v-if="c.sealed" class="sealed-dot" title="finished"></span>
              {{ c.description || c.name }}
            </span>
            <span v-if="!c.is_running" class="delete" title="delete session" @click.stop="handleDelete(c.id)"><span class="ms ms-close"></span></span>
          </div>
        </template>
      </template>
    </div>
    <div class="sidebar-resizer" title="Drag to resize" @pointerdown="startResize"></div>
    <div class="sidebar-bottom">
      <div v-if="state.currentSession" class="session-info">
        <div class="info-row">
          <span class="info-label">Session:</span>
          <template v-if="editingName">
            <input
              v-model="editName"
              class="info-edit"
              type="text"
              @keydown.enter="saveName"
              @keydown.esc="cancelName"
            />
            <button class="icon-btn" title="Save" @click="saveName"><span class="ms ms-check"></span></button>
            <button class="icon-btn" title="Cancel" @click="cancelName"><span class="ms ms-close"></span></button>
          </template>
          <template v-else>
            <span class="info-value" :title="currentSessionName">{{ currentSessionName }}</span>
            <button
              v-if="!state.isSubagent"
              class="icon-btn"
              title="Rename session"
              @click="startEditName"
            ><span class="ms ms-edit-square"></span></button>
          </template>
        </div>
        <div class="info-row">
          <span class="info-label">cwd:</span>
          <span class="info-value" :title="currentSessionCwd">{{ currentSessionCwd }}</span>
        </div>
        <div v-if="projectSelectorVisible" class="info-row">
          <span class="info-label">project:</span>
          <select
            :value="projectSelValue"
            class="info-select"
            title="Sidebar grouping only; does not change cwd"
            @change="handleProjectChange"
          >
            <option value="">(none)</option>
            <option v-for="p in state.projects" :key="p.id" :value="p.id">{{ p.name }}</option>
          </select>
        </div>
        <div v-if="modelSelectorVisible" v-show="!infoCollapsed" class="info-row">
          <span class="info-label">model:</span>
          <span class="info-value" :title="currentModelDesc">{{ currentModelName }}</span>
          <button class="model-conf-btn" title="模型配置：切换主模型，下一次发送生效" @click="openModelModal">Model Conf</button>
        </div>
        <div v-if="modelSelectorVisible" v-show="!infoCollapsed" class="info-row bwrap-row">
          <label
            class="bwrap-toggle"
            title="沙箱开关：bash 与文件工具（read/write/edit/glob/grep）在 bubblewrap 沙箱内执行；关闭后直接访问宿主"
          >
            <input type="checkbox" :checked="useBwrapEnabled" @change="handleUseBwrap" />
            <span class="info-label bwrap-label">Use bwrap</span>
          </label>
          <button
            class="export-btn"
            :disabled="exporting"
            title="导出该 session 的对话（思维链、工具调用、图片）为网页压缩包"
            @click="handleExportHtml"
          >Export HTML</button>
        </div>
        <details v-show="!infoCollapsed">
          <summary>Allowed directories ({{ treeDirs.length }})</summary>
          <div v-if="treeDirs.length === 0" class="requests-empty">
            No allowed directories
          </div>
          <div v-for="entry in treeDirs" :key="entry.path" class="dir-item" :class="{ 'dir-item-global': entry.global }">
            <span class="dir-path" :title="entry.path">
              <span v-if="entry.source" class="dir-source">{{ entry.source }}</span>
              {{ entry.path }}
            </span>
            <span v-if="!entry.global" class="delete" @click="handleRemoveTreeDir(entry)"><span class="ms ms-close"></span></span>
          </div>
          <div class="dir-add">
            <input v-model="newDir" type="text" placeholder="/path/to/dir" @keydown.enter="handleAddDir" />
            <button @click="handleAddDir">+</button>
          </div>
        </details>
        <details v-show="!infoCollapsed" ref="requestsDetails" class="requests-list">
          <summary>Pending Requests ({{ state.pendingRequests.length }})</summary>
          <div v-if="state.pendingRequests.length === 0" class="requests-empty">
            No pending requests
          </div>
          <div v-for="r in state.pendingRequests" :key="r.key" class="request-item">
            <div class="request-item-label">
              <span class="request-kind">dir</span>
              <span class="request-agent" :title="r.session">{{ requestAgentLabel(r) }}</span>
            </div>
            <div class="request-item-detail">{{ requestDetail(r) }}</div>
            <div class="request-actions">
              <button class="request-approve" @click="approveRequest(r)">Approve</button>
              <button class="request-reject" @click="rejectRequest(r)">Reject</button>
            </div>
          </div>
        </details>
        <button
          class="info-collapse-bar"
          :title="infoCollapsed ? '展开会话信息' : '折叠会话信息（只保留 session / cwd / project）'"
          @click="toggleInfoCollapsed"
        >{{ infoCollapsed ? '▼' : '▲' }}</button>
      </div>
      <div v-if="!state.isSubagent && state.currentSession" class="sidebar-tree">
        <div class="sidebar-tree-header">
          <span class="sidebar-tree-title">Session files</span>
        </div>
        <FileTree
          ref="treeRef"
          :session-id="state.currentSession"
          :roots="fsRoots"
          :base="base"
          @open-file="(f) => emit('open-file', f)"
          @root-info="onRootInfo"
        />
      </div>
    </div>
    <div v-if="modelModalOpen" class="model-modal-overlay" @click.self="modelModalOpen = false">
      <div class="model-modal">
        <div class="model-modal-header">
          <span class="model-modal-title">Model Configuration</span>
          <button class="model-modal-close" title="关闭" @click="modelModalOpen = false"><span class="ms ms-close"></span></button>
        </div>
        <div class="model-modal-body">
          <p class="model-modal-hint">切换主模型；当前生成结束后，下一次发送的消息将发给新模型。</p>
          <label v-for="m in state.models" :key="m.name" class="model-option" :class="{ active: pendingModel === m.name }">
            <input v-model="pendingModel" type="radio" :value="m.name" />
            <span class="model-option-main">
              <span class="model-name">{{ m.name }}</span>
              <span class="model-id">{{ m.model }}</span>
              <span v-if="m.enable_vl" class="model-badge vl" title="支持视觉输入">VLM</span>
              <span class="model-check" v-if="currentModelName === m.name" title="当前模型">✓</span>
            </span>
            <span class="model-meta">
              <span class="model-url" :title="m.api_url">{{ m.api_url }}</span>
              <span class="model-limits">ctx {{ m.max_context.toLocaleString() }} · out {{ m.max_tokens.toLocaleString() }} · ratio {{ m.compaction_trigger_ratio }}</span>
            </span>
          </label>
          <div v-if="state.models.length === 0" class="model-empty">
            未配置模型（config.yaml 中缺少 models 列表）
          </div>
        </div>
        <div class="model-modal-footer">
          <button class="modal-btn secondary" @click="modelModalOpen = false">Cancel</button>
          <button class="modal-btn primary" :disabled="!pendingModel || pendingModel === currentModelName" @click="confirmModel">Apply</button>
        </div>
      </div>
    </div>
    <SessionCleanDialog :open="cleanOpen" @close="cleanOpen = false" />
  </aside>
</template>

<script setup lang="ts">
import { ref, computed, watch, onMounted } from 'vue'
import { useStore } from '../store'
import { getCwd, getVersion, removeDir as apiRemoveDir } from '../api'
import type { Session, PendingRequest, Project } from '../types'
import { findSessionRoot } from '../utils/sessions'
import { projectStatus, sessionStatus, statusDot } from '../utils/sessionStatus'
import type { SessionStatus } from '../utils/sessionStatus'
import { useTheme } from '../theme'
import FileTree from './FileTree.vue'
import type { FsRoot } from './FileTree.vue'
import SessionCleanDialog from './SessionCleanDialog.vue'

const emit = defineEmits<{
  select: []
  'open-file': [file: { path: string; name: string; status?: string }]
  'root-info': [info: { path: string; isGit: boolean; branches: string[]; currentBranch: string; base: string }]
}>()

// Diff base branch, shared with the file manager; the tree's change
// highlighting always compares the working tree against it.
const props = defineProps<{ base: string; requestsTick?: number; sidebarWidth: number }>()

const { state, selectSession, createSession, deleteSession, addDir, renameSession, approveRequest, rejectRequest, createProject, deleteProject, renameProject, setSessionProject, selectModel, setUseBwrap, exportSessionHtml } = useStore()
const { theme, toggleTheme } = useTheme()
const workingDir = ref('')
const newDir = ref('')
const version = ref('')
const editingName = ref(false)
const editName = ref('')
// Inline project rename in the project row (pencil button).
const editingProjectId = ref<string | null>(null)
const editProjectName = ref('')
const sessionsHeight = ref(300)
const treeRef = ref<InstanceType<typeof FileTree> | null>(null)
const requestsDetails = ref<HTMLDetailsElement | null>(null)
// Model configuration modal (main sessions only).
const modelModalOpen = ref(false)
const cleanOpen = ref(false)
const pendingModel = ref('')
// Project folders use enter navigation: only one project can be entered at a
// time, and an entered project hides every other project and unassigned
// session. In-memory only; re-derived from the active session on reload.
const enteredProjectId = ref<string | null>(null)
// Subagent lists collapse per session; expanded only while explicitly
// toggled, so new sessions are collapsed by default (in-memory only).
const expandedSessions = ref(new Set<string>())

// The aggregated banner's Review button bumps requestsTick to open the
// Requests list (the user can still collapse/expand it freely afterwards).
watch(
  () => props.requestsTick,
  () => {
    if (requestsDetails.value) requestsDetails.value.open = true
  },
)

// Requests list display helpers: which agent asked, and for what.
function childLabel(c: Session): string {
  return c.subagent_type || ''
}

function requestAgentLabel(r: PendingRequest): string {
  if (r.childType) return `[${r.childType}: ${r.childDescription}]`
  const s = state.sessions.find((x) => x.id === r.session)
  return s?.name || r.session
}

function requestDetail(r: PendingRequest): string {
  return r.path ?? ''
}

function onRootInfo(info: { path: string; isGit: boolean; branches: string[]; currentBranch: string; base: string }) {
  emit('root-info', info)
}

const currentSessionObj = computed(() =>
  state.sessions.find((s) => s.id === state.currentSession),
)
const currentSessionName = computed(() => {
  if (state.isSubagent) return state.subagentDescription || state.currentSession || ''
  return currentSessionObj.value?.name ?? state.currentSession ?? ''
})
const currentSessionCwd = computed(() => currentSessionObj.value?.working_dir ?? '')

// The project selector only makes sense for top-level main sessions: a
// subagent session is nested under its parent and never rendered as an
// independent row.
const projectSelectorVisible = computed(() => {
  if (state.isSubagent) return false
  const cur = currentSessionObj.value
  return !!cur && !cur.parent_session
})
const projectSelValue = computed(() => currentSessionObj.value?.project_id ?? '')

// Model selection applies to main sessions only (subagents inherit the
// parent's model).
const modelSelectorVisible = computed(() => {
  if (state.isSubagent) return false
  const cur = currentSessionObj.value
  return !!cur && !cur.parent_session
})
const currentModelName = computed(() => currentSessionObj.value?.model ?? '')
const currentModelDesc = computed(() => {
  const m = state.models.find((x) => x.name === currentModelName.value)
  return m ? `${m.model} · ${m.api_url}` : currentModelName.value
})

// Session info panel collapse: collapsed keeps only session / cwd / project.
// Remembered across reloads in localStorage, like the sidebar width.
const INFO_COLLAPSED_KEY = 'trilobite.sessionInfoCollapsed'
const infoCollapsed = ref(localStorage.getItem(INFO_COLLAPSED_KEY) === '1')

function toggleInfoCollapsed() {
  infoCollapsed.value = !infoCollapsed.value
  localStorage.setItem(INFO_COLLAPSED_KEY, infoCollapsed.value ? '1' : '0')
}

// Session sandbox switch (persisted per session; sessions without the field
// predate it and default to on).
const useBwrapEnabled = computed(() => currentSessionObj.value?.use_bwrap !== false)

async function handleUseBwrap(e: Event) {
  const target = e.target as HTMLInputElement
  try {
    await setUseBwrap(target.checked)
  } catch (err) {
    target.checked = !target.checked
    alert(err instanceof Error ? err.message : String(err))
  }
}

// Session HTML export: assembling the archive reads every image of the
// conversation, so the button stays disabled until the download is handed off.
const exporting = ref(false)

async function handleExportHtml() {
  if (exporting.value) return
  exporting.value = true
  try {
    await exportSessionHtml()
  } catch (err) {
    alert(err instanceof Error ? err.message : String(err))
  } finally {
    exporting.value = false
  }
}

function openModelModal() {
  pendingModel.value = currentModelName.value
  modelModalOpen.value = true
}

async function confirmModel() {
  const target = pendingModel.value
  modelModalOpen.value = false
  if (!target || target === currentModelName.value) return
  try {
    await selectModel(target)
  } catch (err) {
    alert(err instanceof Error ? err.message : String(err))
  }
}

async function handleProjectChange(e: Event) {
  const v = (e.target as HTMLSelectElement).value
  try {
    await setSessionProject(v || null)
  } catch (err) {
    alert(err instanceof Error ? err.message : String(err))
  }
}

// File tree roots: the session's working dir, the authorized dirs and the
// session's /tmp (the sandbox scratch directory while bwrap is on, the host's
// /tmp otherwise -- the same /tmp the agent's tools see). The key is a joined
// string so the tree only rebuilds when they actually change (the sessions
// list itself is polled every 3 s); the sandbox switch is part of it because
// it decides which directory /tmp names.
const rootsKey = computed(() => {
  const cur = currentSessionObj.value
  if (!cur) return ''
  const tmp = useBwrapEnabled.value ? 'tmp:sandbox' : 'tmp:host'
  return [cur.working_dir, ...state.additionalDirs, tmp].join('\n')
})
const fsRoots = ref<FsRoot[]>([])
watch(rootsKey, (key) => {
  const cur = currentSessionObj.value
  if (!key || !cur) {
    fsRoots.value = []
    return
  }
  fsRoots.value = [
    ...[cur.working_dir, ...state.additionalDirs].map((p) => ({ path: p, name: basename(p) })),
    {
      path: '/tmp',
      name: '/tmp',
      title: useBwrapEnabled.value ? '/tmp (session scratch)' : '/tmp (host)',
      collapsed: true,
    },
  ]
}, { immediate: true })

function basename(p: string): string {
  const parts = p.split('/').filter(Boolean)
  return parts[parts.length - 1] || p
}

// Drag the divider between the session list and the bottom panel. Pointer
// events so mouse, touch and pen all drag it; the divider's CSS
// `touch-action: none` keeps a finger drag from scrolling the list instead.
function startResize(e: PointerEvent) {
  if (e.button !== 0) return
  e.preventDefault()
  const startY = e.clientY
  const startH = sessionsHeight.value
  const onMove = (ev: PointerEvent) => {
    sessionsHeight.value = Math.min(600, Math.max(100, startH + (ev.clientY - startY)))
  }
  const onUp = () => {
    window.removeEventListener('pointermove', onMove)
    window.removeEventListener('pointerup', onUp)
    window.removeEventListener('pointercancel', onUp)
    document.body.style.cursor = ''
    document.body.style.userSelect = ''
  }
  document.body.style.cursor = 'row-resize'
  document.body.style.userSelect = 'none'
  window.addEventListener('pointermove', onMove)
  window.addEventListener('pointerup', onUp)
  window.addEventListener('pointercancel', onUp)
}

// Refresh the tree after the file manager saves a file.
function reloadTreeDir(path: string) {
  treeRef.value?.reloadDir(path)
}

defineExpose({ reloadTreeDir })

// fsRefreshTick is bumped when a tool that can write finishes (the agent's
// `fs_changed` event, forwarded to the parent session for subagents), on
// subagent updates and on run ends. Reload the tree so files the agent
// created or modified show up without waiting for the session poll.
// Debounced so a burst of tool completions collapses into a single reload.
let refreshTimer: ReturnType<typeof setTimeout> | null = null
watch(
  () => state.fsRefreshTick,
  () => {
    if (refreshTimer) clearTimeout(refreshTimer)
    refreshTimer = setTimeout(() => treeRef.value?.reloadAll(), 500)
  },
)

interface SessionNode extends Session {
  children: Session[]
}

// Flat render list for the sidebar: a project folder row (with its member
// sessions nested under it when expanded) followed by every top-level
// session and its subagent children. Projects come first, in creation
// order; unassigned sessions follow. Each row carries its persistent
// status dot (running > suspended > idle).
type SessionRow =
  | { key: string; kind: 'project'; project: Project; children: Session[]; dot: SessionStatus }
  | { key: string; kind: 'session'; session: SessionNode; children: Session[]; project: boolean; dot: SessionStatus }

function isProjectEntered(id: string): boolean {
  return enteredProjectId.value === id
}

// Click a project to enter it (only its sessions show); click the entered
// project again to collapse it and return to the top level.
function toggleProject(id: string) {
  enteredProjectId.value = enteredProjectId.value === id ? null : id
}

function isSessionExpanded(id: string): boolean {
  return expandedSessions.value.has(id)
}

// Type-guard variant for templates, where vue-tsc loses the v-else-if
// narrowing on union rows inside nested v-if elements.
function sessionChildrenExpanded(item: SessionRow): boolean {
  return item.kind === 'session' && isSessionExpanded(item.session.id)
}

function toggleSessionChildren(id: string) {
  const s = new Set(expandedSessions.value)
  if (s.has(id)) s.delete(id)
  else s.add(id)
  expandedSessions.value = s
}

const sessionRows = computed<SessionRow[]>(() => {
  const all = state.sessions
  const childrenByParent = new Map<string, Session[]>()
  for (const s of all) {
    if (s.parent_session) {
      const arr = childrenByParent.get(s.parent_session) ?? []
      arr.push(s)
      childrenByParent.set(s.parent_session, arr)
    }
  }
  const toNode = (s: Session): SessionNode => ({
    ...s,
    children: (childrenByParent.get(s.id) ?? []).slice().sort(
      // Newest on top, descending by created_at, with missing timestamps
      // (legacy sessions) pushed to the bottom.
      (a, b) => (b.created_at ?? 0) - (a.created_at ?? 0),
    ),
  })
  // Running sessions first, then sessions suspended via sleep_until
  // (blue dot), then by last activity (updated_at descending, history.json
  // mtime set by the server; missing timestamps of legacy sessions count
  // as zero), then by name.
  const sortTop = (list: Session[]) =>
    list.slice().sort((a, b) => {
      const rank = (s: Session) => (s.is_running ? 2 : s.has_sleep ? 1 : 0)
      const byRank = rank(b) - rank(a)
      if (byRank !== 0) return byRank
      const byTime = (b.updated_at ?? b.created_at ?? 0) - (a.updated_at ?? a.created_at ?? 0)
      if (byTime !== 0) return byTime
      return a.name.localeCompare(b.name)
    })

  const rows: SessionRow[] = []
  const projectIds = new Set(state.projects.map((p) => p.id))
  const projects = state.projects.slice().sort((a, b) =>
    (a.created_at ?? 0) - (b.created_at ?? 0) || a.name.localeCompare(b.name),
  )
  const pushProjectRow = (p: Project, withSessions: boolean) => {
    const members = all.filter((s) => !s.parent_session && s.project_id === p.id)
    rows.push({ key: 'p:' + p.id, kind: 'project', project: p, children: [], dot: projectStatus(members) })
    if (!withSessions) return
    for (const node of sortTop(members).map(toNode)) {
      rows.push({ key: node.id, kind: 'session', session: node, children: node.children, project: true, dot: sessionStatus(node) })
    }
  }
  // Entered project: only that folder's sessions show (enter navigation).
  if (enteredProjectId.value && projects.some((p) => p.id === enteredProjectId.value)) {
    pushProjectRow(projects.find((p) => p.id === enteredProjectId.value)!, true)
    return rows
  }
  // Top level: every project renders as a single collapsed row; sessions
  // referencing a deleted/unknown project render as unassigned.
  for (const p of projects) {
    pushProjectRow(p, false)
  }
  const free = all.filter(
    (s) => !s.parent_session && !(s.project_id && projectIds.has(s.project_id)),
  )
  for (const node of sortTop(free).map(toNode)) {
    rows.push({ key: node.id, kind: 'session', session: node, children: node.children, project: false, dot: sessionStatus(node) })
  }
  return rows
})

// Entering is in-memory only: after a reload, re-enter the project holding
// the active session so it stays visible. Assigning the current session to a
// project (or un-assigning it) follows along; subagent sessions never steer
// the view.
watch(
  () => {
    if (state.isSubagent) return undefined
    const cur = currentSessionObj.value
    if (cur?.parent_session) return undefined
    return cur?.project_id ?? null
  },
  (pid) => {
    if (pid !== undefined) enteredProjectId.value = pid
  },
  { immediate: true },
)

onMounted(() => {
  resetDefaults()
  getVersion().then((v) => (version.value = v)).catch(() => {})
})

function startEditName() {
  editName.value = currentSessionObj.value?.name ?? ''
  editingName.value = true
}

async function saveName() {
  const newName = editName.value.trim()
  editingName.value = false
  if (newName && newName !== currentSessionObj.value?.name) {
    await renameSession(newName)
  }
}

function cancelName() {
  editingName.value = false
}

async function handleSelect(id: string) {
  editingName.value = false
  await selectSession(id)
  emit('select')
}

// The Work Items panel replaces the chat in the main area; it is a view onto
// the scheduler (not a session), so no session is selected or created here.
function openWbs() {
  state.view = 'wbs'
  emit('select')
}

// Worker sessions are labelled with the role they serve plus the work item they
// are currently on. The lane is an internal scheduling detail and stays out of
// the UI.
function wbsRoleLabel(s: Session): string {
  return s.wbs_role || ''
}

function wbsRoleTitle(s: Session): string {
  const owner = s.wbs_owner_wi ? ` · ${formatWi(s.wbs_owner_wi)}` : ''
  return `WBS ${wbsRoleLabel(s)}${owner}`
}

function formatWi(wi: number): string {
  return `WI${String(wi).padStart(5, '0')}`
}

// The header has a single working-directory field; the session/project name
// defaults to it (both can be renamed later).
async function handleCreate() {
  const dir = workingDir.value.trim()
  if (!dir) {
    alert('Please fill in the working directory')
    return
  }
  try {
    await createSession(dir, dir)
    resetDefaults()
  } catch (e) {
    alert(e instanceof Error ? e.message : String(e))
  }
}

// Chat mode needs no working directory: the backend creates chat_files inside
// the session folder and uses it as the working directory. The name is left to
// the auto-namer until renamed.
async function handleCreateChat() {
  try {
    await createSession('', null, undefined, 'chat')
    resetDefaults()
  } catch (e) {
    alert(e instanceof Error ? e.message : String(e))
  }
}

// Projects reuse the header's working directory field as name + directory.
async function handleCreateProject() {
  const dir = workingDir.value.trim()
  if (!dir) {
    alert('Please fill in the working directory')
    return
  }
  try {
    await createProject(dir, dir)
    resetDefaults()
  } catch (e) {
    alert(e instanceof Error ? e.message : String(e))
  }
}

// Create a session that belongs to the project, using the project's folder
// and name as the defaults.
async function handleCreateInProject(p: Project) {
  try {
    await createSession(p.name, p.working_dir, p.id)
    resetDefaults()
  } catch (e) {
    alert(e instanceof Error ? e.message : String(e))
  }
}

async function handleDeleteProject(p: Project) {
  if (!confirm(`Delete project "${p.name}"? Its sessions are kept (unassigned).`)) return
  try {
    await deleteProject(p.id)
    if (enteredProjectId.value === p.id) enteredProjectId.value = null
  } catch (e) {
    alert(e instanceof Error ? e.message : String(e))
  }
}

async function resetDefaults() {
  try {
    workingDir.value = await getCwd()
  } catch {
    workingDir.value = ''
  }
}

function startEditProject(p: Project) {
  editingProjectId.value = p.id
  editProjectName.value = p.name
}

async function saveProjectName(id: string) {
  const newName = editProjectName.value.trim()
  editingProjectId.value = null
  if (!newName || newName === state.projects.find((p) => p.id === id)?.name) return
  try {
    await renameProject(id, newName)
  } catch (e) {
    alert(e instanceof Error ? e.message : String(e))
  }
}

function cancelProjectEdit() {
  editingProjectId.value = null
}

async function handleDelete(id: string) {
  const s = state.sessions.find((x) => x.id === id)
  const label = s?.description || s?.name || id
  if (!confirm(`Delete session "${label}"?`)) return
  await deleteSession(id)
}

async function handleAddDir() {
  const path = newDir.value.trim()
  if (!path) return
  await addDir(path)
  newDir.value = ''
}

// ── allowed directories (tree-scoped) ─────────────────────────────────────
// Allowed directories are per-session, but a subagent inherits the parent's
// grants and may add its own, so the same path can legitimately live in
// several sessions of one tree. Show the union of the current session tree
// deduped by path instead, with the owning session labelled on entries that
// do not belong to the session being viewed. The + box still adds to the
// viewed session only.
interface DirEntry {
  sessionId: string
  path: string
  source: string | null
  /** Grant comes from the config's global allowed_dirs (not removable). */
  global?: boolean
}

// Trailing slashes are stripped so `/foo/` and `/foo` (legacy data written
// before dirs were canonicalized server-side) collapse into one entry.
function dirKey(p: string): string {
  return p.replace(/\/+$/, '') || p
}

function sessionLabel(s: Session): string {
  return s.subagent_type ? `[${s.subagent_type}: ${s.description || s.id}]` : s.name
}

const treeDirs = computed<DirEntry[]>(() => {
  const cur = state.currentSession
  if (!cur) return []
  const root = findSessionRoot(state.sessions, cur)
  if (!root) return []
  const tree = state.sessions.filter((s) => s.id === root || s.parent_session === root)
  const byPath = new Map<string, DirEntry>()
  const entries: DirEntry[] = []
  // Global fixed grants (config allowed_dirs) come first; shown in gray and
  // not removable. A session-level grant of the same path demotes the entry
  // to a regular session entry: removing it only drops the session grant.
  for (const p of state.globalDirs) {
    const key = dirKey(p)
    if (!byPath.has(key)) {
      const entry: DirEntry = { sessionId: '', path: key, source: null, global: true }
      byPath.set(key, entry)
      entries.push(entry)
    }
  }
  for (const s of tree) {
    for (const p of s.additional_dirs ?? []) {
      const key = dirKey(p)
      const existing = byPath.get(key)
      if (existing) {
        // Same directory granted to several sessions: prefer the entry owned
        // by the viewed session (no badge); otherwise merge the owner label.
        if (existing.global) {
          existing.global = false
          existing.sessionId = s.id
          existing.source = s.id === cur ? null : sessionLabel(s)
        } else if (s.id === cur) {
          existing.sessionId = s.id
          existing.source = null
        } else if (existing.sessionId !== cur && existing.source) {
          existing.source += ` + ${sessionLabel(s)}`
        }
        continue
      }
      const entry: DirEntry = {
        sessionId: s.id,
        path: key,
        source: s.id === cur ? null : sessionLabel(s),
      }
      byPath.set(key, entry)
      entries.push(entry)
    }
  }
  return entries
})

async function handleRemoveTreeDir(entry: DirEntry) {
  // The entry may represent the same dir granted to several sessions in the
  // tree; remove it from every session that holds it so it does not reappear
  // through another owner. The server canonicalizes paths, so a legacy
  // `/foo/` entry is matched and removed too.
  const root = findSessionRoot(state.sessions, state.currentSession)
  if (!root) return
  const tree = state.sessions.filter((s) => s.id === root || s.parent_session === root)
  for (const s of tree) {
    const dirs = await apiRemoveDir(s.id, entry.path)
    if (s.id === state.currentSession) state.additionalDirs = dirs
    else s.additional_dirs = dirs
  }
}
</script>

<style scoped>
/* Title row: app name on the left, the icon actions (session clean, theme
   toggle) on the right. */
/* h1's own bottom margin lives here (on the row) so flex centering aligns
   the icons with the title text instead of the title's margin box. */
.sidebar-title-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  margin-bottom: 10px;
}
.sidebar-title-row h1 {
  margin-bottom: 0;
}
.title-actions {
  display: flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
}
/* Extra specificity so the global `.sidebar-header button` rule (full-width,
   accent background) does not stretch these icon buttons. */
.sidebar-header .title-icon {
  width: auto;
  margin-top: 0;
  padding: 2px 4px;
  background: none;
  border: none;
  border-radius: 3px;
  color: var(--text-muted);
  font-size: 16px;
  line-height: 1;
  flex-shrink: 0;
  cursor: pointer;
}
.sidebar-header .title-icon:hover {
  color: var(--text);
}

.model-conf-btn {
  flex-shrink: 0;
  padding: 2px 8px;
  background: var(--accent);
  color: var(--text-contrast);
  border: none;
  border-radius: 3px;
  font-family: inherit;
  font-size: 11px;
  cursor: pointer;
}
.model-conf-btn:hover { background: var(--accent-hover); }

/* Session HTML export: same filled button as Model Conf, sat at the right end
   of the Use bwrap row. */
.export-btn {
  margin-left: auto;
  flex-shrink: 0;
  padding: 2px 8px;
  background: var(--accent);
  color: var(--text-contrast);
  border: none;
  border-radius: 3px;
  font-family: inherit;
  font-size: 11px;
  cursor: pointer;
}
.export-btn:hover { background: var(--accent-hover); }
.export-btn:disabled {
  background: var(--bg-widget);
  color: var(--text-muted);
  cursor: default;
}

.model-modal-overlay {
  position: fixed;
  inset: 0;
  background: var(--overlay);
  z-index: 1000;
  display: flex;
  align-items: center;
  justify-content: center;
}

.model-modal {
  width: 520px;
  max-width: 90vw;
  max-height: 80vh;
  display: flex;
  flex-direction: column;
  background: var(--bg-panel);
  border: 1px solid var(--border);
  border-radius: 6px;
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.5);
}

.model-modal-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 14px;
  border-bottom: 1px solid var(--border);
}

.model-modal-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text);
}

.model-modal-close {
  background: none;
  border: none;
  color: var(--text-muted);
  font-size: 14px;
  cursor: pointer;
  line-height: 1;
  padding: 2px;
}
.model-modal-close:hover { color: var(--text-bright); }

.model-modal-body {
  padding: 10px 14px;
  overflow-y: auto;
}

.model-modal-hint {
  margin: 0 0 10px;
  font-size: 11px;
  color: var(--text-muted);
}

.model-option {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
  margin-bottom: 6px;
  background: var(--bg-inset);
  border: 1px solid var(--border);
  border-radius: 4px;
  cursor: pointer;
}
.model-option:hover { border-color: var(--accent); }
.model-option.active { border-color: var(--accent); background: var(--bg-selected); }
.model-option input[type='radio'] { flex-shrink: 0; }

.model-option-main {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  flex-shrink: 1;
}
.model-name { font-size: 13px; color: var(--text); font-weight: 600; white-space: nowrap; }
.model-id { font-size: 11px; color: var(--accent-soft); white-space: nowrap; }
.model-badge.vl {
  font-size: 10px;
  color: var(--success);
  border: 1px solid var(--success);
  border-radius: 3px;
  padding: 0 4px;
  flex-shrink: 0;
}
.model-check { font-size: 12px; color: var(--success); flex-shrink: 0; }

.model-meta {
  display: flex;
  flex-direction: column;
  min-width: 0;
  flex: 1;
  align-items: flex-end;
}
.model-url {
  font-size: 10px;
  color: var(--text-muted);
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.model-limits { font-size: 10px; color: var(--text-ghost); white-space: nowrap; }

.model-empty {
  padding: 12px;
  font-size: 12px;
  color: var(--text-muted);
  text-align: center;
}

.model-modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  padding: 10px 14px;
  border-top: 1px solid var(--border);
}
.modal-btn {
  padding: 5px 14px;
  border-radius: 3px;
  font-family: inherit;
  font-size: 12px;
  cursor: pointer;
  border: 1px solid var(--border);
}
.modal-btn.primary {
  background: var(--accent);
  color: var(--text-contrast);
  border-color: var(--accent);
}
.modal-btn.primary:hover:not(:disabled) { background: var(--accent-hover); }
.modal-btn.primary:disabled { opacity: 0.5; cursor: default; }
.modal-btn.secondary { background: var(--bg-input); color: var(--text); }
.modal-btn.secondary:hover { background: var(--bg-input-hover); }

/* WBS worker session badges: the role served and the work item in
   progress, matching the subagent badge's compact look. */
.session-item .wbs-role-badge {
  font-size: 9px;
  font-weight: 600;
  padding: 1px 4px;
  border-radius: 2px;
  background: var(--chip-blue-bg);
  color: var(--accent-soft);
  flex-shrink: 0;
}
.session-item .wbs-wi-badge {
  font-size: 9px;
  font-family: ui-monospace, monospace;
  padding: 1px 4px;
  border-radius: 2px;
  background: var(--chip-green-bg);
  color: var(--text-faint);
  flex-shrink: 0;
}

/* WorkItems entry: the only button in its row, highlighted while the panel is
   open. */
.sidebar-header .header-buttons button.active {
  background: var(--accent);
  color: var(--text-contrast);
}
.sidebar-header .header-buttons button.active:hover { background: var(--accent-hover); }
</style>
