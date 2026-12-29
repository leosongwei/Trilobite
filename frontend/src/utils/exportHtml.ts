// Builds the self-contained HTML page of an exported session. The page mirrors
// the chat view (user messages + images, thinking blocks, markdown answers,
// tool calls with their results/diffs) and folds everything with native
// <details>, so no script ships with the export. Images are referenced as
// source/images/<filename> and copied into the archive next to the page.

import type { ChatItem, DiffRow, ToolDisplay, TurnItem, UserItem } from '../types'
import { sessionImagePath } from '../api'
import { renderMarkdown } from './markdown'

export interface ExportMeta {
  name: string
  session: string
  workingDir: string
  model: string
  exportedAt: Date
}

/** A picture a reply showed from inside the session (scratch dir or workspace). */
export interface ExportReplyImage {
  /** File name the picture has inside the archive's source/images/. */
  name: string
  /** The path the reply pointed at (served through the session's image endpoint). */
  path: string
}

export interface ExportResult {
  html: string
  /** Image filenames the page references; they belong in source/images/. */
  images: string[]
  /** Pictures markdown replies pointed at (same directory). */
  replyImages: ExportReplyImage[]
}

// Tool results up to this many lines stay unfolded when the page opens.
const OPEN_RESULT_LINES = 12

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

