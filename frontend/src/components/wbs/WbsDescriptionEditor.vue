<template>
  <div class="desc-editor">
    <textarea
      ref="textarea"
      class="textarea"
      :value="modelValue"
      :rows="rows"
      :maxlength="maxlength"
      :placeholder="placeholder"
      @input="onInput"
      @paste="onPaste"
    ></textarea>
    <div class="desc-bar">
      <input
        ref="fileInput"
        type="file"
        accept="image/*"
        multiple
        style="display: none"
        @change="onFileSelect"
      />
      <button
        type="button"
        class="desc-btn"
        :disabled="uploading"
        title="Upload an image and insert it at the end of the description"
        @click="fileInput?.click()"
      >
        <span class="ms ms-attach-file"></span> Image
      </button>
      <span v-if="uploading" class="desc-hint">uploading…</span>
      <div v-if="images.length" class="desc-images">
        <div v-for="img in images" :key="img.filename" class="desc-image">
          <img
            class="desc-thumb"
            :src="fileUrl(img.filename)"
            :alt="img.name"
            :title="img.name || img.filename"
            @click="lightbox = fileUrl(img.filename)"
          />
          <button
            type="button"
            class="desc-name"
            :title="`${img.filename} — click to enlarge`"
            @click="lightbox = fileUrl(img.filename)"
          >
            {{ img.name || img.filename }}
          </button>
          <button
            type="button"
            class="desc-x"
            title="Remove this image (and its markdown snippet) from the description"
            @click="removeImage(img.filename)"
          >
            <span class="ms ms-close"></span>
          </button>
        </div>
      </div>
    </div>
    <div v-if="error" class="desc-error">{{ error }}</div>
    <WbsLightbox :src="lightbox" @close="lightbox = null" />
  </div>
</template>

<script setup lang="ts">
import { nextTick, ref } from 'vue'
import type { WbsImage } from '../../types'
import { uploadWbsFile, wbsFileUrl } from '../../api'
import { readFileAsDataURL } from '../../utils/images'
import WbsLightbox from './WbsLightbox.vue'
import { stripImageSnippets } from './descriptionImages'

const props = withDefaults(
  defineProps<{
    modelValue: string
    /** Images attached to the WI (the same list the item carries). */
    images: WbsImage[]
    rows?: number
    maxlength?: number
    placeholder?: string
  }>(),
  { rows: 4, maxlength: 2000, placeholder: 'Description' },
)

const emit = defineEmits<{
  'update:modelValue': [value: string]
  'update:images': [value: WbsImage[]]
}>()

const textarea = ref<HTMLTextAreaElement | null>(null)
const fileInput = ref<HTMLInputElement | null>(null)
const uploading = ref(false)
const error = ref('')
const lightbox = ref<string | null>(null)

function fileUrl(filename: string): string {
  return wbsFileUrl(filename)
}

function onInput(event: Event) {
  emit('update:modelValue', (event.target as HTMLTextAreaElement).value)
}

/** Number for the next inserted snippet: one past the highest `image N`. */
function nextImageNumber(): number {
  let max = 0
  for (const img of props.images) {
    const m = /^image\s+(\d+)$/i.exec((img.name || '').trim())
    if (m) max = Math.max(max, Number(m[1]))
  }
  return Math.max(max, props.images.length) + 1
}

interface Uploaded {
  filename: string
  path: string
  name: string
}

async function uploadFiles(files: File[]): Promise<Uploaded[]> {
  const out: Uploaded[] = []
  let index = nextImageNumber()
  for (const file of files) {
    const dataUrl = await readFileAsDataURL(file)
    const stored = await uploadWbsFile({
      mime_type: file.type || 'image/png',
      data_url: dataUrl,
      original_name: file.name || '',
    })
    const name = `image ${index++}`
    out.push({ filename: stored.filename, path: stored.path, name })
  }
  return out
}

function attach(images: WbsImage[], uploaded: Uploaded[]) {
  emit('update:images', [...images, ...uploaded.map(({ filename, name }) => ({ filename, name }))])
}

async function onPaste(event: ClipboardEvent) {
  const items = event.clipboardData?.items
  if (!items) return
  const files: File[] = []
  for (const item of items) {
    if (item.kind === 'file' && item.type.startsWith('image/')) {
      const file = item.getAsFile()
      if (file) files.push(file)
    }
  }
  if (!files.length) return
  event.preventDefault()
  // The caret position as it was at paste time: the upload is async and the
  // user may click elsewhere while it runs.
  const el = textarea.value
  const value = props.modelValue
  const start = el?.selectionStart ?? value.length
  const end = el?.selectionEnd ?? value.length
  error.value = ''
  uploading.value = true
  try {
    const uploaded = await uploadFiles(files)
    const inserted = uploaded.map((u) => `![${u.name}](${u.path})`).join('\n')
    attach(props.images, uploaded)
    emit('update:modelValue', value.slice(0, start) + inserted + value.slice(end))
    await nextTick()
    el?.focus()
    const caret = start + inserted.length
    el?.setSelectionRange(caret, caret)
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    uploading.value = false
  }
}

function onFileSelect(event: Event) {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  if (files.length) void addAtEnd(files)
}

/** Images added through the button go to the bottom of the description. */
async function addAtEnd(files: File[]) {
  error.value = ''
  uploading.value = true
  try {
    const uploaded = await uploadFiles(files)
    const inserted = uploaded.map((u) => `![${u.name}](${u.path})`).join('\n')
    attach(props.images, uploaded)
    const body = props.modelValue.replace(/\s+$/, '')
    emit('update:modelValue', body ? `${body}\n${inserted}` : inserted)
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    uploading.value = false
  }
}

/** Detach the image and drop its markdown snippet, whatever its caption became. */
function removeImage(filename: string) {
  emit(
    'update:images',
    props.images.filter((img) => img.filename !== filename),
  )
  emit('update:modelValue', stripImageSnippets(props.modelValue, [filename]))
}
</script>

<style scoped>
.desc-editor {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.textarea {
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
.textarea:focus {
  outline: none;
  border-color: var(--accent-focus);
}
.desc-bar {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.desc-btn {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  background: var(--bg-widget);
  border: 1px solid var(--border-widget);
  color: var(--text);
  border-radius: 3px;
  padding: 3px 8px;
  font-size: 11px;
  font-family: inherit;
  cursor: pointer;
}
.desc-btn:hover:not(:disabled) {
  background: var(--bg-widget-hover);
}
.desc-btn .ms {
  font-size: 14px;
}
.desc-hint {
  font-size: 11px;
  color: var(--text-dim);
}
.desc-images {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.desc-image {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  background: var(--bg-widget);
  border: 1px solid var(--border-widget);
  border-radius: 3px;
  padding: 2px 4px;
  max-width: 240px;
}
.desc-thumb {
  width: 22px;
  height: 22px;
  object-fit: cover;
  border-radius: 2px;
  cursor: zoom-in;
  flex: none;
}
.desc-name {
  background: transparent;
  border: none;
  padding: 0;
  color: var(--text);
  font-size: 11px;
  font-family: inherit;
  cursor: zoom-in;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.desc-name:hover {
  color: var(--text-bright);
  text-decoration: underline;
}
.desc-x {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: transparent;
  border: none;
  padding: 0;
  color: var(--text-dim);
  cursor: pointer;
  flex: none;
}
.desc-x:hover {
  color: var(--text-bright);
}
.desc-x .ms {
  font-size: 14px;
}
.desc-error {
  font-size: 11px;
  color: var(--danger-text);
}
</style>
