import { computed, reactive } from 'vue'
import type { Session, ChatItem, ToolDisplay, SubagentChild, HistoryMessage, SSEEvent, TurnItem, PendingRequest, Project, ModelOption, WbsItem, WbsPickItem, WbsTodo, WbsProject, WbsState } from './types'
import * as api from './api'
import { buildExportHtml, exportFolderName } from './utils/exportHtml'
import { EXPORT_CSS } from './utils/exportStyle'
import { createZip, type ZipEntry } from './utils/zip'

/** Main area view: the chat, the file manager, or the Work Items (WBS) panel. */
export type MainView = 'chat' | 'files' | 'wbs'

// Everything the WBS panel renders from. Loaded in one round trip so the tree,
// the to-do buckets and the scheduler status never disagree about a version.
interface WbsSlice {
  /** Store version the loaded data belongs to (the poll compares it). */
  version: number
  enabled: boolean
  dbHealth: WbsState['db_health'] | null
  items: WbsItem[]
  todo: WbsTodo | null
  projects: WbsProject[]
  state: WbsState | null
  loading: boolean
  error: string
}

interface State {
  sessions: Session[]
  projects: Project[]
  models: ModelOption[]
  currentSession: string | null
  chatItems: ChatItem[]
  isStreaming: boolean
  tokenCount: number
  maxTokens: number
  statusText: string | null
  streamTick: number
  // Bumped when a tool that can write finishes (the agent's `fs_changed`
  // event), or on subagent state changes / run ends - the moments files can
  // actually change. The sidebar "Session files" tree and the file manager's
  // open file watch it to reload so anything the agent created/modified shows
  // up promptly.
  fsRefreshTick: number
  additionalDirs: string[]
  // Global fixed allowed dirs from the config (init event): granted to every
  // session, shown in the sidebar in gray with no remove button.
  globalDirs: string[]
  // Secondary directories of the current session's project (init event):
  // granted to every member session, managed in the project config panel.
  projectDirs: string[]
  // Pending approval requests (directory grants), one entry per
  // requesting session. Concurrent requests from the main session and several
  // subagents never overwrite each other; the banner and the sidebar Requests
  // list both render from this array. Entries are pruned when the requesting
  // session stops running (an unanswered request blocks its run).
  pendingRequests: PendingRequest[]
  isSubagent: boolean
  sealed: boolean
  subagentType: string | null
  subagentDescription: string
  // Which panel fills the main area. Single source of truth: the sidebar and
  // the file manager's Back button both set it.
  view: MainView
  wbs: WbsSlice
  // Bumped after every WBS load so the panel re-renders derived trees.
  wbsTick: number
  // Work item the panel has selected (detail pane).
  wbsSelected: number | null
  // A WI another view asked the panel to show (the session's WI banner); the
  // panel consumes it, opens its detail and clears it again.
  wbsFocusWi: number | null
}

const state = reactive<State>({
  sessions: [],
  projects: [],
  models: [],
  currentSession: null,
  chatItems: [],
  isStreaming: false,
  tokenCount: 0,
  maxTokens: 0,
  statusText: null,
  streamTick: 0,
  fsRefreshTick: 0,
  additionalDirs: [],
  globalDirs: [],
  projectDirs: [],
  pendingRequests: [],
  isSubagent: false,
  sealed: false,
  subagentType: null,
  subagentDescription: '',
  view: 'chat',
  wbs: {
    version: -1,
    // Matches the backend default (scheduler_enabled=1) so the toggle does not
    // flash "paused" before the first /state response lands.
    enabled: true,
    dbHealth: null,
    items: [],
    todo: null,
    projects: [],
    state: null,
    loading: false,
    error: '',
  },
  wbsTick: 0,
  wbsSelected: null,
  wbsFocusWi: null,
})

// Whether the current session's model supports visual input. Derived from the
// session's model × the configured models list instead of being pushed once:
// any change to the session's model (own apply or another tab's, via the
// sessions poll) flips the upload button immediately, so it always follows
// the model the session will actually talk to.
const enableVl = computed(() => {
  const s = state.sessions.find((x) => x.id === state.currentSession)
  const opt = s?.model ? state.models.find((m) => m.name === s.model) : undefined
  return (opt ?? state.models[0])?.enable_vl ?? false
})

let currentTurnIdx = -1
let currentToolIdx = -1

function getCurrentTurn(): TurnItem | null {
  if (currentTurnIdx < 0) return null
  const item = state.chatItems[currentTurnIdx]
  if (item && item.kind === 'turn') return item
  return null
}

function getCurrentTool(): ToolDisplay | null {
  const turn = getCurrentTurn()
  if (!turn) return null
  if (currentToolIdx < 0) return null
  return turn.tools[currentToolIdx] ?? null
}

// A deferred sleep_until result arrives between runs (timer wake-up or a
// user interrupt), after the sleeping turn already closed -- locate its
// pending entry by tool_call_id, scanning newest first.
function findPendingToolByCallId(callId?: string): ToolDisplay | null {
  if (!callId) return null
  for (let i = state.chatItems.length - 1; i >= 0; i--) {
    const item = state.chatItems[i]
    if (item.kind !== 'turn') continue
    const tool = item.tools.find((t) => t.toolCallId === callId && t.status === 'running')
    if (tool) return tool
  }
  return null
}

