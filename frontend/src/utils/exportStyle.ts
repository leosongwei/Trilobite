// Stylesheet shipped inside the exported archive (source/style.css). It mirrors
// the chat view of the app -- same palette tokens, same message / thinking /
// tool / markdown rules -- so an exported session reads like a frozen copy of
// the live chat. Folding uses native <details>, so the page needs no script.

export const EXPORT_CSS = `:root {
  --bg: #1e1e1e;
  --bg-panel: #252526;
  --bg-inset: #2d2d2d;
  --border: #3c3c3c;
  --border-subtle: #474747;
  --text: #cccccc;
  --text-bright: #d4d4d4;
  --text-muted: #858585;
  --text-faint: #a0a0a0;
  --accent-text: #569cd6;
  --accent-link: #3794ff;
  --amber-soft: #dcdcaa;
  --orange: #ce9178;
  --comment: #6a9955;
  --danger-text: #f44747;
  --danger-wash: rgba(244, 71, 71, 0.08);
  --diff-added-bg: rgba(63, 185, 80, 0.14);
  --diff-removed-bg: rgba(248, 81, 73, 0.14);
  --diff-added-text: #4ec98a;
  --diff-removed-text: #f08888;
  --diff-ln-changed: #8b949e;
}

* { box-sizing: border-box; }

body {
  margin: 0 auto;
  padding: 0 20px 48px;
  max-width: 1000px;
  background: var(--bg);
  color: var(--text);
  font-family: ui-monospace, 'Cascadia Code', monospace;
  font-size: 13px;
  line-height: 1.5;
}

.export-header {
  padding: 20px 0 12px;
  margin-bottom: 12px;
  border-bottom: 2px solid var(--border);
}
.export-header h1 {
  margin: 0 0 6px;
  font-size: 16px;
  color: var(--text-bright);
}
.export-meta {
  font-size: 11px;
  color: var(--text-muted);
  display: flex;
  flex-wrap: wrap;
  gap: 4px 16px;
}
.export-meta span { overflow-wrap: anywhere; }

/* ── Messages ── */
.message { margin-bottom: 8px; line-height: 1.5; }
.message.user {
  color: var(--accent-text);
  white-space: pre-wrap;
  overflow-wrap: break-word;
}
.message.assistant { color: var(--text); }
.message.error {
  color: var(--danger-text);
  background: var(--danger-wash);
  padding: 6px 10px;
  border-radius: 3px;
  white-space: pre-wrap;
}

.user-message { margin-bottom: 12px; }
.user-content { display: flex; flex-direction: column; gap: 6px; }
.user-images { display: flex; flex-wrap: wrap; gap: 6px; }
.user-image {
  max-width: 220px;
  max-height: 220px;
  border-radius: 4px;
  border: 1px solid var(--border-subtle);
  background: var(--bg-panel);
}

.turn-block {
  margin: 12px 0 12px 16px;
  padding-left: 12px;
  border-left: 2px solid var(--border-subtle);
}

/* ── Thinking ── */
.thinking { margin-bottom: 6px; }
.thinking-header {
  cursor: pointer;
  color: var(--comment);
  user-select: none;
}
.thinking-content {
  margin: 4px 0 0;
  padding: 6px 10px;
  background: var(--bg-panel);
  border-radius: 3px;
  color: var(--comment);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font-family: inherit;
  font-size: 12px;
  line-height: 1.5;
}

/* ── Tool calls ── */
.tool-entry { margin: 4px 0 8px 8px; }
.tool-action {
  color: var(--orange);
  font-size: 12px;
  cursor: pointer;
  white-space: pre-wrap;
  user-select: none;
}
.tool-action:hover { color: #e0a87a; }
.tool-running { color: var(--text-muted); }
.tool-result {
  color: var(--text-bright);
  font-size: 12px;
  margin: 2px 0 0;
  padding: 6px 10px;
  background: var(--bg-panel);
  border-radius: 3px;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  max-height: 480px;
  overflow: auto;
  font-family: inherit;
}

/* ── Diff ── */
.diff-view {
  border-collapse: collapse;
  margin: 4px 0 0;
  width: 100%;
  font-size: 12px;
  background: var(--bg-panel);
  border-radius: 3px;
}
.diff-view .diff-row { display: table-row; }
.diff-view .diff-ln {
  width: 40px;
  text-align: right;
  color: var(--text-muted);
  padding: 1px 6px;
  user-select: none;
}
.diff-view .diff-sign { width: 14px; padding: 1px 0; user-select: none; }
.diff-view .diff-text { padding: 1px 6px; white-space: pre-wrap; overflow-wrap: anywhere; }
.diff-view tr.added { background: var(--diff-added-bg); }
.diff-view tr.removed { background: var(--diff-removed-bg); }
.diff-view tr.added .diff-text,
.diff-view tr.added .diff-sign { color: var(--diff-added-text); }
.diff-view tr.removed .diff-text,
.diff-view tr.removed .diff-sign { color: var(--diff-removed-text); }
.diff-view tr.added .diff-ln,
.diff-view tr.removed .diff-ln { color: var(--diff-ln-changed); }

/* ── Dividers ── */
.compact-divider,
.run-divider {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 16px 0;
  color: var(--text-muted);
  font-size: 11px;
}
.compact-divider::before,
.run-divider::before {
  content: '';
  flex: 1;
  border-top: 1px solid var(--border-subtle);
}
.compact-divider::after { content: 'context compacted'; flex: none; }
.run-divider::after { content: attr(data-text); flex: none; }

/* ── Markdown ── */
.markdown-body { line-height: 1.6; }
.markdown-body p { margin-bottom: 8px; }
.markdown-body p:last-child { margin-bottom: 0; }
.markdown-body h1, .markdown-body h2, .markdown-body h3,
.markdown-body h4, .markdown-body h5, .markdown-body h6 {
  margin: 16px 0 8px 0;
  color: var(--accent-text);
  font-weight: 600;
}
.markdown-body h1 { font-size: 1.3em; }
.markdown-body h2 { font-size: 1.15em; }
.markdown-body h3 { font-size: 1.05em; }
.markdown-body ul, .markdown-body ol {
  margin: 4px 0 8px 0;
  padding-left: 20px;
}
.markdown-body li { margin-bottom: 2px; }
.markdown-body code {
  background: var(--bg-inset);
  padding: 2px 6px;
  border-radius: 3px;
  font-family: ui-monospace, 'Cascadia Code', monospace;
  font-size: 0.9em;
  color: var(--orange);
}
.markdown-body pre {
  background: var(--bg-panel);
  border: 1px solid var(--border-subtle);
  border-radius: 4px;
  padding: 12px;
  margin: 8px 0;
  overflow-x: auto;
}
.markdown-body pre code {
  background: none;
  padding: 0;
  color: var(--text-bright);
  font-size: 0.85em;
}
.markdown-body blockquote {
  border-left: 3px solid var(--accent-text);
  margin: 8px 0;
  padding: 4px 12px;
  color: var(--text-faint);
}
.markdown-body a { color: var(--accent-link); text-decoration: none; }
.markdown-body a:hover { text-decoration: underline; }
/* 导出页的正文框就是 body（max-width: 1000px），图片同样 cap 到框的一半宽、一半高 */
.markdown-body img { max-width: 50%; max-height: 50vh; border-radius: 6px; }
.markdown-body hr {
  border: none;
  border-top: 1px solid var(--border-subtle);
  margin: 12px 0;
}
.markdown-body table {
  border-collapse: collapse;
  margin: 8px 0;
  font-size: 0.9em;
}
.markdown-body th, .markdown-body td {
  border: 1px solid var(--border-subtle);
  padding: 6px 10px;
  text-align: left;
}
.markdown-body th { background: var(--bg-panel); color: var(--accent-text); }
.markdown-body strong { color: var(--amber-soft); }
.markdown-body em { font-style: italic; }
`
