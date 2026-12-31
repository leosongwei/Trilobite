export interface ImageMeta {
  filename: string
  mime_type: string
  original_name: string
  date?: string
}

// A predefined model definition from the backend config's ``models`` list
// (frontend shape; the api_key never leaves the server).
export interface ModelOption {
  name: string
  model: string
  api_url: string
  enable_vl: boolean
  max_context: number
  max_tokens: number
  compaction_trigger_ratio: number
}

// A session-grouping folder. Projects are lightweight: they only record a
// name and a working directory (the default for sessions created from the
// project); member sessions keep their own working_dir and reference the
// project by id.
export interface Project {
  id: string
  name: string
  working_dir: string
  /** Secondary directories: extra allowed directories granted to member sessions. */
  additional_dirs: string[]
  created_at?: number
}

// A pending approval request: a directory grant (main session or subagent).
// Multiple requests can be pending at once (main session + several
// subagents), so they live in a list keyed by requesting session instead of
// a single banner slot.
export type PendingRequestKind = 'dir'

export interface PendingRequest {
  /** Unique dedupe key: `${session}:${kind}:${path ?? ''}`. */
  key: string
  kind: PendingRequestKind
  /** Session that made the request (main session id or subagent session id). */
  session: string
  /** Subagent display info, set for subagent directory requests. */
  childType?: string
  childDescription?: string
  path?: string
  tool?: string
  message?: string
}

export type SSEEvent =
  | { type: 'init'; history: HistoryMessage[]; is_running: boolean; token_count: number; max_context_tokens: number; additional_dirs: string[]; global_dirs?: string[]; project_dirs?: string[]; is_subagent?: boolean; kind?: string; sealed?: boolean; subagent_type?: string | null; description?: string; enable_vl?: boolean }
  | { type: 'user'; id: string; text: string; user_seq: number; images?: ImageMeta[] }
  | { type: 'user_edit'; message_id: string; text: string; images?: ImageMeta[] | null }
  | { type: 'turn' }
  | { type: 'turn_restart' }
  | { type: 'turn_images'; image_refs: Record<string, string> }
  | { type: 'compact' }
  | { type: 'thinking'; text: string }
  | { type: 'text'; text: string }
  | { type: 'tool_stream'; tool_name: string; args: string; complete: boolean }
  | { type: 'tool_start'; tool: string; args: Record<string, unknown>; tool_call_id?: string }
  | { type: 'tool_output'; tool_call_id: string; stream: 'stdout' | 'stderr'; text: string }
  | { type: 'tool_result'; tool: string; result: string; tool_call_id?: string; diff?: DiffRow[]; diff_prev?: string; diff_current?: string }
  // A tool that can write finished: the workspace may have changed. Emitted by
  // the agent (and forwarded to the parent session for subagents) so the file
  // tree and file manager reload.
  | { type: 'fs_changed'; session: string; tool: string }
  | { type: 'usage'; token_count: number; max_context_tokens: number }
  | { type: 'status'; text: string }
  | { type: 'permission_request'; session: string; path: string; tool: string; message: string }
  | { type: 'subagents'; parent: string; children: SubagentChild[] }
  | { type: 'subagent_state'; session: string; state: string }
  | { type: 'subagent_permission_request'; child_session: string; child_type: string; child_description: string; path: string; tool: string; message: string }
  | { type: 'sleep_start'; session: string; until: number }
  | { type: 'sleep_end'; session: string }
  | { type: 'done' }
  | { type: 'cancelled' }
  | { type: 'interrupted' }
  | { type: 'error'; text: string; status_code?: number; error_type?: string; error_code?: string }

export interface ToolCall {
  id: string
  type: 'function'
  function: {
    name: string
    arguments: string
  }
}

export interface HistoryMessage {
  /** Message id (v3 history); used by revert to address a specific user message. */
  id?: string
  role: 'user' | 'assistant' | 'tool' | 'system'
  content?: string
  images?: ImageMeta[]
  reasoning_content?: string
  tool_calls?: ToolCall[]
  /** Archived copies of the pictures the reply points at: `/tmp/x.png` -> `<hash>.ext`. */
  image_refs?: Record<string, string>
  tool_call_id?: string
  compact_marker?: boolean
  compact_summary?: boolean
  is_compact_prompt?: boolean
  is_mode_notification?: boolean
}

export interface Session {
  id: string
  name: string
  working_dir: string
  is_running: boolean
  history_length: number
  parent_session?: string
  subagent_type?: string
  kind?: string
  description?: string
  sealed?: boolean
  additional_dirs?: string[]
  /** The session's chosen model (display name from the config's models list). */
  model?: string
  /** Whether the session's disk access runs under the bubblewrap sandbox. */
  use_bwrap?: boolean
  /** Project (sidebar grouping) this main session belongs to. */
  project_id?: string
  created_at?: number
  updated_at?: number
  /** Session mode: 'normal' (default) or 'chat'. */
  mode?: 'normal' | 'chat'
  // Whether the session is suspended via sleep_until (the sidebar shows a
  // blue dot and sorts such sessions to the top). sleep_until is the armed
  // target (epoch seconds) for the banner/tooltip; both are refreshed by the
  // sessions poll and kept live by the sleep_start/sleep_end SSE events.
  has_sleep?: boolean
  sleep_until?: number | null
  // Work Items (WBS) link: an auto-created worker session carries the role and
  // lane it serves, the work item whose lane session it is, and the item it is
  // currently working on. Absent for ordinary user sessions.
  wbs_role?: string | null
  wbs_lane?: string | null
  wbs_owner_wi?: number | null
  wbs_current_wi?: number | null
  // Title path of the current WI (ancestor names joined with '.', root-only
  // for a top-level item); shown next to the number in the WI banner.
  wbs_current_wi_title?: string | null
}