function parseSubagentsFromResult(result: string): SubagentChild[] {
  // Recover the subagent tree from a persisted <task_result> on reconnect.
  const children: SubagentChild[] = []
  const re = /<subagent\s+([^>]*)>/g
  let m: RegExpExecArray | null
  while ((m = re.exec(result)) !== null) {
    const attrs = m[1]
    const get = (k: string) => {
      const mm = attrs.match(new RegExp(`${k}="([^"]*)"`))
      return mm ? mm[1] : ''
    }
    children.push({
      session: get('session'),
      type: get('type'),
      description: get('description'),
      state: get('state') || 'completed',
    })
  }
  return children
}

function newTurn() {
  closeTurn()
  const turn: TurnItem = { kind: 'turn', thinking: '', text: '', tools: [] }
  state.chatItems.push(turn)
  currentTurnIdx = state.chatItems.length - 1
}

function closeTurn() {
  currentTurnIdx = -1
  currentToolIdx = -1
}

// When the main session ends (especially on cancel), the backend hard-stops
// running subagents. But _run_subagents only emits `subagent_state` after the
// gather completes; a cancel tears down the gather so that loop never runs and
// the terminal event is never sent. Mark still-running children stopped here so
// the sidebar reflects the interruption immediately instead of waiting for the
// next session poll.
function markRunningSubagentsStopped(endType: string) {
  const terminal = endType === 'done' ? 'completed' : 'interrupted'
  const turn = getCurrentTurn()
  if (turn) {
    for (const t of turn.tools) {
      if (t.subagents) {
        for (const c of t.subagents) {
          if (c.state === 'running') c.state = terminal
        }
      }
    }
  }
  for (const s of state.sessions) {
    if (s.parent_session === state.currentSession && s.is_running) {
      s.is_running = false
    }
  }
}

function requestKey(kind: PendingRequest['kind'], session: string, path?: string): string {
  return `${session}:${kind}:${path ?? ''}`
}

function addPendingRequest(req: Omit<PendingRequest, 'key'>) {
  const key = requestKey(req.kind, req.session, req.path)
  if (!state.pendingRequests.some((r) => r.key === key)) {
    state.pendingRequests.push({ ...req, key })
  }
}

function removePendingRequest(req: PendingRequest) {
  state.pendingRequests = state.pendingRequests.filter((r) => r.key !== req.key)
}

// An unanswered request blocks its agent's run, so a session that is no
// longer running can no longer be awaiting approval. Drop requests for the
// current session (its run just ended) and for any session that is not
// running (hard-stopped children on a main-session cancel).
function dropEndedSessionRequests() {
  state.pendingRequests = state.pendingRequests.filter(
    (r) =>
      r.session !== state.currentSession &&
      state.sessions.some((s) => s.id === r.session && s.is_running),
  )
}

