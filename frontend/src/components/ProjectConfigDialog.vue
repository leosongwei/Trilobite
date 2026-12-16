<template>
  <div v-if="open" class="projcfg-overlay" @click.self="close">
    <div class="projcfg-dialog">
      <div class="projcfg-header">
        <span class="projcfg-title">Project configuration</span>
        <button class="projcfg-close" title="关闭" @click="close"><span class="ms ms-close"></span></button>
      </div>
      <div class="projcfg-body">
        <label class="projcfg-row">
          <span class="projcfg-label">Name:</span>
          <input
            v-model="name"
            class="projcfg-input"
            type="text"
            placeholder="Project name"
            @keydown.enter="save"
            @keydown.esc="close"
          />
        </label>
        <label class="projcfg-row">
          <span class="projcfg-label">Working directory:</span>
          <input
            v-model="workingDir"
            class="projcfg-input"
            type="text"
            placeholder="/home/user/project"
            @keydown.enter="save"
            @keydown.esc="close"
          />
        </label>
        <div class="projcfg-dirs">
          <span class="projcfg-label">Secondary directories:</span>
          <span class="projcfg-hint">
            Extra directories granted to every session in this project; listed in the
            prompt as the project's secondary directories.
          </span>
          <div v-for="(_, i) in dirs" :key="i" class="projcfg-dir-row">
            <input
              v-model="dirs[i]"
              class="projcfg-input"
              type="text"
              placeholder="/path/to/extra/dir"
              @keydown.enter="save"
              @keydown.esc="close"
            />
            <button class="projcfg-dir-remove" type="button" title="Remove directory" @click="removeDir(i)">
              <span class="ms ms-close"></span>
            </button>
          </div>
          <button class="projcfg-add" type="button" @click="addDir">
            <span class="ms ms-add"></span> Add directory
          </button>
        </div>
        <p v-if="error" class="projcfg-error">{{ error }}</p>
      </div>
      <div class="projcfg-footer">
        <button class="projcfg-btn secondary" :disabled="busy" @click="close">Cancel</button>
        <button
          class="projcfg-btn primary"
          :disabled="busy || !name.trim() || !workingDir.trim()"
          @click="save"
        >{{ busy ? 'Saving…' : 'Save' }}</button>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, watch } from 'vue'
import { useStore } from '../store'
import type { Project } from '../types'

const props = defineProps<{ open: boolean; project: Project | null }>()
const emit = defineEmits<{ close: [] }>()

const { updateProject } = useStore()

const name = ref('')
const workingDir = ref('')
const dirs = ref<string[]>([])
const busy = ref(false)
const error = ref('')

function close() {
  emit('close')
}

function addDir() {
  dirs.value.push('')
}

function removeDir(i: number) {
  dirs.value.splice(i, 1)
}

async function save() {
  const project = props.project
  if (!project || busy.value) return
  const trimmedName = name.value.trim()
  const trimmedDir = workingDir.value.trim()
  if (!trimmedName || !trimmedDir) return
  busy.value = true
  error.value = ''
  try {
    await updateProject(project.id, {
      name: trimmedName,
      working_dir: trimmedDir,
      additional_dirs: dirs.value.map((d) => d.trim()).filter(Boolean),
    })
    close()
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    busy.value = false
  }
}

// Seed the draft from the project each time the panel opens (or the target
// changes while it is open), discarding any unsaved edits.
watch(
  () => [props.open, props.project] as const,
  ([open, project]) => {
    if (!open || !project) return
    name.value = project.name
    workingDir.value = project.working_dir
    dirs.value = [...(project.additional_dirs ?? [])]
    error.value = ''
    busy.value = false
  },
  { immediate: true },
)
</script>

<style scoped>
.projcfg-overlay {
  position: fixed;
  inset: 0;
  background: var(--overlay);
  z-index: 1000;
  display: flex;
  align-items: center;
  justify-content: center;
}
.projcfg-dialog {
  width: 420px;
  max-width: 92vw;
  max-height: 86vh;
  overflow-y: auto;
  background: var(--bg-panel);
  border: 1px solid var(--border);
  border-radius: 6px;
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.5);
  color: var(--text);
  font-size: 13px;
}
.projcfg-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 12px;
  border-bottom: 1px solid var(--border);
}
.projcfg-title {
  font-weight: 600;
}
.projcfg-close {
  background: none;
  border: none;
  color: var(--text-muted);
  font-size: 16px;
  line-height: 1;
  cursor: pointer;
  padding: 0 2px;
}
.projcfg-close:hover {
  color: var(--text);
}
.projcfg-body {
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.projcfg-row {
  display: flex;
  align-items: center;
  gap: 8px;
}
.projcfg-label {
  flex-shrink: 0;
  color: var(--text-muted);
  font-size: 12px;
  min-width: 128px;
}
.projcfg-row .projcfg-label {
  min-width: 112px;
}
.projcfg-input {
  flex: 1;
  min-width: 0;
  padding: 4px 6px;
  background: var(--bg-widget);
  border: 1px solid var(--border);
  border-radius: 3px;
  color: var(--text);
  font-family: inherit;
  font-size: 13px;
}
.projcfg-input:focus {
  outline: none;
  border-color: var(--accent-focus);
}
.projcfg-dirs {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.projcfg-hint {
  color: var(--text-muted);
  font-size: 11px;
  line-height: 1.4;
}
.projcfg-dir-row {
  display: flex;
  align-items: center;
  gap: 4px;
}
.projcfg-dir-remove {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  padding: 0;
  background: var(--red-btn-bg);
  color: var(--text-contrast);
  font-size: 12px;
  line-height: 1;
  border: none;
  border-radius: 3px;
  cursor: pointer;
  flex-shrink: 0;
}
.projcfg-dir-remove:hover {
  background: var(--red-btn-hover);
}
.projcfg-add {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  align-self: flex-start;
  padding: 3px 8px;
  background: var(--bg-widget);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 3px;
  font-family: inherit;
  font-size: 12px;
  cursor: pointer;
}
.projcfg-add:hover {
  background: var(--bg-widget-hover);
}
.projcfg-error {
  color: var(--danger-text);
  font-size: 12px;
  margin: 0;
}
.projcfg-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  padding: 10px 12px;
  border-top: 1px solid var(--border);
}
.projcfg-btn {
  padding: 4px 12px;
  border: none;
  border-radius: 3px;
  font-family: inherit;
  font-size: 12px;
  cursor: pointer;
}
.projcfg-btn:disabled {
  opacity: 0.5;
  cursor: default;
}
.projcfg-btn.primary {
  background: var(--accent);
  color: var(--text-contrast);
}
.projcfg-btn.primary:hover:not(:disabled) {
  background: var(--accent-hover);
}
.projcfg-btn.secondary {
  background: var(--bg-widget);
  color: var(--text);
  border: 1px solid var(--border);
}
</style>
