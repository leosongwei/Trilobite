<template>
  <div v-if="authState !== 'ok'" class="auth-screen">
    <form v-if="authState === 'required'" class="auth-card" @submit.prevent="submitAuth">
      <h1>Trilobite</h1>
      <p class="auth-hint">Enter the access key printed when the server started.</p>
      <input
        v-model="authKey"
        type="password"
        placeholder="access key"
        autofocus
        autocomplete="off"
      />
      <button type="submit" :disabled="authSubmitting">Unlock</button>
      <p v-if="authError" class="auth-error">{{ authError }}</p>
    </form>
  </div>
  <div v-else class="app" :class="{ 'sidebar-open': sidebarOpen }">
    <div class="sidebar-backdrop" @click="sidebarOpen = false"></div>
    <SessionSidebar
      ref="sidebarRef"
      :base="diffBase"
      :sidebar-width="sidebarWidth"
      :requests-tick="requestsTick"
      @select="sidebarOpen = false"
      @open-file="handleOpenFile"
      @root-info="(info) => { rootInfoMap[info.path] = info }"
    />
    <div class="sidebar-width-resizer" title="Drag to resize" @mousedown="startWidthResize"></div>
    <main class="main">
      <button class="menu-toggle" @click="sidebarOpen = true"><span class="ms ms-menu"></span></button>
      <FileManager
        v-if="state.view === 'files' && state.currentSession"
        :session-id="state.currentSession"
        :file="openedFile"
        :root-info="rootInfoMap"
        :base="diffBase"
        @close="state.view = 'chat'"
        @file-saved="(dir) => sidebarRef?.reloadTreeDir(dir)"
        @update:base="(b) => { diffBase = b }"
      />
      <WbsView v-else-if="state.view === 'wbs'" />
      <template v-else>
        <!-- Top bars stack: a session can be a subagent, suspended, and the
             lane of a work item at the same time. -->
        <div v-if="state.isSubagent || currentSessionInfo?.has_sleep || wbsWi" class="top-bars">
          <div v-if="state.isSubagent" class="subagent-bar">
            <button class="back-btn" @click="goParent"><span class="ms ms-back"></span> parent</button>
            <span class="subagent-tag" :class="state.subagentType">{{ state.subagentType }}</span>
            <span class="subagent-title">{{ state.subagentDescription || state.currentSession }}</span>
            <span v-if="state.sealed" class="sealed-label">finished (read-only)</span>
          </div>
          <div v-if="wbsWi" class="wi-banner">
            <span class="wi-label">Work Item</span>
            <button
              class="wi-link"
              :title="`Open ${formatWi(wbsWi)} in Work Items`"
              @click="openWbsItem(wbsWi)"
            >{{ formatWi(wbsWi) }}</button>
            <span v-if="wbsWiTitle" class="wi-title">{{ wbsWiTitle }}</span>
          </div>
          <div v-if="currentSessionInfo?.has_sleep" class="sleep-banner">
            <span class="sleep-text">⏳ 挂起至 {{ formatSleepUntil(currentSessionInfo.sleep_until) }}</span>
            <button class="wake-btn" :disabled="state.isStreaming" title="结束挂起，立即继续对话" @click="wakeNow">立即唤醒</button>
          </div>
        </div>
        <ChatView />
        <template v-if="state.currentSession">
          <div v-if="bannerRequest" class="permission-banner">
            <span>{{ bannerText }}</span>
            <button class="approve" @click="approveRequest(bannerRequest)">{{ bannerApproveLabel }}</button>
            <button class="reject" @click="rejectRequest(bannerRequest)">{{ bannerRejectLabel }}</button>
          </div>
          <div v-else-if="treePendingCount > 1" class="permission-banner">
            <span>{{ treePendingCount }} permission requests are pending</span>
            <button class="approve" @click="openRequestsList">Review</button>
          </div>
          <ChatInput />
          <TokenBar />
        </template>
      </template>
    </main>
  </div>