function handleSSEEvent(event: SSEEvent) {
  switch (event.type) {
    case 'init': {
      state.chatItems = parseHistory(event.history)
      state.isStreaming = event.is_running
      state.tokenCount = event.token_count
      state.maxTokens = event.max_context_tokens
      state.additionalDirs = event.additional_dirs ?? []
      state.globalDirs = event.global_dirs ?? []
      state.projectDirs = event.project_dirs ?? []
      state.isSubagent = event.is_subagent ?? false
      state.sealed = event.sealed ?? false
      state.subagentType = event.subagent_type ?? null
      state.subagentDescription = event.description ?? ''
      closeTurn()
      break
    }

    case 'user': {
      // A wake-up opens with the synthetic "⏰ 定时唤醒" line; render a
      // run-boundary divider before it so the suspension boundary stays
      // visible (matches parseHistory on reconnect).
      if (event.text.startsWith('⏰')) {
        state.chatItems.push({ kind: 'divider', text: '定时唤醒' })
      }
      state.chatItems.push({
        kind: 'user',
        content: event.text,
        images: event.images,
        userSeq: event.user_seq,
        id: event.id,
      })
      break
    }

    case 'user_edit': {
      const item = state.chatItems.find(
        (it) => it.kind === 'user' && it.id === event.message_id,
      )
      if (item && item.kind === 'user') {
        item.content = event.text
        item.images = event.images ?? undefined
      }
      break
    }

    case 'turn':
      state.isStreaming = true
      // A new turn retires any leftover retry banner from the previous turn
      // (the backend also clears it on success; this is the reconnect-safe
      // fallback).
      state.statusText = null
      newTurn()
      break

    case 'turn_restart':
      // A failed stream attempt is being retried: throw away the partial turn
      // (broken thinking / truncated text / tool-call fragments streamed so
      // far) so the retried attempt's deltas land in a clean bubble.
      if (currentTurnIdx >= 0 && currentTurnIdx < state.chatItems.length) {
        state.chatItems.splice(currentTurnIdx, 1)
      }
      closeTurn()
      newTurn()
      break

    case 'turn_images': {
      // The reply's `/tmp/...` pictures were archived when the turn was
      // committed: point the live view at the archived copies (hash-named, so
      // a picture regenerated later cannot change what this turn shows).
      const turn = getCurrentTurn()
      if (turn) turn.imageRefs = event.image_refs
      break
    }

    case 'compact': {
      // Compaction just finished: close the streamed summary turn and insert
      // the divider so the live view matches the rebuilt history on refresh.
      closeTurn()
      state.chatItems.push({ kind: 'compact' })
      break
    }

    case 'thinking': {
      const turn = getCurrentTurn()
      if (turn) turn.thinking += event.text
      break
    }

    case 'text': {
      const turn = getCurrentTurn()
      if (turn) turn.text += event.text
      break
    }

    case 'tool_stream': {
      const turn = getCurrentTurn()
      if (!turn) break
      const tool = getCurrentTool()
      if (!tool || tool.name !== event.tool_name) {
        const newTool: ToolDisplay = { name: event.tool_name, status: 'streaming', args: '' }
        turn.tools.push(newTool)
        currentToolIdx = turn.tools.length - 1
      }
      const current = getCurrentTool()
      if (current && event.args) {
        current.args = event.args
      }
      if (event.complete) {
        currentToolIdx = -1
      }
      break
    }

    case 'tool_start': {
      const turn = getCurrentTurn()
      if (!turn) break
      const streaming = turn.tools.find(
        (t) => t.name === event.tool && t.status === 'streaming',
      )
      if (streaming) {
        streaming.status = 'running'
        streaming.startArgs = event.args
        streaming.toolCallId = event.tool_call_id
      } else {
        turn.tools.push({ name: event.tool, status: 'running', args: '', startArgs: event.args, toolCallId: event.tool_call_id })
      }
      break
    }

    case 'tool_output': {
      // Live stdout/stderr line from a running bash command. Match by
      // tool_call_id (set on tool_start) and append to liveOutput.
      const turn = getCurrentTurn()
      if (!turn) break
      const tool = turn.tools.find((t) => t.toolCallId === event.tool_call_id)
        ?? turn.tools.find((t) => t.name === 'bash' && t.status === 'running')
      if (tool) {
        tool.liveOutput = (tool.liveOutput ?? '') + event.text + '\n'
      }
      break
    }

    case 'tool_result': {
      // A deferred sleep_until result lands between runs (after the sleeping
      // turn closed); fall back to the tool_call_id scan for those.
      const turn = getCurrentTurn()
      const running =
        turn?.tools.find((t) => t.name === event.tool && t.status === 'running') ??
        findPendingToolByCallId(event.tool_call_id)
      if (running) {
        running.status = 'done'
        running.result = event.result
        // Replace the live streamed output with the truncated final result
        // so the window matches what is persisted in history.
        running.liveOutput = undefined
        if (event.diff) {
          running.diff = event.diff
        }
      }
      break
    }

    case 'fs_changed':
      // A tool that can write finished (own or a subagent's -- the agent
      // forwards it to the parent session): reload the sidebar "Session
      // files" tree and the file manager's open file.
      state.fsRefreshTick++
      break

    case 'usage':
      state.tokenCount = event.token_count
      state.maxTokens = event.max_context_tokens
      break

    case 'status':
      state.statusText = event.text
      break

    case 'permission_request':
      addPendingRequest({
        kind: 'dir',
        session: event.session,
        path: event.path,
        tool: event.tool,
        message: event.message,
      })
      break

    case 'subagents': {
      // Attach the spawned subagent list to the currently running `task` tool.
      const turn = getCurrentTurn()
      if (turn) {
        const taskTool = turn.tools.find((t) => t.name === 'task' && t.status !== 'done')
        if (taskTool) taskTool.subagents = event.children
      }
      break
    }

    case 'subagent_state': {
      // Subagents share the workspace and may have written files.
      state.fsRefreshTick++
      // Update a child's state on the task tool node, and reflect running
      // state in the session list so the sidebar stays in sync.
      const turn = getCurrentTurn()
      if (turn) {
        for (const t of turn.tools) {
          if (t.subagents) {
            const child = t.subagents.find((c) => c.session === event.session)
            if (child) child.state = event.state
          }
        }
      }
      if (event.state !== 'running') {
        const s = state.sessions.find((x) => x.id === event.session)
        if (s) s.is_running = false
        // A finished subagent can no longer be awaiting approval.
        state.pendingRequests = state.pendingRequests.filter(
          (r) => r.session !== event.session,
        )
      }
      break
    }

    case 'subagent_permission_request':
      addPendingRequest({
        kind: 'dir',
        session: event.child_session,
        childType: event.child_type,
        childDescription: event.child_description,
        path: event.path,
        tool: event.tool,
        message: event.message,
      })
      break

    case 'sleep_start': {
      // sleep_until armed: light up the sidebar's blue dot immediately (the
      // sessions poll would catch up within 3s anyway).
      const s = state.sessions.find((x) => x.id === event.session)
      if (s) {
        s.has_sleep = true
        s.sleep_until = event.until
      }
      break
    }

    case 'sleep_end': {
      // The suspension ended (timer wake-up, early user message, or wake
      // from the UI); clear the dot. The sessions poll is the fallback.
      const s = state.sessions.find((x) => x.id === event.session)
      if (s) {
        s.has_sleep = false
        s.sleep_until = null
      }
      break
    }

    case 'done':
    case 'cancelled':
    case 'interrupted':
      state.isStreaming = false
      state.statusText = null
      state.fsRefreshTick++
      if (event.type === 'interrupted' && state.isSubagent) state.sealed = true
      markRunningSubagentsStopped(event.type)
      dropEndedSessionRequests()
      closeTurn()
      break

    case 'error': {
      state.isStreaming = false
      state.fsRefreshTick++
      dropEndedSessionRequests()
      let content = ''
      if (event.status_code) {
        content += `[HTTP ${event.status_code}] `
      }
      if (event.error_type) {
        content += `[${event.error_type}] `
      }
      content += event.text
      state.chatItems.push({ kind: 'error', content })
      closeTurn()
      break
    }
  }

  state.streamTick++
}

