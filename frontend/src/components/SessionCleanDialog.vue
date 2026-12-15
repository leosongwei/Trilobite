<template>
  <div v-if="open" class="clean-overlay" @click.self="close">
    <div class="clean-dialog">
      <div class="clean-header">
        <span class="clean-title">Session clean</span>
        <button class="clean-close" title="关闭" @click="close"><span class="ms ms-close"></span></button>
      </div>
      <div class="clean-body">
        <div class="clean-usage">
          <span>Session file total disk usage:</span>
          <span v-if="usage === null" class="clean-usage-value busy">Calculating…</span>
          <span v-else-if="usageError" class="clean-usage-value error">Unavailable</span>
          <span v-else class="clean-usage-value">{{ formatBytes(usage) }}</span>
        </div>
        <div class="clean-row">
          <label for="clean-amount">Remove sessions older than:</label>
          <div class="clean-controls">
            <input
              id="clean-amount"
              v-model="amountText"
              class="clean-amount"
              type="number"
              min="1"
              step="1"
            />
            <select v-model="unit" class="clean-unit">
              <option value="day">{{ amount === 1 ? 'day' : 'days' }}</option>
              <option value="month">{{ amount === 1 ? 'month' : 'months' }}</option>
            </select>
          </div>
        </div>
        <p v-if="error" class="clean-error">{{ error }}</p>
        <p v-if="result" class="clean-result">{{ result }}</p>
      </div>
      <div class="clean-footer">
        <button class="clean-btn primary" :disabled="amount === null || busy" @click="confirming = true">
          Remove
        </button>
      </div>
      <div v-if="confirming" class="clean-confirm-overlay" @click.self="confirming = false">
        <div class="clean-confirm">
          <div class="clean-confirm-title">Irreversible operation</div>
          <p class="clean-confirm-text">
            Every session with no activity in the last {{ amount }} {{ amount === 1 ? unit : unit + 's' }}
            will be permanently deleted, along with its history, images and subagent sessions.
            This cannot be undone.
          </p>
          <div class="clean-confirm-actions">
            <button class="clean-btn secondary" :disabled="busy" @click="confirming = false">Cancel</button>
            <button class="clean-btn danger" :disabled="busy" @click="doRemove">
              {{ busy ? 'Removing…' : 'Delete permanently' }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import * as api from '../api'
import { useStore } from '../store'

const props = defineProps<{ open: boolean }>()
const emit = defineEmits<{ close: [] }>()

const { cleanupSessions } = useStore()

// null while the child process is still walking the sessions directory.
const usage = ref<number | null>(null)
const usageError = ref(false)
const amountText = ref('30')
const unit = ref<'day' | 'month'>('day')
const busy = ref(false)
const confirming = ref(false)
const error = ref('')
const result = ref('')
// Guards against a stale disk-usage answer landing after a reopen.
let usageSeq = 0

const amount = computed(() => {
  const n = Number(amountText.value)
  return Number.isInteger(n) && n >= 1 ? n : null
})

function close() {
  emit('close')
}

function formatBytes(bytes: number): string {
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let value = bytes
  let i = 0
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024
    i++
  }
  return `${i === 0 ? value : value.toFixed(2)} ${units[i]}`
}

async function loadUsage() {
  usage.value = null
  usageError.value = false
  const seq = ++usageSeq
  try {
    const res = await api.getSessionsDiskUsage()
    if (seq !== usageSeq) return
    usage.value = res.bytes
  } catch {
    if (seq !== usageSeq) return
    usageError.value = true
  }
}

async function doRemove() {
  const n = amount.value
  if (n === null) return
  busy.value = true
  error.value = ''
  try {
    const res = await cleanupSessions(n, unit.value)
    result.value =
      (res.removed.length
        ? `Removed ${res.removed.length} session${res.removed.length === 1 ? '' : 's'}.`
        : 'No sessions removed.') + (res.skipped ? ` Skipped ${res.skipped} in use.` : '')
    confirming.value = false
    await loadUsage()
  } catch (e) {
    confirming.value = false
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    busy.value = false
  }
}