</template>

<script setup lang="ts">
import { computed, reactive, ref, watch, onMounted, onUnmounted } from 'vue'
import { useStore } from './store'
import * as api from './api'
import SessionSidebar from './components/SessionSidebar.vue'
import ChatView from './components/ChatView.vue'
import ChatInput from './components/ChatInput.vue'
import TokenBar from './components/TokenBar.vue'
import FileManager from './components/FileManager.vue'
import WbsView from './components/WbsView.vue'
import type { RootInfo } from './components/FileManager.vue'
import type { OpenFilePayload } from './components/FileTree.vue'
import type { PendingRequest } from './types'
import { findSessionRoot } from './utils/sessions'
import { startFaviconSync } from './utils/favicon'

const { state, loadSessions, approveRequest, rejectRequest, selectSession, ensureWbsPolling, stopWbsPolling, openWbsItem } = useStore()

// The current session's full record from the session poll; a session
// suspended via sleep_until carries has_sleep/sleep_until which the
// suspension banner renders.
const currentSessionInfo = computed(() =>
  state.sessions.find((s) => s.id === state.currentSession) ?? null,
)

// A WBS lane session works on one work item at a time; the banner carries its
// number (linking back to the detail page in the Work Items panel) and its
// title path (ancestor titles joined with ' . ', just its own for a root WI).
const wbsWi = computed(() => currentSessionInfo.value?.wbs_current_wi ?? null)
const wbsWiTitle = computed(() => currentSessionInfo.value?.wbs_current_wi_title ?? '')

function formatWi(n: number): string {
  return `WI${String(n).padStart(5, '0')}`
}

function formatSleepUntil(ts?: number | null): string {
  if (!ts) return '-'
  return new Date(ts * 1000).toLocaleString()
}

async function wakeNow() {
  const info = currentSessionInfo.value
  if (!info?.has_sleep) return
  try {
    await api.wakeSession(info.id)
  } catch (e) {
    alert(e instanceof Error ? e.message : String(e))
  }
}
const sidebarOpen = ref(false)
// Sidebar width, draggable on desktop and persisted across reloads. On mobile
// the CSS overrides the width (drawer) and the resizer is hidden.
const sidebarWidth = ref(Number(localStorage.getItem('trilobite.sidebarWidth')) || 260)
const sidebarRef = ref<InstanceType<typeof SessionSidebar> | null>(null)
const openedFile = ref<OpenFilePayload | null>(null)
// Diff base ref, shared by the sidebar tree (change highlighting) and the file
// manager (diff view + branch selector). Empty until the first listing: the
// backend resolves the workspace's own mainline (main/master/trunk/remote
// HEAD), so no branch name is assumed here.
const diffBase = ref('')
// Git info per workspace root, collected from the sidebar tree's root-info
// events; the file manager needs it for the diff branch selector.
const rootInfoMap = reactive<Record<string, RootInfo>>({})

// ── permission banners ─────────────────────────────────────────────────────
// The banner shows pending requests of the current session tree (the main
// session and its subagents), no matter which session is being viewed, so a
// subagent's request is visible while browsing a sibling.
function sessionRoot(id: string | null): string | null {
  return findSessionRoot(state.sessions, id)
}

const treePending = computed<PendingRequest[]>(() => {
  const root = sessionRoot(state.currentSession)
  if (!root) return []
  return state.pendingRequests.filter((r) => sessionRoot(r.session) === root)
})

const treePendingCount = computed(() => treePending.value.length)

// One pending request: show its details with Approve/Reject. Several: collapse
// to a count and point at the sidebar Requests list.
const bannerRequest = computed(() =>
  treePending.value.length === 1 ? treePending.value[0] : null,
)

const bannerText = computed(() => {
  const r = bannerRequest.value
  if (!r) return ''
  if (r.childType) {
    return `Subagent [${r.childType}: ${r.childDescription}] needs access to: ${r.path}`
  }
  return `Agent needs access to: ${r.path}`
})