function parseHistory(history: HistoryMessage[]): ChatItem[] {
  const items: ChatItem[] = []
  let i = 0
  let userSeq = 0
  // A wake-up boundary renders from the synthetic "⏰" user message; a
  // compact marker renders as the compaction divider. When the two are
  // adjacent (legacy scheduled-session history stores a marker right before
  // each "⏰" fire message) only one divider is drawn.
  let lastWasDivider = false

  while (i < history.length) {
    const msg = history[i]

    // System messages: the initial prompt is invisible; a compact marker
    // renders as a divider line.
    if (msg.role === 'system') {
      if (msg.compact_marker) {
        items.push({ kind: 'compact' })
        lastWasDivider = true
      }
      i++
      continue
    }

    if (msg.role === 'user') {
      // A compact summary is stored as role:user so the API sees it as user
      // content after the marker. It only serves the API context (the streamed
      // assistant summary is the visible record), so it is not rendered here.
      // It must not receive a user_seq, matching _count_user_messages.
      if (msg.compact_summary) {
        i++
        continue
      }
      // A mode-change notice is persisted as role:user for API prefix/cache
      // stability but is not a real user turn, so it is hidden here and does
      // not receive a user_seq (matching _count_user_messages).
      if (msg.is_mode_notification) {
        i++
        continue
      }
      // A wake-up message ("⏰ 定时唤醒") draws a divider before it, unless
      // the preceding marker already drew one.
      if ((msg.content || '').startsWith('⏰')) {
        if (!lastWasDivider) items.push({ kind: 'divider', text: '定时唤醒' })
      }
      lastWasDivider = false
      items.push({
        kind: 'user',
        content: msg.content || '',
        images: msg.images,
        userSeq: userSeq++,
        id: msg.id,
      })
      i++
      continue
    }

    if (msg.role === 'assistant') {
      const turn: TurnItem = {
        kind: 'turn',
        thinking: msg.reasoning_content || '',
        text: msg.content || '',
        tools: [],
        imageRefs: msg.image_refs,
      }

      if (msg.tool_calls && msg.tool_calls.length > 0) {
        for (const tc of msg.tool_calls) {
          let startArgs: Record<string, unknown> | undefined
          try {
            startArgs = JSON.parse(tc.function.arguments)
          } catch {}
          turn.tools.push({
            name: tc.function.name,
            status: 'done',
            args: tc.function.arguments,
            startArgs,
            toolCallId: tc.id,
          })
        }

        i++
        const results: HistoryMessage[] = []
        while (i < history.length && history[i].role === 'tool') {
          results.push(history[i])
          i++
        }
        // Results pair with calls by tool_call_id: execution may reorder
        // calls within a batch (sleep_until always runs last), so result
        // positions need not match the tool_calls array. Index order is the
        // fallback for legacy entries recorded without ids.
        const byId = new Map(
          results.filter((r) => r.tool_call_id).map((r) => [r.tool_call_id as string, r]),
        )
        turn.tools.forEach((tw, k) => {
          const r = (tw.toolCallId ? byId.get(tw.toolCallId) : undefined) ?? results[k]
          if (!r) {
            // A call whose result never arrived (a suspended sleep_until, or
            // a crash leftover) stays pending, matching the live view's
            // running state instead of a result-less done entry.
            tw.status = 'running'
            return
          }
          tw.result = r.content || ''
          if ((r as any).diff) {
            tw.diff = (r as any).diff
          } else if ((r as any).diff_prev) {
            tw.diffPrev = (r as any).diff_prev
            tw.diffCurrent = (r as any).diff_current
          }
          if (tw.name === 'task' && tw.result) {
            tw.subagents = parseSubagentsFromResult(tw.result)
          }
        })

        items.push(turn)
        continue
      }

      items.push(turn)
      i++
      continue
    }

    i++
  }

  return items
}

// ── stream subscription ────────────────────────────────────────────────────
// One SSE subscription tracks the current session. Switching sessions aborts
// the old stream and opens a new one; the init event plus the replayed buffer
// reconstruct state, so closing/reopening a tab or opening a second window
// always shows the live (or in-progress) output.
let streamAbort: AbortController | null = null
let streamSession: string | null = null
// Every connectStream() bumps this generation. runStream captures the
// generation it was started with and exits as soon as it is stale -- so a
// repeated click on the same session cannot leave the old runStream alive to
// open a second, orphaned SSE connection (which would eat a browser
// per-host connection and, across tabs, exhaust the pool).
let streamGen = 0
// Set by the tab-hidden listener: an abort caused by hiding (not by a session
// switch) must make runStream wait for the tab to become visible again
// instead of exiting.
let hiddenAbort = false