export interface SessionInfo {
  name: string
  working_dir: string
  is_running: boolean
  token_count: number
  max_context_tokens: number
  additional_dirs: string[]
  global_dirs?: string[]
  project_dirs?: string[]
}

export type ToolStatus = 'streaming' | 'running' | 'done'

export interface SubagentChild {
  session: string
  type: string
  description: string
  state: string
}

export interface DiffRow {
  type: 'equal' | 'added' | 'removed'
  /** 1-based line number in the original file (null for added lines). */
  old: number | null
  /** 1-based line number in the resulting file (null for removed lines). */
  new: number | null
  text: string
}

export interface ToolDisplay {
  name: string
  status: ToolStatus
  args: string
  startArgs?: Record<string, unknown>
  toolCallId?: string
  result?: string
  liveOutput?: string
  diff?: DiffRow[]
  /** @deprecated legacy string fragments from older sessions; used as fallback. */
  diffPrev?: string
  diffCurrent?: string
  subagents?: SubagentChild[]
}

export interface UserItem {
  kind: 'user'
  content: string
  images?: ImageMeta[]
  userSeq?: number
  /** Message id (v3 history); present when the backend sent it. */
  id?: string
}

export interface TurnItem {
  kind: 'turn'
  thinking: string
  text: string
  tools: ToolDisplay[]
  /** Archived copies of the pictures the reply points at: `/tmp/x.png` -> `<hash>.ext`. */
  imageRefs?: Record<string, string>
}

export interface ErrorItem {
  kind: 'error'
  content: string
}

export interface CompactItem {
  kind: 'compact'
}

/** Run boundary inside a scheduled agent's session (a cron fire divider). */
export interface DividerItem {
  kind: 'divider'
  text: string
}

export type ChatItem = UserItem | TurnItem | ErrorItem | CompactItem | DividerItem

// ── Work Items (WBS task tree) ──────────────────────────────────────────────
// A task tree owned by the backend scheduler: work items (WI) are ordered,
// nested tasks; a role/lane pair decides which auto-created session runs one.

export interface WbsSessionRef {
  role: string
  lane: string
  session_id: string
  state: string
  current_wi: number | null
}

/** The session behind a WI: its directory exists, is gone, or never existed. */
export interface WbsSessionLink {
  state: 'created' | 'removed' | 'none'
  session_id: string | null
}

/** An image attached to a WI description (stored in the server's `wi_files`). */
export interface WbsImage {
  /** Hashed file name inside `wi_files`, e.g. `ab12cd34ef.png`. */
  filename: string
  /** Display label shown next to the thumbnail (defaults to `image N`). */
  name: string
}

export interface WbsItem {
  wi_number: number
  display: string
  parent_wi: number | null
  /** Only children of a WI are ordered; top-level WIs carry no sequence. */
  sequence_num: number | null
  name: string
  /** Ancestor titles joined with ` . `, ending in `name` (todo rows only). */
  title_path?: string
  description: string
  role: string | null
  lane: string | null
  lane_effective: string | null
  status: 'ASN' | 'WRK' | 'CLS' | 'CAN'
  is_atomic: boolean
  is_review_wi: boolean
  review_result: 'passed' | 'rejected' | null
  project_id: string | null
  project_name: string | null
  iteration: number
  iteration_of: number | null
  attention: string | null
  attempts: number
  last_error: string | null
  create_time: number | null
  start_time: number | null
  complete_time: number | null
  updated_at: number | null
  sessions: WbsSessionRef[]
  session?: WbsSessionLink
  parallel_peers: number[]
  /** WIs that must be closed before this one may run (a DAG over the tree). */
  depends_on?: number[]
  /** Images attached to the description, in insertion order. */
  images?: WbsImage[]
  /** Prerequisites that are not finished yet (from the readiness pass). */
  pending_deps?: number[]
  deps_ok?: boolean
  ready: boolean
  // Detail endpoint only: subtree, comments and ancestor chain.
  children?: WbsItem[]
  notes?: WbsNote[]
  lineage?: WbsItem[]
}

/** A search hit: just the fields a picker row shows. */
export interface WbsPickItem {
  wi_number: number
  display: string
  parent_wi: number | null
  name: string
  role: string | null
  lane: string | null
  lane_effective: string | null
  status: WbsItem['status']
  review_result: WbsItem['review_result']
  attention: string | null
  is_atomic: boolean
  project_id: string | null
  project_name: string | null
}

export interface WbsNote {
  id: number
  wi_number: number
  author: string
  kind: string
  text: string
  created_at: number
}

export interface WbsTodo {
  need_you: WbsItem[]
  running: WbsItem[]
  queued: WbsItem[]
  issues: WbsItem[]
}

export interface WbsState {
  version: number
  scheduler_enabled: boolean
  db_health: { status: string; detail: string; at: number }
  todo_count: number
  running_count: number
  attention_count: number
  auto_sessions: { running: number; limit: number; queued: number }
}

export interface WbsProject {
  id: string
  name: string
  working_dir: string
  wi_count: number
  exists: boolean
}

export interface WbsEvent {
  id: number
  wi_number: number | null
  session_id: string | null
  type: string
  payload: string | null
  created_at: number
}

/** Result of a create/update/move call (a dry run reports the plan instead). */
export interface WbsWriteResult {
  created?: number[]
  root_wi?: number
  renumbered?: boolean
  dry_run?: boolean
  planned?: unknown[]
  renumber?: unknown[]
}
