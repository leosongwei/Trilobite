import type {
  Session,
  SessionInfo,
  HistoryMessage,
  SSEEvent,
  DiffRow,
  Project,
  ModelOption,
  WbsState,
  WbsItem,
  WbsImage,
  WbsPickItem,
  WbsTodo,
  WbsEvent,
  WbsProject,
  WbsWriteResult,
} from './types'

export interface ImageAttachment {
  mime_type: string
  data_url: string
  original_name: string
}

function encode(id: string): string {
  return encodeURIComponent(id)
}

// All API calls go through authFetch: when the server rejects with 401 (e.g.
// after a server restart invalidated the cookie), the app is told to show the
// access-key dialog again.
export function authFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  return fetch(input, init).then((res) => {
    if (res.status === 401 && !String(input).startsWith('/api/auth/')) {
      window.dispatchEvent(new Event('trilobite:unauthorized'))
    }
    return res
  })
}

export async function getAuthStatus(): Promise<{ authenticated: boolean }> {
  const res = await authFetch('/api/auth/status')
  return res.json()
}

export async function login(key: string): Promise<void> {
  const res = await authFetch('/api/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ key }),
  })
  if (!res.ok) throw new Error('Invalid key')
}

export async function getCwd(): Promise<string> {
  const res = await authFetch('/api/cwd')
  const data = await res.json()
  return data.cwd
}

export async function getVersion(): Promise<string> {
  const res = await authFetch('/api/version')
  const data = await res.json()
  return data.version
}

export async function getModels(): Promise<ModelOption[]> {
  const res = await authFetch('/api/models')
  return res.json()
}

export async function setSessionModel(id: string, model: string): Promise<void> {
  await authFetch(`/api/sessions/${encode(id)}/model`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ model }),
  })
}

export async function setUseBwrap(id: string, enabled: boolean): Promise<void> {
  await authFetch(`/api/sessions/${encode(id)}/bwrap`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ enabled }),
  })
}

export async function getSessions(): Promise<Session[]> {
  const res = await authFetch('/api/sessions')
  return res.json()
}

export async function createSession(
  name: string,
  workingDir: string | null,
  projectId?: string,
  mode: 'normal' | 'chat' = 'normal',
): Promise<string> {
  const res = await authFetch('/api/sessions', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name, working_dir: workingDir, project_id: projectId ?? null, mode }),
  })
  if (!res.ok) {
    const err = await res.json()
    throw new Error(err.detail || 'Failed to create session')
  }
  const data = await res.json()
  return data.id
}

// ── projects (session grouping folders) ─────────────────────────────────────

export async function getProjects(): Promise<Project[]> {
  const res = await authFetch('/api/projects')
  return res.json()
}

export async function createProject(
  name: string,
  workingDir: string,
): Promise<{ id: string }> {
  const res = await authFetch('/api/projects', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name, working_dir: workingDir }),
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Failed to create project')
  }
  return res.json()
}

export async function deleteProject(id: string): Promise<void> {
  await authFetch(`/api/projects/${encode(id)}`, { method: 'DELETE' })
}

