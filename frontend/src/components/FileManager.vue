<template>
  <div class="fm">
    <div class="fm-topbar">
      <button class="fm-back" @click="tryClose"><span class="ms ms-back"></span> Back</button>
      <span class="fm-filepath" :title="selectedFile?.path">{{ selectedFile ? selectedFile.path : '未选择文件' }}</span>
      <span v-if="savedTick" class="fm-saved">已保存</span>
      <div class="fm-actions">
        <template v-if="view === 'diff' && selectedFile && !deleted">
          <span class="fm-vs">HEAD vs</span>
          <select
            v-if="rootIsGit"
            :value="base"
            class="fm-base"
            title="对比分支"
            @change="emit('update:base', ($event.target as HTMLSelectElement).value)"
          >
            <option v-for="b in baseOptions" :key="b" :value="b">{{ b }}</option>
          </select>
        </template>
        <div class="fm-tabs">
          <button :class="{ active: view === 'view' }" @click="switchView('view')">View</button>
          <button :class="{ active: view === 'diff' }" :disabled="!rootIsGit || deleted || isImage" @click="switchView('diff')">Diff</button>
          <button :class="{ active: view === 'edit' }" :disabled="deleted || isImage" @click="switchView('edit')">Edit</button>
          <button v-if="isMarkdown" :class="{ active: view === 'preview' }" :disabled="deleted" @click="switchView('preview')">Preview</button>
        </div>
        <template v-if="view === 'edit' && selectedFile && !deleted">
          <button class="fm-primary" :disabled="saving || !dirty" @click="save">Save</button>
          <button class="fm-cancel" @click="cancelEdit">Cancel</button>
        </template>
      </div>
    </div>
    <div class="fm-body">
      <div class="fm-content">
        <div v-if="error" class="fm-error">{{ error }}</div>
        <div v-if="!selectedFile" class="fm-empty">从左侧选择文件查看、对比或编辑</div>
        <template v-else-if="deleted">
          <div class="fm-empty">文件已删除，无法查看</div>
        </template>
        <template v-else-if="view === 'view'">
          <div v-if="isImage" class="fm-image">
            <div class="fm-image-tools">
              <button title="缩小" @click="zoomBy(1 / 1.25)">&minus;</button>
              <button class="fm-image-zoom" title="适应窗口" @click="zoomFit">{{ zoomPercent }}</button>
              <button title="放大" @click="zoomBy(1.25)">+</button>
            </div>
            <div
              ref="imagePanEl"
              class="fm-image-pan"
              :class="{ panning: panning }"
              @pointerdown="panStart"
              @pointermove="panMove"
              @pointerup="panEnd"
              @pointercancel="panEnd"
            >
              <img
                ref="imageEl"
                :src="imageSrc"
                :style="{ width: imageWidth }"
                alt=""
                draggable="false"
                @load="onImageLoad"
                @error="onImageError"
              />
            </div>
          </div>
          <div v-else-if="loading" class="fm-empty">loading&#8230;</div>
          <pre v-else class="fm-code"><code v-html="highlighted"></code></pre>
        </template>
        <template v-else-if="view === 'diff'">
          <div v-if="diffLoading" class="fm-empty">loading&#8230;</div>
          <DiffView v-else :rows="diffRows" />
        </template>
        <template v-else-if="view === 'preview'">
          <div v-if="loading" class="fm-empty">loading&#8230;</div>
          <div v-else ref="previewRef" class="markdown-body fm-preview" v-html="renderedPreview"></div>
        </template>
        <template v-else>
          <textarea
            ref="editorRef"
            v-model="editContent"
            class="fm-editor"
            spellcheck="false"
            @keydown.ctrl.s.prevent="save"
            @keydown.meta.s.prevent="save"
            @keydown.esc="cancelEdit"
          ></textarea>
        </template>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import hljs from 'highlight.js'
import { fileImageUrl, getFileContent, getFileDiff, saveFile } from '../api'
import { useStore } from '../store'
import type { DiffRow } from '../types'
import DiffView from './DiffView.vue'
import type { OpenFilePayload } from './FileTree.vue'
import { renderMarkdown } from '../utils/markdown'
import { typesetMath } from '../utils/mathjax'

export interface RootInfo {
  isGit: boolean
  branches: string[]
  currentBranch: string
  /** Ref the backend resolved as this workspace's diff base ("" outside git). */
  base: string
}

