<template>
  <span class="status-badges">
    <span class="status-badge" :class="statusClass" :title="title">{{ label }}</span>
    <span v-if="attention" class="status-badge attention" :title="`attention: ${attention}`">
      {{ attention }}
    </span>
  </span>
</template>

<script setup lang="ts">
import { computed } from 'vue'

const props = defineProps<{
  status: string
  reviewResult?: string | null
  attention?: string | null
}>()

const statusClass = computed(() => (props.status || '').toLowerCase())

// A closed review WI keeps saying CLS; the verdict rides in the label.
const label = computed(() => {
  if (props.status === 'CLS' && props.reviewResult) {
    return props.reviewResult === 'passed' ? 'CLS ✓' : 'CLS ✗'
  }
  return props.status
})

const STATUS_NAMES: Record<string, string> = {
  ASN: 'assigned',
  WRK: 'working',
  CLS: 'closed',
  CAN: 'cancelled',
}

const title = computed(() => {
  if (props.status === 'CLS' && props.reviewResult) return `closed · review ${props.reviewResult}`
  return STATUS_NAMES[props.status] ?? props.status
})
</script>

<style scoped>
.status-badges {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.status-badge {
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.03em;
  padding: 1px 5px;
  border-radius: 2px;
  white-space: nowrap;
  background: var(--bg-widget);
  color: var(--text-faint);
}
.status-badge.wrk {
  background: var(--chip-green-bg);
  color: var(--success);
  animation: wbs-breathe 2.4s ease-in-out infinite;
}
.status-badge.cls {
  background: var(--chip-blue-bg);
  color: var(--accent-soft);
}
.status-badge.can {
  background: var(--chip-red-bg);
  color: var(--danger-text);
}
.status-badge.attention {
  background: var(--chip-amber-bg);
  color: var(--amber);
}
@keyframes wbs-breathe {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.45;
  }
}
</style>