async function connectStream(name: string) {
  if (streamAbort) streamAbort.abort()
  streamSession = name
  streamGen++
  void runStream(name, streamGen)
}

function disconnectStream() {
  streamSession = null
  streamGen++
  if (streamAbort) streamAbort.abort()
  streamAbort = null
}

// 后台 tab 不占用 SSE 连接。切到后台时断开流、释放连接；切回前台立即
// 重连，init + 回放本来就会重建完整状态，不丢内容。多开时同一 session
// 的同 URL 并发 GET 会在 Firefox 缓存层被 single-flight 合并（见
// api.ts 的随机 query 参数），少一个挂着的连接就少一分被合并等待的风险。
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'hidden' && streamAbort) {
    hiddenAbort = true
    streamAbort.abort()
  }
})

// Resolve on the next visibility change; the caller re-checks the state.
function waitNextVisibilityChange(): Promise<void> {
  return new Promise((resolve) => {
    const onVis = () => {
      document.removeEventListener('visibilitychange', onVis)
      resolve()
    }
    document.addEventListener('visibilitychange', onVis)
  })
}

async function runStream(name: string, gen: number) {
  while (streamSession === name && streamGen === gen) {
    // Hidden tab: no live stream. Wait until the tab is visible again (the
    // abort listener above dropped the old connection when hiding).
    if (document.visibilityState === 'hidden') {
      hiddenAbort = false
      await waitNextVisibilityChange()
      continue
    }
    hiddenAbort = false
    const ac = new AbortController()
    streamAbort = ac
    try {
      const stream = api.subscribeStream(name, ac.signal)
      for await (const event of stream) {
        if (streamSession !== name || streamGen !== gen) break
        try {
          handleSSEEvent(event)
        } catch (err) {
          console.error('handleSSEEvent threw for', event.type, err)
        }
      }
      if (streamSession !== name || streamGen !== gen) return
    } catch (e) {
      if (streamSession !== name || streamGen !== gen) return
      if (ac.signal.aborted) {
        // Aborted because the tab went hidden: wait for it to become visible
        // again. Any other abort (session switch / disconnect) has already
        // bumped the generation, so the check above returned.
        if (!hiddenAbort) return
        continue
      }
      // Network error - retry after a short backoff.
      console.error('stream error:', e instanceof Error ? e.message : String(e))
    }
    if (streamSession !== name || streamGen !== gen) return
    // Background tabs throttle setTimeout to ~1/min, which would delay the
    // reconnect for a long time; wake up early when the tab becomes visible
    // again so the stream reconnects immediately on return to the tab.
    await new Promise<void>((resolve) => {
      const timer = setTimeout(() => {
        document.removeEventListener('visibilitychange', onVis)
        resolve()
      }, 1000)
      const onVis = () => {
        if (document.visibilityState === 'visible') {
          clearTimeout(timer)
          document.removeEventListener('visibilitychange', onVis)
          resolve()
        }
      }
      document.addEventListener('visibilitychange', onVis)
    })
  }
}

// ── session list polling ────────────────────────────────────────────────────
// The SSE stream is per-session, so it carries nothing about *other* sessions.
// The sidebar lists every session, so it is refreshed on a short poll: cheap
// (the endpoint just reads session.json files) and enough to make new/deleted
// sessions and running state appear across multiple browsers.
const POLL_MS_FOREGROUND = 3000
// Background tabs slow down instead of stopping: the dynamic favicon must
// keep mirroring run/sleep state while the tab itself is hidden -- which is
// exactly where the favicon matters. A 30s poll is negligible traffic.
const POLL_MS_BACKGROUND = 30000

let sessionPollTimer: ReturnType<typeof setInterval> | null = null
let sessionPollIntervalMs = POLL_MS_FOREGROUND

function stopSessionPolling() {
  if (sessionPollTimer !== null) {
    clearInterval(sessionPollTimer)
    sessionPollTimer = null
  }
}

document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'hidden') {
    ensureSessionPolling(POLL_MS_BACKGROUND)
  } else if (state.sessions.length > 0) {
    // Back in the foreground: restore the fast pace and refresh right away.
    ensureSessionPolling(POLL_MS_FOREGROUND)
    void loadSessionsRefresher()
  }
})

async function loadSessionsRefresher() {
  try {
    const [list, projects] = await Promise.all([api.getSessions(), api.getProjects()])
    state.sessions = list
    state.projects = projects
  } catch {
    // transient error; the next tick retries
  }
}

function ensureSessionPolling(intervalMs: number = POLL_MS_FOREGROUND) {
  if (sessionPollTimer !== null) {
    if (sessionPollIntervalMs === intervalMs) return
    stopSessionPolling()
  }
  sessionPollIntervalMs = intervalMs
  sessionPollTimer = setInterval(async () => {
    await loadSessionsRefresher()
    // Unresolved requests block their agent's run; a session that stopped
    // running (e.g. cancelled from another tab) can no longer be awaiting
    // approval, so prune those entries.
    const running = new Set(state.sessions.filter((s) => s.is_running).map((s) => s.id))
    state.pendingRequests = state.pendingRequests.filter((r) => running.has(r.session))
  }, intervalMs)
}