// Every open re-computes the total in a fresh child process.
watch(
  () => props.open,
  (open) => {
    if (!open) return
    error.value = ''
    result.value = ''
    confirming.value = false
    busy.value = false
    loadUsage()
  },
  { immediate: true },
)
</script>

<style scoped>
.clean-overlay {
  position: fixed;
  inset: 0;
  background: var(--overlay);
  z-index: 1000;
  display: flex;
  align-items: center;
  justify-content: center;
}
.clean-dialog {
  position: relative;
  width: 380px;
  max-width: 90vw;
  background: var(--bg-panel);
  border: 1px solid var(--border);
  border-radius: 6px;
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.5);
  color: var(--text);
  font-size: 13px;
}
.clean-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 12px;
  border-bottom: 1px solid var(--border);
}
.clean-title {
  font-weight: 600;
}
.clean-close {
  background: none;
  border: none;
  color: var(--text-muted);
  font-size: 16px;
  line-height: 1;
  cursor: pointer;
  padding: 0 2px;
}
.clean-close:hover {
  color: var(--text);
}
.clean-body {
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.clean-usage {
  display: flex;
  gap: 6px;
  align-items: baseline;
  flex-wrap: wrap;
}
.clean-usage-value {
  font-weight: 600;
  color: var(--text);
}
.clean-usage-value.busy {
  color: var(--text-muted);
  font-weight: 400;
  font-style: italic;
}
.clean-usage-value.error {
  color: var(--danger-text);
}
.clean-row {
  /* Label on its own line; amount + unit always share one line below it. */
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.clean-controls {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: nowrap;
}
.clean-amount {
  flex-shrink: 0;
  width: 64px;
  padding: 3px 6px;
  background: var(--bg-widget);
  border: 1px solid var(--border);
  border-radius: 3px;
  color: var(--text);
  font-family: inherit;
  font-size: 13px;
}
.clean-unit {
  flex-shrink: 0;
  padding: 3px 4px;
  background: var(--bg-widget);
  border: 1px solid var(--border);
  border-radius: 3px;
  color: var(--text);
  font-family: inherit;
  font-size: 13px;
}
.clean-error {
  color: var(--danger-text);
  font-size: 12px;
  margin: 0;
}
.clean-result {
  color: var(--text-muted);
  font-size: 12px;
  margin: 0;
}
.clean-footer {
  display: flex;
  justify-content: flex-end;
  padding: 10px 12px;
  border-top: 1px solid var(--border);
}
.clean-btn {
  padding: 4px 12px;
  border: none;
  border-radius: 3px;
  font-family: inherit;
  font-size: 12px;
  cursor: pointer;
}
.clean-btn:disabled {
  opacity: 0.5;
  cursor: default;
}
.clean-btn.primary {
  background: var(--accent);
  color: var(--text-contrast);
}
.clean-btn.primary:hover:not(:disabled) {
  background: var(--accent-hover);
}
.clean-btn.secondary {
  background: var(--bg-widget);
  color: var(--text);
  border: 1px solid var(--border);
}
.clean-btn.danger {
  background: var(--danger);
  color: var(--text-contrast);
}
.clean-btn.danger:hover:not(:disabled) {
  background: var(--danger-hover);
}
.clean-confirm-overlay {
  position: absolute;
  inset: 0;
  background: var(--overlay);
  border-radius: 6px;
  display: flex;
  align-items: center;
  justify-content: center;
}
.clean-confirm {
  width: 300px;
  max-width: 88%;
  padding: 14px;
  background: var(--bg-panel);
  border: 1px solid var(--border);
  border-radius: 6px;
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.5);
}
.clean-confirm-title {
  font-weight: 600;
  color: var(--danger-text);
  margin-bottom: 8px;
}
.clean-confirm-text {
  margin: 0 0 12px;
  line-height: 1.5;
}
.clean-confirm-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
</style>