function escapeAttr(text: string): string {
  return escapeHtml(text).replace(/'/g, '&#39;')
}

function pad(n: number): string {
  return String(n).padStart(2, '0')
}

function formatDate(d: Date): string {
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

/** Top-level folder name inside the archive; also the archive's file name. */
export function exportFolderName(sessionName: string, sessionId: string): string {
  const cleaned = sessionName
    // Path separators and characters unkind to Windows/macOS filesystems.
    .replace(/[\\/:*?"<>|\u0000-\u001f]/g, '_')
    .replace(/\s+/g, ' ')
    .trim()
    .replace(/^\.+/, '')
    .slice(0, 80)
  return cleaned || sessionId || 'session'
}

function parseArgs(tool: ToolDisplay): Record<string, unknown> {
  if (tool.startArgs) return tool.startArgs
  try {
    const parsed = JSON.parse(tool.args || '')
    return parsed && typeof parsed === 'object' ? (parsed as Record<string, unknown>) : {}
  } catch {
    return {}
  }
}

function str(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

/** Tool header text, matching the labels ToolEntry renders in the app. */
function toolLabel(tool: ToolDisplay): string {
  const args = parseArgs(tool)
  if (tool.name === 'bash') {
    const desc = str(args.description)
    const cmd = str(args.command)
    return `bash: ${desc ? `${desc}\n    cmd: ${cmd}` : cmd}`
  }
  if (tool.name === 'task') {
    const tasks = args.tasks
    const count = Array.isArray(tasks) ? tasks.length : 0
    return count ? `task: ${count} subagent${count === 1 ? '' : 's'}` : 'task'
  }
  if (tool.name === 'read' && args.filename) return `read: ${str(args.filename)}`
  if (tool.name === 'edit' && args.filename) return `edit: ${str(args.filename)}`
  if (tool.name === 'write' && args.filename) return `write: ${str(args.filename)}`
  if (tool.name === 'glob' && args.pattern) {
    const path = str(args.path)
    return path ? `glob: ${str(args.pattern)} in ${path}` : `glob: ${str(args.pattern)}`
  }
  if (tool.name === 'grep' && args.pattern) {
    let label = `grep: ${str(args.pattern)}`
    if (args.glob) label += ` (${str(args.glob)})`
    if (args.path) label += ` in ${str(args.path)}`
    return label
  }
  return tool.name
}

function renderDiff(rows: DiffRow[]): string {
  const body = rows
    .map((row) => {
      const sign = row.type === 'added' ? '+' : row.type === 'removed' ? '−' : ''
      const lineNo = row.type === 'removed' ? row.old : row.new
      return (
        `<tr class="diff-row ${row.type}">` +
        `<td class="diff-ln">${lineNo ?? ''}</td>` +
        `<td class="diff-sign">${sign}</td>` +
        `<td class="diff-text">${escapeHtml(row.text)}</td>` +
        '</tr>'
      )
    })
    .join('')
  return `<table class="diff-view">${body}</table>`
}

function renderTool(tool: ToolDisplay): string {
  const running = tool.status === 'done' ? '' : ' <span class="tool-running">running...</span>'
  const label = escapeHtml(toolLabel(tool))

  let body = ''
  let rowCount = 0
  if (tool.diff?.length) {
    body = renderDiff(tool.diff)
    rowCount = tool.diff.length
  } else if (tool.diffPrev && !tool.result) {
    const text = tool.diffCurrent ?? tool.diffPrev
    body = `<pre class="tool-result">${escapeHtml(text)}</pre>`
    rowCount = text.split('\n').length
  } else if (tool.result) {
    body = `<pre class="tool-result">${escapeHtml(tool.result)}</pre>`
    rowCount = tool.result.split('\n').length
  }

  // A call whose result never arrived (a call still running when the page was
  // exported, or a crash leftover) has nothing to fold: render the header only.
  if (!body) return `<div class="tool-entry"><div class="tool-action">[${label}]${running}</div></div>`

  const open = rowCount <= OPEN_RESULT_LINES ? ' open' : ''
  const head = `<summary class="tool-action">[${label}]${running}</summary>`
  return `<details class="tool-entry"${open}>${head}${body}</details>`
}

function renderUser(item: UserItem, images: Set<string>): string {
  const imgs = (item.images ?? [])
    .map((img) => {
      images.add(img.filename)
      const title = img.original_name + (img.date ? ` · ${img.date}` : '')
      return (
        `<img class="user-image" src="source/images/${encodeURIComponent(img.filename)}"` +
        ` alt="${escapeAttr(img.original_name)}" title="${escapeAttr(title)}" loading="lazy">`
      )
    })
    .join('')
  return (
    '<div class="user-message"><div class="user-content">' +
    `<div class="message user">${escapeHtml(item.content)}</div>` +
    (imgs ? `<div class="user-images">${imgs}</div>` : '') +
    '</div></div>'
  )
}

/**
 * Maps the session image paths of a reply (the scratch dir the model calls
 * `/tmp`, and workspace files) onto files in the archive: the chat view serves
 * them from the session, which is not exported, so they are copied into
 * source/images/ under a name of their own (two nested paths may share a file
 * name).
 */
function collectReplyImages() {
  const names = new Map<string, string>()
  return {
    /** Archive-relative URL for a markdown image target, or null to keep it. */
    src(target: string): string | null {
      const path = sessionImagePath(target)
      if (!path) return null
      let name = names.get(path)
      if (!name) {
        const base = path.split('/').pop() || 'image'
        name = `img-${names.size + 1}-${base.replace(/[^A-Za-z0-9._-]/g, '_')}`
        names.set(path, name)
      }
      return `source/images/${encodeURIComponent(name)}`
    },
    list(): ExportReplyImage[] {
      return [...names].map(([path, name]) => ({ name, path }))
    },
  }
}

type ReplyImageCollector = ReturnType<typeof collectReplyImages>

function renderTurn(
  turn: TurnItem,
  replyImages: ReplyImageCollector,
  images: Set<string>,
): string {
  const parts: string[] = []
  if (turn.thinking) {
    parts.push(
      '<details class="thinking">' +
        '<summary class="thinking-header">thinking</summary>' +
        `<pre class="thinking-content">${escapeHtml(turn.thinking)}</pre>` +
        '</details>',
    )
  }
  if (turn.text) {
    // A picture the turn archived is a file in the session's image store and
    // is copied like a user attachment; a reference the turn did not archive
    // is fetched from the session's image endpoint.
    const html = renderMarkdown(turn.text, {
      imageSrc: (src) => {
        const archived = turn.imageRefs?.[src.trim()]
        if (archived) {
          images.add(archived)
          return `source/images/${encodeURIComponent(archived)}`
        }
        return replyImages.src(src)
      },
    })
    parts.push(`<div class="message assistant markdown-body">${html}</div>`)
  }
  for (const tool of turn.tools) parts.push(renderTool(tool))
  return `<div class="turn-block">${parts.join('\n')}</div>`
}

export function buildExportHtml(items: ChatItem[], meta: ExportMeta): ExportResult {
  const images = new Set<string>()
  const replyImages = collectReplyImages()
  const body: string[] = []

  for (const item of items) {
    switch (item.kind) {
      case 'user':
        body.push(renderUser(item, images))
        break
      case 'turn':
        body.push(renderTurn(item, replyImages, images))
        break
      case 'error':
        body.push(`<div class="message error">${escapeHtml(item.content)}</div>`)
        break
      case 'compact':
        body.push('<div class="compact-divider"></div>')
        break
      case 'divider':
        body.push(`<div class="run-divider" data-text="${escapeAttr(item.text)}"></div>`)
        break
    }
  }

  const metaParts = [
    `<span>session: ${escapeHtml(meta.session)}</span>`,
    meta.workingDir ? `<span>cwd: ${escapeHtml(meta.workingDir)}</span>` : '',
    meta.model ? `<span>model: ${escapeHtml(meta.model)}</span>` : '',
    `<span>exported: ${escapeHtml(formatDate(meta.exportedAt))}</span>`,
  ].filter(Boolean)

  const html = `<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>${escapeHtml(meta.name)}</title>
<link rel="stylesheet" href="source/style.css">
</head>
<body>
<header class="export-header">
<h1>${escapeHtml(meta.name)}</h1>
<div class="export-meta">${metaParts.join('')}</div>
</header>
<main class="chat">
${body.join('\n')}
</main>
</body>
</html>
`
  return { html, images: [...images], replyImages: replyImages.list() }
}