// ── Work Items (WBS) ────────────────────────────────────────────────────────
// The panel is a window onto scheduler-owned state (the agent writes in the
// backend too), so it polls: a cheap /state call every few seconds, and a full
// reload only when the store version changed - i.e. an item or a note was
// written, by this tab, another one, or a worker session.
const WBS_POLL_MS = 3000

let wbsPollTimer: ReturnType<typeof setInterval> | null = null

async function fetchWbsState(since?: number): Promise<WbsState> {
  const s = await api.getWbsState(since)
  state.wbs.state = s
  state.wbs.version = s.version
  state.wbs.enabled = s.scheduler_enabled
  state.wbs.dbHealth = s.db_health
  return s
}

// One round trip for the whole panel: tree list, to-do buckets and projects,
// plus the scheduler state they belong to.
async function fetchWbsAll(): Promise<void> {
  state.wbs.loading = true
  try {
    const [wbsState, items, todo, projects] = await Promise.all([
      api.getWbsState(state.wbs.version >= 0 ? state.wbs.version : undefined),
      api.getWbsItems(),
      api.getWbsTodo(),
      api.getWbsProjects(),
    ])
    state.wbs.state = wbsState
    state.wbs.version = wbsState.version
    state.wbs.enabled = wbsState.scheduler_enabled
    state.wbs.dbHealth = wbsState.db_health
    state.wbs.items = items
    state.wbs.todo = todo
    state.wbs.projects = projects
    state.wbs.error = ''
  } catch (e) {
    state.wbs.error = e instanceof Error ? e.message : String(e)
  } finally {
    state.wbs.loading = false
    state.wbsTick++
  }
}

async function wbsPollOnce(): Promise<void> {
  const before = state.wbs.version
  try {
    const s = await fetchWbsState(before)
    if (s.version !== before) await fetchWbsAll()
  } catch {
    // transient error; the next tick retries
  }
}

function ensureWbsPolling() {
  if (wbsPollTimer !== null) return
  void wbsPollOnce()
  wbsPollTimer = setInterval(() => void wbsPollOnce(), WBS_POLL_MS)
}

function stopWbsPolling() {
  if (wbsPollTimer !== null) {
    clearInterval(wbsPollTimer)
    wbsPollTimer = null
  }
}

async function loadWbsItem(wi: number): Promise<WbsItem> {
  const item = await api.getWbsItem(wi)
  state.wbsSelected = wi
  return item
}

/** Leave the chat, switch to the Work Items panel and show this WI's detail. */
function openWbsItem(wi: number) {
  state.wbsFocusWi = wi
  state.view = 'wbs'
}

/** Picker search over the whole tree, matched and capped on the server. */
function searchWbsItems(q: string, excludeSubtree?: number): Promise<WbsPickItem[]> {
  return api.searchWbsItems(q, { exclude_subtree: excludeSubtree })
}

async function setWbsScheduler(enabled: boolean): Promise<void> {
  await api.setWbsScheduler(enabled)
  state.wbs.enabled = enabled
  await fetchWbsAll()
}

// Mutations go through here so every one of them ends with a reload: the
// backend renumbers/rewrites neighbours, so a local patch would be wrong.
// A dry run changed nothing, so it skips the reload.
async function wbsWrite<T>(fn: () => Promise<T>): Promise<T> {
  const res = await fn()
  const dryRun = !!res && typeof res === 'object' && (res as { dry_run?: boolean }).dry_run
  if (!dryRun) await fetchWbsAll()
  return res
}

const wbsMutations = {
  createWbsItems: (body: api.WbsItemsBody) => wbsWrite(() => api.createWbsItems(body)),
  createWbsTree: (body: api.WbsItemsBody) => wbsWrite(() => api.createWbsTree(body)),
  createWbsChildren: (wi: number, body: api.WbsItemsBody) =>
    wbsWrite(() => api.createWbsChildren(wi, body)),
  saveWbsChildren: (wi: number, body: api.WbsItemsBody) =>
    wbsWrite(() => api.saveWbsChildren(wi, body)),
  patchWbsItem: (wi: number, body: api.WbsUpdateBody) => wbsWrite(() => api.patchWbsItem(wi, body)),
  moveWbsItem: (wi: number, body: Parameters<typeof api.moveWbsItem>[1]) =>
    wbsWrite(() => api.moveWbsItem(wi, body)),
  closeWbsItem: (wi: number, notes?: string) => wbsWrite(() => api.closeWbsItem(wi, notes)),
  cancelWbsItem: (wi: number, notes?: string) => wbsWrite(() => api.cancelWbsItem(wi, notes)),
  reviewWbsItem: (wi: number, passed: boolean, notes?: string) =>
    wbsWrite(() => api.reviewWbsItem(wi, passed, notes)),
  retryWbsItem: (wi: number) => wbsWrite(() => api.retryWbsItem(wi)),
  commentWbsItem: (wi: number, text: string) => wbsWrite(() => api.commentWbsItem(wi, text)),
  deleteWbsItem: (wi: number) => wbsWrite(() => api.deleteWbsItem(wi)),
}