export async function updateProject(
  id: string,
  patch: { name?: string; working_dir?: string; additional_dirs?: string[] },
): Promise<Project> {
  const res = await authFetch(`/api/projects/${encode(id)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Failed to update project')
  }
  const data = await res.json()
  return data.project
}

export async function setSessionProject(id: string, projectId: string | null): Promise<void> {
  await authFetch(`/api/sessions/${encode(id)}/project`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ project_id: projectId }),
  })
}

export async function renameSession(id: string, name: string): Promise<void> {
  await authFetch(`/api/sessions/${encode(id)}/rename`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name }),
  })
}

export async function deleteSession(id: string): Promise<void> {
  await authFetch(`/api/sessions/${encode(id)}`, { method: 'DELETE' })
}

export interface SessionsDiskUsage {
  /** Total bytes under the sessions directory. */
  bytes: number
}

export interface SessionCleanupResult {
  status: string
  /** Ids of every session removed (subagent children cascaded along). */
  removed: string[]
  /** Sessions old enough but kept: running, sleeping, or an open WBS WI. */
  skipped: number
}

export async function getSessionsDiskUsage(): Promise<SessionsDiskUsage> {
  const res = await authFetch('/api/sessions/disk-usage')
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Failed to compute disk usage')
  }
  return res.json()
}

export async function cleanupSessions(
  amount: number,
  unit: 'day' | 'month',
): Promise<SessionCleanupResult> {
  const res = await authFetch('/api/sessions/cleanup', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ amount, unit }),
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Failed to clean sessions')
  }
  return res.json()
}

export async function sendMessage(
  id: string,
  message: string,
  images: ImageAttachment[] = [],
): Promise<{ status: string }> {
  const res = await authFetch(`/api/sessions/${encode(id)}/message`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ message, images: images.length ? images : undefined }),
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Failed to send message')
  }
  return res.json()
}

export async function revert(
  id: string,
  messageId: string,
  message: string,
  opts: { keepImages?: string[]; newImages?: ImageAttachment[] } = {},
): Promise<{ status: string }> {
  const res = await authFetch(`/api/sessions/${encode(id)}/revert`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      message_id: messageId,
      message,
      // Filenames (from the edited message's own attachments) to keep; images
      // not listed are dropped by the edit. New uploads reuse the send shape.
      keep_images: opts.keepImages ?? [],
      images: opts.newImages?.length ? opts.newImages : undefined,
    }),
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Failed to revert')
  }
  return res.json()
}

// Fork a new session off this one at a user message: the new session copies
// the history before that message and starts a run with the (possibly edited)
// text; the source session is untouched.
export async function forkSession(
  id: string,
  messageId: string,
  message: string,
  opts: { keepImages?: string[]; newImages?: ImageAttachment[] } = {},
): Promise<{ id: string; name: string }> {
  const res = await authFetch(`/api/sessions/${encode(id)}/fork`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      message_id: messageId,
      message,
      keep_images: opts.keepImages ?? [],
      images: opts.newImages?.length ? opts.newImages : undefined,
    }),
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Failed to fork session')
  }
  return res.json()
}

export async function cancelSession(id: string): Promise<void> {
  await authFetch(`/api/sessions/${encode(id)}/cancel`, { method: 'POST' })
}

export async function interruptSession(id: string): Promise<void> {
  await authFetch(`/api/sessions/${encode(id)}/interrupt`, { method: 'POST' })
}

// Wake a session suspended via sleep_until: end the suspension and start
// the wake-up run now (same run the timer would start at the target time).
export async function wakeSession(id: string): Promise<void> {
  const res = await authFetch(`/api/sessions/${encode(id)}/wake`, { method: 'POST' })
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Failed to wake session')
  }
}

export async function addDir(id: string, path: string): Promise<string[]> {
  const res = await authFetch(`/api/sessions/${encode(id)}/dirs`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path }),
  })
  const data = await res.json()
  return data.additional_dirs ?? []
}

export async function removeDir(id: string, path: string): Promise<string[]> {
  const res = await authFetch(`/api/sessions/${encode(id)}/dirs`, {
    method: 'DELETE',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path }),
  })
  const data = await res.json()
  return data.additional_dirs ?? []
}

export async function resolvePermission(id: string, approved: boolean): Promise<void> {
  await authFetch(`/api/sessions/${encode(id)}/permission`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ approved }),
  })
}

export async function getSessionInfo(id: string): Promise<SessionInfo> {
  const res = await authFetch(`/api/sessions/${encode(id)}/info`)
  if (!res.ok) throw new Error('Session not found')
  return res.json()
}

export async function getHistory(id: string): Promise<HistoryMessage[]> {
  const res = await authFetch(`/api/sessions/${encode(id)}/history`)
  if (!res.ok) throw new Error('Session not found')
  return res.json()
}

/**
 * URL of a picture in the session's content-addressed image store. The file
 * name carries the content hash, so a picture that changed gets a new URL and
 * can never be shown from a stale cache entry.
 */
export function sessionImageUrl(id: string, filename: string): string {
  return `/api/sessions/${encode(id)}/images/${encodeURIComponent(filename)}`
}

// Raw bytes of a stored session image, used by the HTML export to copy the
// pictures into the archive (the live chat only needs the URL as an <img src>).
export function getImage(id: string, filename: string): Promise<Response> {
  return authFetch(sessionImageUrl(id, filename))
}

/**
 * The path inside the session a markdown image target names, or `null` when
 * the browser can load the target itself (http links, data URIs, anchors).
 * The model writes its scratch dir as `/tmp/...` and project files relative to
 * the working dir or by absolute path; all of them are resolved by the session.
 */
export function sessionImagePath(src: string): string | null {
  const path = src.trim()
  if (!path || path.startsWith('//') || path.startsWith('#')) return null
  // A scheme (http:, https:, data:, ...) means no session lookup.
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(path)) return null
  return path
}

/** URL serving a picture file of the session (its scratch dir or workspace). */
export function sessionFsImageUrl(id: string, path: string): string {
  return `/api/sessions/${encode(id)}/fs/image?path=${encodeURIComponent(path)}`
}

/** Raw bytes of a picture a reply pointed at (the HTML export copies them too). */
export function getSessionImage(id: string, path: string): Promise<Response> {
  return authFetch(sessionFsImageUrl(id, path))
}

/**
 * Resolve a markdown image target the model wrote in a reply to a URL the page
 * can load; `null` keeps the target as written.
 */
export function sessionImageSrc(session: string | null, src: string): string | null {
  const path = sessionImagePath(src)
  if (!session || !path) return null
  return sessionFsImageUrl(session, path)
}

export async function* subscribeStream(
  id: string,
  signal: AbortSignal,
): AsyncGenerator<SSEEvent> {
  // 每个连接用不同的 URL：Firefox 对同一 URL 的在途 GET 做 single-flight
  // 合并（等第一个响应结束后从缓存续用），SSE 永不结束，第二个 tab 打开
  // 同一 session 的 /stream 就会在缓存层无限排队。随机 query 让每个
  // 连接走独立的缓存槽，多开/重连都不会被前一个连接挡住。
  const res = await authFetch(
    `/api/sessions/${encode(id)}/stream?_t=${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`,
    { signal },
  )
  if (!res.ok) throw new Error('Stream connection failed')
  if (!res.body) throw new Error('No response body')

  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  while (true) {
    const { done, value } = await reader.read()
    if (done) break

    const text = buffer + decoder.decode(value, { stream: true })
    const lines = text.split('\n')
    buffer = lines.pop() || ''

    for (const line of lines) {
      // SSE comments (e.g. ": keepalive") don't start with "data: "
      if (!line.startsWith('data: ')) continue
      try {
        yield JSON.parse(line.slice(6)) as SSEEvent
      } catch {
        // skip malformed lines
      }
    }
  }
}

// ── file manager ────────────────────────────────────────────────────────────

export interface FsEntry {
  name: string
  is_dir: boolean
  size?: number
  mtime?: number
  status?: string
}

export interface FsListing {
  path: string
  name: string
  is_git_repo: boolean
  current_branch: string
  branches: string[]
  /** Ref the listing's change status is computed against ("" outside git). */
  base: string
  entries: FsEntry[]
  truncated: boolean
}

export interface FsDiff {
  rows: DiffRow[]
  base: string
  untracked: boolean
}

async function fsRequest<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await authFetch(url, init)
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Request failed')
  }
  return res.json()
}

export function getFileList(id: string, path: string, base?: string | null): Promise<FsListing> {
  const params = new URLSearchParams({ path })
  if (base) params.set('base', base)
  return fsRequest(`/api/sessions/${encode(id)}/fs/list?${params}`)
}

export function getFileContent(id: string, path: string): Promise<{ path: string; content: string }> {
  return fsRequest(`/api/sessions/${encode(id)}/fs/file?path=${encodeURIComponent(path)}`)
}

export function getFileDiff(id: string, path: string, base: string): Promise<FsDiff> {
  return fsRequest(
    `/api/sessions/${encode(id)}/fs/diff?path=${encodeURIComponent(path)}&base=${encodeURIComponent(base)}`,
  )
}

// URL of a picture served for the file manager's image view. Used directly as
// an <img> src: the auth cookie rides along, and `v` busts the (no-store)
// response whenever the file changed on disk.
export function fileImageUrl(id: string, path: string, v: number): string {
  return `${sessionFsImageUrl(id, path)}&v=${v}`
}

export function saveFile(id: string, path: string, content: string): Promise<{ ok: boolean }> {
  return fsRequest(`/api/sessions/${encode(id)}/fs/file`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path, content }),
  })
}

// ── Work Items (WBS) ────────────────────────────────────────────────────────

async function wbsRequest<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await authFetch(url, init)
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Request failed')
  }
  return res.json()
}

function wbsJson(method: string, body: unknown): RequestInit {
  return {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }
}

// Query strings drop unset filters so the backend sees its own defaults;
// array-ish values (status) are passed through as the comma string the
// endpoint expects.
function wbsQuery(params: Record<string, string | number | boolean | null | undefined>): string {
  const q = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) {
    if (v === null || v === undefined || v === '') continue
    q.set(k, String(v))
  }
  const s = q.toString()
  return s ? `?${s}` : ''
}

export function getWbsState(since?: number): Promise<WbsState> {
  return wbsRequest(`/api/wbs/state${wbsQuery({ since })}`)
}

export async function setWbsScheduler(enabled: boolean): Promise<void> {
  await wbsRequest('/api/wbs/scheduler', wbsJson('POST', { enabled }))
}

/** One condition of the WorkItems list filter; `type` is checked server-side. */
export interface WbsListFilter {
  type: string
  value: string
  negate: boolean
}

/** The filter group currently in use plus the saved presets. */
export interface WbsFilterState {
  active: WbsListFilter[]
  presets: WbsListFilter[][]
}

export function getWbsFilters(): Promise<WbsFilterState> {
  return wbsRequest('/api/wbs/filters')
}

export function setWbsFilters(body: WbsFilterState): Promise<WbsFilterState> {
  return wbsRequest('/api/wbs/filters', wbsJson('PUT', body))
}

export interface WbsItemFilter {
  name?: string
  /** One status or several comma-separated ('ASN,WRK'). */
  status?: string
  role?: string
  lane?: string
  project?: string
  parent_wi?: number
  is_atomic?: boolean
  limit?: number
  offset?: number
}

export function getWbsItems(filter: WbsItemFilter = {}): Promise<WbsItem[]> {
  return wbsRequest(`/api/wbs/items${wbsQuery({ ...filter })}`)
}

/** Picker search: a WI number (`111`, `WI00111`) or a name substring. */
export function searchWbsItems(
  q: string,
  opts: { limit?: number; exclude_subtree?: number } = {},
): Promise<WbsPickItem[]> {
  return wbsRequest(`/api/wbs/search${wbsQuery({ q, ...opts })}`)
}

export function getWbsTree(
  opts: { project_id?: string; root_wi?: number; depth?: number } = {},
): Promise<WbsItem[]> {
  return wbsRequest(`/api/wbs/tree${wbsQuery({ ...opts })}`)
}

export function getWbsItem(wi: number | string): Promise<WbsItem> {
  return wbsRequest(`/api/wbs/items/${encode(String(wi))}`)
}

export interface WbsItemsBody {
  parent_wi?: number | null
  project?: string | null
  place?: string
  anchor?: number | null
  items: unknown[]
  dry_run?: boolean
  work_dir?: string
}

export function createWbsItems(body: WbsItemsBody): Promise<WbsWriteResult> {
  return wbsRequest('/api/wbs/items', wbsJson('POST', body))
}

export function createWbsTree(body: WbsItemsBody): Promise<WbsWriteResult> {
  return wbsRequest('/api/wbs/items/tree', wbsJson('POST', body))
}

export function createWbsChildren(wi: number | string, body: WbsItemsBody): Promise<WbsWriteResult> {
  return wbsRequest(`/api/wbs/items/${encode(String(wi))}/children`, wbsJson('POST', body))
}

/** One shot for the whole child table: edits, order and new rows. */
export function saveWbsChildren(
  wi: number | string,
  body: WbsItemsBody,
): Promise<{ updated: number[]; created: number[]; reordered: boolean }> {
  return wbsRequest(`/api/wbs/items/${encode(String(wi))}/children`, wbsJson('PUT', body))
}

export interface WbsUpdateBody {
  name?: string
  description?: string
  /** Complete image list for the description (omitted = leave untouched). */
  images?: WbsImage[]
  depends_on?: number[]
  role?: string
  lane?: string
  sequence_num?: number
  project_id?: string
  review?: boolean
  dry_run?: boolean
}

export function patchWbsItem(wi: number | string, body: WbsUpdateBody): Promise<WbsWriteResult> {
  return wbsRequest(`/api/wbs/items/${encode(String(wi))}`, wbsJson('PATCH', body))
}

export function moveWbsItem(
  wi: number | string,
  body: { move_to: number; place?: string; anchor?: number | null; dry_run?: boolean },
): Promise<WbsWriteResult> {
  return wbsRequest(`/api/wbs/items/${encode(String(wi))}/move`, wbsJson('POST', body))
}

export function closeWbsItem(wi: number | string, notes?: string): Promise<WbsWriteResult> {
  return wbsRequest(`/api/wbs/items/${encode(String(wi))}/close`, wbsJson('POST', { notes }))
}

export function cancelWbsItem(wi: number | string, notes?: string): Promise<WbsWriteResult> {
  return wbsRequest(`/api/wbs/items/${encode(String(wi))}/cancel`, wbsJson('POST', { notes }))
}

export function reviewWbsItem(
  wi: number | string,
  passed: boolean,
  notes?: string,
): Promise<WbsWriteResult> {
  return wbsRequest(
    `/api/wbs/items/${encode(String(wi))}/review`,
    wbsJson('POST', { passed, notes }),
  )
}

export function retryWbsItem(wi: number | string): Promise<WbsWriteResult> {
  return wbsRequest(`/api/wbs/items/${encode(String(wi))}/retry`, { method: 'POST' })
}

export async function commentWbsItem(wi: number | string, text: string): Promise<void> {
  await wbsRequest(`/api/wbs/items/${encode(String(wi))}/comments`, wbsJson('POST', { text }))
}

export async function deleteWbsItem(wi: number | string): Promise<void> {
  await wbsRequest(`/api/wbs/items/${encode(String(wi))}`, { method: 'DELETE' })
}

export function getWbsTodo(): Promise<WbsTodo> {
  return wbsRequest('/api/wbs/todo')
}

export function getWbsEvents(limit?: number, wi?: number): Promise<WbsEvent[]> {
  return wbsRequest(`/api/wbs/events${wbsQuery({ limit, wi })}`)
}

export function getWbsProjects(): Promise<WbsProject[]> {
  return wbsRequest('/api/wbs/projects')
}

/** Result of storing a WI description image in the server's `wi_files` dir. */
export interface WbsFileUpload {
  filename: string
  /** The markdown target the description embeds, e.g. `/tmp/<hash>.png`. */
  path: string
}

export function uploadWbsFile(att: ImageAttachment): Promise<WbsFileUpload> {
  return wbsRequest('/api/wbs/files', wbsJson('POST', att))
}

export function wbsFileUrl(filename: string): string {
  return `/api/wbs/files/${encode(filename)}`
}