const bannerApproveLabel = computed(() => 'Grant')
const bannerRejectLabel = computed(() => 'Deny')

// The aggregated banner's Review button opens the sidebar and expands the
// Requests list (SessionSidebar watches the tick).
const requestsTick = ref(0)
function openRequestsList() {
  sidebarOpen.value = true
  requestsTick.value++
}

// Clicking a file in the sidebar tree opens it in the file manager view.
function handleOpenFile(f: OpenFilePayload) {
  openedFile.value = f
  state.view = 'files'
  sidebarOpen.value = false
}

// Drag the divider between the sidebar and the chat to resize the sidebar
// width. Clamped to keep the chat usable (min 200 px) and the sidebar under
// half the viewport.
function startWidthResize(e: MouseEvent) {
  e.preventDefault()
  const startX = e.clientX
  const startW = sidebarWidth.value
  const onMove = (ev: MouseEvent) => {
    sidebarWidth.value = Math.min(
      Math.max(startW + (ev.clientX - startX), 200),
      Math.round(window.innerWidth * 0.4),
    )
  }
  const onUp = () => {
    window.removeEventListener('mousemove', onMove)
    window.removeEventListener('mouseup', onUp)
    document.body.style.cursor = ''
    document.body.style.userSelect = ''
    localStorage.setItem('trilobite.sidebarWidth', String(sidebarWidth.value))
  }
  document.body.style.cursor = 'col-resize'
  document.body.style.userSelect = 'none'
  window.addEventListener('mousemove', onMove)
  window.addEventListener('mouseup', onUp)
}

// Access-key gate: 'checking' while probing the server, 'required' shows the
// key dialog, 'ok' renders the app.
const authState = ref<'checking' | 'required' | 'ok'>('checking')
const authKey = ref('')
const authError = ref('')
const authSubmitting = ref(false)

const parentSession = computed(() => {
  const cur = state.sessions.find((s) => s.id === state.currentSession)
  return cur?.parent_session ?? null
})

function goParent() {
  if (parentSession.value) selectSession(parentSession.value)
}

watch(() => state.currentSession, () => {
  sidebarOpen.value = false
  state.view = 'chat'
  openedFile.value = null
  diffBase.value = ''
  for (const k of Object.keys(rootInfoMap)) delete rootInfoMap[k]
})

// The WBS panel is a view onto scheduler-owned state, so it polls while it is
// on screen and stops as soon as the user navigates away.
watch(() => state.view, (view) => {
  if (view === 'wbs') ensureWbsPolling()
  else stopWbsPolling()
})

async function init() {
  // Opening the printed link (?token=...) exchanges the token for the session
  // cookie right away, then strips it from the URL so it does not linger in
  // the address bar / browser history.
  const token = new URLSearchParams(location.search).get('token')
  if (token) {
    try {
      await api.login(token)
      history.replaceState({}, '', location.pathname)
    } catch {
      // Stale token (server restarted): fall through to the dialog.
    }
  }
  const { authenticated } = await api.getAuthStatus()
  if (authenticated) {
    authState.value = 'ok'
    loadSessions()
  } else {
    authState.value = 'required'
  }
}

async function submitAuth() {
  authError.value = ''
  authSubmitting.value = true
  try {
    await api.login(authKey.value.trim())
    authState.value = 'ok'
    authKey.value = ''
    loadSessions()
  } catch {
    authError.value = 'Invalid key'
  } finally {
    authSubmitting.value = false
  }
}

function showAuthDialog() {
  authState.value = 'required'
}

onMounted(() => {
  startFaviconSync()
  window.addEventListener('trilobite:unauthorized', showAuthDialog)
  init()
})
onUnmounted(() => {
  window.removeEventListener('trilobite:unauthorized', showAuthDialog)
})
</script>