export function useStore() {
  async function loadSessions() {
    const [list, projects, models] = await Promise.all([api.getSessions(), api.getProjects(), api.getModels()])
    state.sessions = list
    state.projects = projects
    state.models = models
    ensureSessionPolling()
  }

  async function loadWbsState() {
    await fetchWbsState()
    state.wbsTick++
  }

  async function loadWbs() {
    await fetchWbsAll()
  }

  async function loadWbsProjects() {
    state.wbs.projects = await api.getWbsProjects()
    state.wbsTick++
  }

  async function selectSession(id: string) {
    state.currentSession = id
    // Picking a session always means looking at it: leave the file manager or
    // the WBS panel.
    state.view = 'chat'
    closeTurn()
    state.chatItems = []
    state.statusText = null
    state.isStreaming = false
    state.isSubagent = false
    state.sealed = false
    state.subagentType = null
    state.subagentDescription = ''
    await loadSessions()
    connectStream(id)
  }

  async function createSession(name: string, workingDir: string | null, projectId?: string, mode: 'normal' | 'chat' = 'normal') {
    const actualId = await api.createSession(name, workingDir, projectId, mode)
    state.currentSession = actualId
    closeTurn()
    state.chatItems = []
    state.tokenCount = 0
    state.statusText = null
    state.additionalDirs = []
    state.globalDirs = []
    state.projectDirs = []
    state.isStreaming = false
    await loadSessions()
    connectStream(actualId)
  }

  async function createProject(name: string, workingDir: string) {
    await api.createProject(name, workingDir)
    await loadSessions()
  }

  async function deleteProject(id: string) {
    await api.deleteProject(id)
    await loadSessions()
  }

  // Refresh the viewed session's directory grants after something that can
  // change them without a stream reconnect (project config edits, moving the
  // session into another project).
  async function refreshCurrentDirs() {
    if (!state.currentSession) return
    try {
      const info = await api.getSessionInfo(state.currentSession)
      state.additionalDirs = info.additional_dirs ?? []
      state.globalDirs = info.global_dirs ?? []
      state.projectDirs = info.project_dirs ?? []
    } catch {
      // Session vanished (deleted elsewhere); the next poll clears it.
    }
  }

  async function updateProject(
    id: string,
    patch: { name?: string; working_dir?: string; additional_dirs?: string[] },
  ) {
    const updated = await api.updateProject(id, patch)
    const p = state.projects.find((x) => x.id === id)
    if (p) Object.assign(p, updated)
    const cur = state.sessions.find((x) => x.id === state.currentSession)
    if (cur?.project_id === id) await refreshCurrentDirs()
  }

  async function setSessionProject(projectId: string | null) {
    if (!state.currentSession) return
    await api.setSessionProject(state.currentSession, projectId)
    const s = state.sessions.find((x) => x.id === state.currentSession)
    if (s) {
      if (projectId) s.project_id = projectId
      else delete s.project_id
    }
    await refreshCurrentDirs()
  }

  // Drop everything the chat view holds for the session that was showing: the
  // session behind `state.currentSession` is gone.
  function clearCurrentSession() {
    disconnectStream()
    state.currentSession = null
    state.chatItems = []
    state.tokenCount = 0
    state.maxTokens = 0
    state.statusText = null
    state.additionalDirs = []
    state.globalDirs = []
    state.projectDirs = []
    state.isStreaming = false
    closeTurn()
  }

  async function deleteSession(id: string) {
    await api.deleteSession(id)
    if (state.currentSession === id) clearCurrentSession()
    await loadSessions()
  }

  // Bulk-delete old sessions; returns the backend report so the clean-up
  // dialog can tell the user how many sessions went away.
  async function cleanupSessions(amount: number, unit: 'day' | 'month') {
    const res = await api.cleanupSessions(amount, unit)
    if (state.currentSession && res.removed.includes(state.currentSession)) clearCurrentSession()
    await loadSessions()
    return res
  }

  async function sendMessage(message: string, images: api.ImageAttachment[] = []) {
    if (!state.currentSession) return
    // The user message is rendered from the "user" stream event (emitted by
    // the agent on start/steer), not pushed here, so reconnects stay
    // consistent with server-side history.
    try {
      await api.sendMessage(state.currentSession, message, images)
    } catch (e) {
      state.chatItems.push({
        kind: 'error',
        content: `Failed to send: ${e instanceof Error ? e.message : String(e)}`,
      })
      state.streamTick++
    }
  }

  async function stopAgent() {
    if (!state.currentSession) return
    await api.cancelSession(state.currentSession)
  }

  async function selectModel(modelName: string) {
    if (!state.currentSession) return
    await api.setSessionModel(state.currentSession, modelName)
    const s = state.sessions.find((x) => x.id === state.currentSession)
    if (s) s.model = modelName
    // enableVl derives from the session's model × the models list, so the
    // upload button follows the switch automatically.
  }

  async function setUseBwrap(enabled: boolean) {
    if (!state.currentSession) return
    await api.setUseBwrap(state.currentSession, enabled)
    const s = state.sessions.find((x) => x.id === state.currentSession)
    if (s) s.use_bwrap = enabled
  }

  // Export the current session as a web page archive: <folder>/index.html plus
  // source/style.css and source/images/*. Only the conversation is exported --
  // the session's working files, tmp dir and log stay out of the archive.
  async function exportSessionHtml() {
    const id = state.currentSession
    if (!id) return
    const s = state.sessions.find((x) => x.id === id)
    const name = s?.name || state.subagentDescription || id
    const { html, images, replyImages } = buildExportHtml(state.chatItems, {
      name,
      session: id,
      workingDir: s?.working_dir ?? '',
      model: s?.model ?? '',
      exportedAt: new Date(),
    })
    const folder = exportFolderName(name, id)
    const encoder = new TextEncoder()
    const entries: ZipEntry[] = [
      { name: `${folder}/index.html`, data: encoder.encode(html) },
      { name: `${folder}/source/style.css`, data: encoder.encode(EXPORT_CSS) },
    ]
    for (const filename of images) {
      const res = await api.getImage(id, filename)
      if (!res.ok) continue
      entries.push({
        name: `${folder}/source/images/${filename}`,
        data: new Uint8Array(await res.arrayBuffer()),
      })
    }
    // Pictures a reply showed from inside the session (its /tmp or workspace):
    // fetched from the same endpoint that served them in the chat view.
    for (const img of replyImages) {
      const res = await api.getSessionImage(id, img.path)
      if (!res.ok) continue
      entries.push({
        name: `${folder}/source/images/${img.name}`,
        data: new Uint8Array(await res.arrayBuffer()),
      })
    }
    const zip = await createZip(entries)
    const url = URL.createObjectURL(new Blob([zip as BlobPart], { type: 'application/zip' }))
    try {
      const link = document.createElement('a')
      link.href = url
      link.download = `${folder}.zip`
      document.body.appendChild(link)
      link.click()
      link.remove()
    } finally {
      // Revoking right away can cancel the download in some browsers.
      setTimeout(() => URL.revokeObjectURL(url), 10_000)
    }
  }

  async function addDir(path: string) {
    if (!state.currentSession) return
    state.additionalDirs = await api.addDir(state.currentSession, path)
  }

  async function removeDir(path: string) {
    if (!state.currentSession) return
    state.additionalDirs = await api.removeDir(state.currentSession, path)
  }

  async function renameSession(name: string) {
    if (!state.currentSession) return
    await api.renameSession(state.currentSession, name)
    const s = state.sessions.find((x) => x.id === state.currentSession)
    if (s) s.name = name
  }

  async function approveRequest(req: PendingRequest) {
    // Remove the entry first so the banner/list update immediately; the API
    // call unblocks the waiting agent.
    removePendingRequest(req)
    if (!req.path) return
    if (req.session === state.currentSession) {
      state.additionalDirs = await api.addDir(req.session, req.path)
    } else {
      // Approved for a session we are not viewing (e.g. a subagent while
      // browsing the main session): refresh its dirs in the polled list so
      // the sidebar Allowed directories updates right away.
      const dirs = await api.addDir(req.session, req.path)
      const s = state.sessions.find((x) => x.id === req.session)
      if (s) s.additional_dirs = dirs
    }
    await api.resolvePermission(req.session, true)
  }

  async function rejectRequest(req: PendingRequest) {
    removePendingRequest(req)
    await api.resolvePermission(req.session, false)
  }

  async function interruptSubagent(name: string) {
    await api.interruptSession(name)
  }

  async function revert(
    messageId: string,
    message: string,
    opts: { keepImages?: string[]; newImages?: api.ImageAttachment[] } = {},
  ) {
    if (!state.currentSession) return
    try {
      const res = await api.revert(state.currentSession, messageId, message, opts)
      if (res.status === 'rerun') {
        // Reconnect so init rebuilds chatItems from the truncated history and
        // the replayed buffer carries the new user message + fresh run.
        connectStream(state.currentSession)
      }
      // 'queued': the user_edit event updates the message in place; no reconnect.
    } catch (e) {
      state.chatItems.push({
        kind: 'error',
        content: `Failed to revert: ${e instanceof Error ? e.message : String(e)}`,
      })
      state.streamTick++
    }
  }

  async function fork(
    messageId: string,
    message: string,
    opts: { keepImages?: string[]; newImages?: api.ImageAttachment[] } = {},
  ) {
    if (!state.currentSession) return
    try {
      const res = await api.forkSession(state.currentSession, messageId, message, opts)
      // Switch to the new session: it already carries the forked run, and
      // selectSession rebuilds the session list so the fork shows up.
      await selectSession(res.id)
    } catch (e) {
      state.chatItems.push({
        kind: 'error',
        content: `Failed to fork: ${e instanceof Error ? e.message : String(e)}`,
      })
      state.streamTick++
    }
  }

  return {
    state,
    enableVl,
    loadSessions,
    selectSession,
    createSession,
    createProject,
    deleteProject,
    updateProject,
    setSessionProject,
    deleteSession,
    cleanupSessions,
    sendMessage,
    stopAgent,
    selectModel,
    setUseBwrap,
    exportSessionHtml,
    addDir,
    removeDir,
    renameSession,
    approveRequest,
    rejectRequest,
    interruptSubagent,
    revert,
    fork,
    loadWbsState,
    loadWbs,
    loadWbsItem,
    openWbsItem,
    searchWbsItems,
    loadWbsProjects,
    setWbsScheduler,
    ensureWbsPolling,
    stopWbsPolling,
    ...wbsMutations,
  }
}