// The file to open is handed in from the sidebar tree; root info (branches,
// git-ness) is collected there too and passed down for the diff UI. The base
// branch is shared with the sidebar tree so its highlighting follows the
// branch selector here.
const props = defineProps<{
  sessionId: string
  file: OpenFilePayload | null
  rootInfo: Record<string, RootInfo>
  base: string
}>()
const emit = defineEmits<{
  close: []
  'file-saved': [dir: string]
  'update:base': [b: string]
}>()

const editorRef = ref<HTMLTextAreaElement | null>(null)
const selectedFile = ref<OpenFilePayload | null>(null)
// Diff is the default view: changed files are highlighted vs the base branch.
const view = ref<'view' | 'diff' | 'edit' | 'preview'>('diff')
const content = ref('')
const editContent = ref('')
const diffRows = ref<DiffRow[]>([])
const branches = ref<string[]>([])
// Branch choices for the diff selector: the repo's local branches plus the
// resolved base when it is not a local branch (e.g. `origin/main`, the remote
// HEAD branch the backend picked as the mainline).
const baseOptions = computed(() => {
  const list = branches.value
  return props.base && !list.includes(props.base) ? [props.base, ...list] : list
})
const rootIsGit = ref(false)
const loading = ref(false)
const diffLoading = ref(false)
const saving = ref(false)
const error = ref('')
const savedTick = ref(false)

const deleted = computed(() => selectedFile.value?.status === 'deleted')
const dirty = computed(() => view.value === 'edit' && editContent.value !== content.value)

// ── markdown preview ──

const previewRef = ref<HTMLElement | null>(null)
const isMarkdown = computed(() => (selectedFile.value?.name ?? '').toLowerCase().endsWith('.md'))
const renderedPreview = computed(() => renderMarkdown(content.value))

// MathJax 只作用于预览元素本身，绝不传入更大的容器——容器里的其它文本（文件
// 路径、tab、错误提示等）中的 `$` 会被误判为公式分隔符而错乱渲染（与 chat
// 只 typeset .markdown-body 同理）。
function typesetPreview() {
  if (view.value !== 'preview' || !previewRef.value) return
  void typesetMath(previewRef.value)
}

// ── image view ──

// Every picture format a browser renders natively (same set the backend's
// /fs/image endpoint serves). Image files are picture-only: no diff, no edit.
const IMAGE_EXTS = new Set(['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'ico', 'avif', 'svg'])
const isImage = computed(() => {
  const name = (selectedFile.value?.name ?? '').toLowerCase()
  return IMAGE_EXTS.has(name.split('.').pop() ?? '')
})

const imageEl = ref<HTMLImageElement | null>(null)
const imagePanEl = ref<HTMLElement | null>(null)
// Size of the bitmap itself; the rendered width is natural width × zoom.
const imageNatural = ref({ w: 0, h: 0 })
const imageZoom = ref(1)
// Bumped to re-request the picture when the file changed on disk.
const imageVersion = ref(0)
const panning = ref(false)

const imageSrc = computed(() => {
  const f = selectedFile.value
  return f ? fileImageUrl(props.sessionId, f.path, imageVersion.value) : ''
})
const imageWidth = computed(() =>
  imageNatural.value.w ? `${Math.round(imageNatural.value.w * imageZoom.value)}px` : 'auto',
)
const zoomPercent = computed(() => `${Math.round(imageZoom.value * 100)}%`)

// Start fitted to the viewport width (never upscaled) so a big screenshot is
// visible at once; the zoom buttons scale relative to the natural size.
function zoomFit() {
  const el = imageEl.value
  const box = imagePanEl.value
  const fit = el && box && el.naturalWidth ? box.clientWidth / el.naturalWidth : 1
  imageZoom.value = Math.min(1, fit) || 1
}

function zoomBy(factor: number) {
  imageZoom.value = Math.min(16, Math.max(0.05, imageZoom.value * factor))
}

function onImageLoad() {
  const el = imageEl.value
  if (!el) return
  imageNatural.value = { w: el.naturalWidth, h: el.naturalHeight }
  error.value = ''
  zoomFit()
}

function onImageError() {
  error.value = '图片无法显示'
}

// Drag to pan: the pan box scrolls natively, dragging moves it like a map.
let panFrom: { x: number; y: number; left: number; top: number } | null = null

function panStart(e: PointerEvent) {
  const box = imagePanEl.value
  if (!box || e.button !== 0) return
  panFrom = { x: e.clientX, y: e.clientY, left: box.scrollLeft, top: box.scrollTop }
  panning.value = true
  box.setPointerCapture(e.pointerId)
}

function panMove(e: PointerEvent) {
  const box = imagePanEl.value
  if (!box || !panFrom) return
  box.scrollLeft = panFrom.left - (e.clientX - panFrom.x)
  box.scrollTop = panFrom.top - (e.clientY - panFrom.y)
}

function panEnd(e: PointerEvent) {
  if (!panFrom) return
  panFrom = null
  panning.value = false
  imagePanEl.value?.releasePointerCapture(e.pointerId)
}

// Open whatever file the sidebar tree hands over; switching files keeps the
// current view mode.
watch(
  () => props.file,
  (f) => {
    if (f) openFile(f)
  },
  { immediate: true },
)

// ── syntax highlighting (view mode) ──

const LANG_BY_EXT: Record<string, string> = {
  py: 'python', js: 'javascript', jsx: 'javascript', mjs: 'javascript',
  ts: 'typescript', tsx: 'typescript', vue: 'xml', html: 'xml', xml: 'xml', svg: 'xml',
  json: 'json', jsonc: 'json', md: 'markdown', css: 'css', scss: 'scss',
  sh: 'bash', bash: 'bash', zsh: 'bash', yaml: 'yaml', yml: 'yaml',
  toml: 'ini', ini: 'ini', sql: 'sql', go: 'go', rs: 'rust', java: 'java',
  c: 'c', h: 'c', cpp: 'cpp', hpp: 'cpp', cs: 'csharp', rb: 'ruby',
  php: 'php', swift: 'swift', kt: 'kotlin', dockerfile: 'dockerfile',
  lua: 'lua', r: 'r', dart: 'dart', scala: 'scala', perl: 'perl',
}

function detectLang(name: string): string | null {
  const ext = name.split('.').pop()?.toLowerCase() ?? ''
  return LANG_BY_EXT[ext] ?? null
}

const highlighted = computed(() => {
  const lang = detectLang(selectedFile.value?.name ?? '')
  if (lang && hljs.getLanguage(lang)) {
    return hljs.highlight(content.value, { language: lang }).value
  }
  return hljs.highlightAuto(content.value).value
})

// ── file operations ──

function rootFor(path: string): RootInfo | undefined {
  let best: string | null = null
  for (const p of Object.keys(props.rootInfo)) {
    if (path.startsWith(p) && (best === null || p.length > best.length)) best = p
  }
  return best ? props.rootInfo[best] : undefined
}

// Apply the git state of the open file's workspace root. Called when the file
// opens and again when root info arrives late (the sidebar tree may still be
// loading when a file is clicked).
function refreshGitState() {
  if (!selectedFile.value) return
  const info = rootFor(selectedFile.value.path)
  if (!info) return
  rootIsGit.value = info.isGit
  branches.value = info.branches
  // The backend resolves the workspace's own default diff base (main/master/
  // trunk/remote HEAD); adopt it so tree highlighting and the diff view agree.
  if (rootIsGit.value && info.base !== props.base) {
    emit('update:base', info.base)
  }
  if (!rootIsGit.value && view.value === 'diff') {
    view.value = 'view'
  }
}

watch(() => props.rootInfo, refreshGitState, { deep: true })

async function openFile(f: OpenFilePayload) {
  if (view.value === 'edit' && dirty.value && !confirm('放弃未保存的修改？')) return
  selectedFile.value = f
  error.value = ''
  diffRows.value = []
  savedTick.value = false
  if (f.status === 'deleted') {
    // A deleted file has no content or diff to show.
    if (view.value !== 'view') view.value = 'view'
    return
  }
  if (isImage.value) {
    // Pictures are shown in the image view only: the text endpoints would
    // refuse them anyway. The <img> load handler fits the picture to the pane.
    view.value = 'view'
    imageNatural.value = { w: 0, h: 0 }
    imageZoom.value = 1
    imageVersion.value++
    return
  }
  // Markdown files always land on preview; any other file keeps the current
  // view mode and only falls back to plain view when it cannot support it.
  if (isMarkdown.value) view.value = 'preview'
  else if (view.value === 'preview') view.value = 'view'
  const prevBase = props.base
  refreshGitState()
  const baseChanged = props.base !== prevBase
  if (view.value === 'diff') {
    // Load the content too so switching to view/edit later shows it
    // instantly; when the base changed, the base watcher reloads the diff.
    const tasks: Promise<void>[] = [loadContent(f.path)]
    if (!baseChanged) tasks.push(loadDiff())
    await Promise.all(tasks)
  } else {
    await loadContent(f.path)
  }
  // Content re-rendered (v-html) with the new file; re-typeset when previewing.
  if (view.value === 'preview') nextTick(() => typesetPreview())
}

// `quiet` is used by the background refresh below: the content is re-fetched
// without flashing the loading placeholder.
async function loadContent(path: string, quiet = false) {
  if (!quiet) loading.value = true
  try {
    const res = await getFileContent(props.sessionId, path)
    content.value = res.content
    editContent.value = res.content
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    if (!quiet) loading.value = false
  }
}

function switchView(v: 'view' | 'diff' | 'edit' | 'preview') {
  if (v === view.value) return
  // A picture has nothing to diff or edit.
  if (isImage.value && v !== 'view') return
  if (view.value === 'edit' && dirty.value && !confirm('放弃未保存的修改？')) return
  view.value = v
  if (v === 'edit') {
    nextTick(() => editorRef.value?.focus())
  } else if (v === 'diff') {
    loadDiff()
  } else if (v === 'preview') {
    // 等 v-html 把渲染后的 markdown 写入 DOM 再 typeset，且只 typeset 预览
    // 元素本身（见 typesetPreview 注释）。
    nextTick(() => typesetPreview())
  }
}

async function loadDiff(quiet = false) {
  if (!selectedFile.value) return
  if (!quiet) {
    diffLoading.value = true
    error.value = ''
  }
  try {
    const res = await getFileDiff(props.sessionId, selectedFile.value.path, props.base)
    diffRows.value = res.rows
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
    diffRows.value = []
  } finally {
    if (!quiet) diffLoading.value = false
  }
}

watch(() => props.base, () => {
  if (view.value === 'diff') loadDiff()
})

// The agent may have rewritten the open file behind our back (edit/write, or
// a script it ran through bash). Follow the workspace refresh tick to reload
// the content and diff of the file on screen. An editor buffer with unsaved
// changes is never clobbered.
const { state } = useStore()
let fsRefreshTimer: ReturnType<typeof setTimeout> | null = null
watch(
  () => state.fsRefreshTick,
  () => {
    if (fsRefreshTimer) clearTimeout(fsRefreshTimer)
    fsRefreshTimer = setTimeout(() => void reloadOpenFile(), 500)
  },
)

async function reloadOpenFile() {
  const f = selectedFile.value
  if (!f || f.status === 'deleted') return
  if (view.value === 'edit' && dirty.value) return
  if (isImage.value) {
    imageVersion.value++
    return
  }
  const tasks: Promise<void>[] = [loadContent(f.path, true)]
  if (view.value === 'diff') tasks.push(loadDiff(true))
  await Promise.all(tasks)
  if (view.value === 'preview') nextTick(() => typesetPreview())
}

async function save() {
  if (!selectedFile.value) return
  saving.value = true
  error.value = ''
  try {
    await saveFile(props.sessionId, selectedFile.value.path, editContent.value)
    content.value = editContent.value
    diffRows.value = []
    view.value = 'view'
    savedTick.value = true
    setTimeout(() => { savedTick.value = false }, 2500)
    emit('file-saved', dirname(selectedFile.value.path))
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    saving.value = false
  }
}

function cancelEdit() {
  if (dirty.value && !confirm('放弃未保存的修改？')) return
  editContent.value = content.value
  view.value = 'view'
}

function dirname(path: string): string {
  const idx = path.lastIndexOf('/')
  return idx > 0 ? path.slice(0, idx) : path
}

function tryClose() {
  if (view.value === 'edit' && dirty.value && !confirm('放弃未保存的修改？')) return
  emit('close')
}
</script>

<style scoped>
.fm {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  flex: 1;
}
.fm-topbar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  background: var(--bg-panel);
  border-bottom: 1px solid var(--border);
  flex-shrink: 0;
}
.fm-back {
  background: var(--bg-widget);
  color: var(--text);
  border: none;
  border-radius: 3px;
  padding: 4px 10px;
  cursor: pointer;
  font-size: 12px;
  flex-shrink: 0;
}
.fm-back:hover {
  background: var(--bg-widget-hover);
}
.fm-filepath {
  font-size: 12px;
  color: var(--text);
  font-family: ui-monospace, 'Cascadia Code', monospace;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.fm-saved {
  font-size: 11px;
  color: var(--success);
  flex-shrink: 0;
}
.fm-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-left: auto;
  flex-shrink: 0;
}
.fm-vs {
  font-size: 12px;
  color: var(--text-muted);
  white-space: nowrap;
}
.fm-base {
  background: var(--bg-widget);
  color: var(--text);
  border: 1px solid var(--border-widget);
  border-radius: 3px;
  padding: 3px 10px;
  cursor: pointer;
  font-size: 12px;
  font-family: inherit;
}
.fm-base:hover {
  background: var(--bg-widget-hover);
}
/* View tabs: a joined segmented control, the active view stands out. */
.fm-tabs {
  display: flex;
  border: 1px solid var(--border-widget);
  border-radius: 3px;
  overflow: hidden;
}
.fm-tabs button {
  background: var(--bg-inset);
  color: var(--text);
  border: none;
  border-left: 1px solid var(--border-widget);
  padding: 3px 12px;
  cursor: pointer;
  font-size: 12px;
  font-family: inherit;
}
.fm-tabs button:first-child {
  border-left: none;
}
.fm-tabs button:hover:not(:disabled):not(.active) {
  background: var(--bg-widget);
}
.fm-tabs button.active {
  background: var(--accent);
  color: var(--text-contrast);
  font-weight: 600;
}
.fm-tabs button:disabled {
  opacity: 0.5;
  cursor: default;
}
.fm-actions .fm-primary {
  background: var(--accent);
  border: 1px solid var(--accent);
  color: var(--text-contrast);
  border-radius: 3px;
  padding: 3px 10px;
  cursor: pointer;
  font-size: 12px;
  font-family: inherit;
}
.fm-actions .fm-primary:hover:not(:disabled) {
  background: var(--accent-hover);
}
.fm-actions .fm-primary:disabled {
  opacity: 0.5;
  cursor: default;
}
.fm-actions .fm-cancel {
  background: var(--bg-widget);
  color: var(--text);
  border: 1px solid var(--border-widget);
  border-radius: 3px;
  padding: 3px 10px;
  cursor: pointer;
  font-size: 12px;
  font-family: inherit;
}
.fm-actions .fm-cancel:hover {
  background: var(--bg-widget-hover);
}
.fm-body {
  flex: 1;
  min-height: 0;
}
.fm-content {
  height: 100%;
  overflow: auto;
  background: var(--bg);
  min-width: 0;
}
.fm-empty {
  padding: 24px 16px;
  color: var(--text-ghost);
  font-size: 13px;
}
.fm-error {
  padding: 8px 16px;
  background: var(--danger-wash);
  color: var(--danger-text);
  font-size: 12px;
  border-bottom: 1px solid var(--danger-border);
}
.fm-code {
  margin: 0;
  padding: 12px 16px;
  font-size: 13px;
  line-height: 1.6;
  tab-size: 4;
}
.fm-code code {
  font-family: ui-monospace, 'Cascadia Code', monospace;
  background: transparent;
}
.fm-preview {
  padding: 12px 16px;
  font-size: 14px;
}
.fm-image {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
}
.fm-image-tools {
  display: flex;
  align-items: center;
  gap: 4px;
  padding: 6px 12px;
  background: var(--bg-panel);
  border-bottom: 1px solid var(--border);
  flex-shrink: 0;
}
.fm-image-tools button {
  background: var(--bg-widget);
  color: var(--text);
  border: none;
  border-radius: 3px;
  padding: 3px 9px;
  cursor: pointer;
  font-size: 12px;
  font-family: inherit;
  min-width: 26px;
}
.fm-image-tools button:hover {
  background: var(--bg-widget-hover);
}
.fm-image-zoom {
  min-width: 56px;
  font-variant-numeric: tabular-nums;
}
.fm-image-pan {
  flex: 1;
  min-height: 0;
  overflow: auto;
  padding: 12px 16px;
  cursor: grab;
  touch-action: none;
  user-select: none;
}
.fm-image-pan.panning {
  cursor: grabbing;
}
.fm-image-pan img {
  display: block;
  margin: 0 auto;
  height: auto;
  max-width: none;
}
.fm-editor {
  width: 100%;
  height: 100%;
  box-sizing: border-box;
  background: var(--bg);
  color: var(--text-bright);
  border: none;
  outline: none;
  resize: none;
  padding: 12px 16px;
  font-family: ui-monospace, 'Cascadia Code', monospace;
  font-size: 13px;
  line-height: 1.6;
  tab-size: 4;
}
</style>
