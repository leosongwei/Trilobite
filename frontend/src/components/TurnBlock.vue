<template>
  <div class="turn-block">
    <ThinkingBlock
      v-if="turn.thinking"
      :content="turn.thinking"
      :live="live"
    />
    <div
      v-if="turn.text"
      class="message assistant markdown-body"
      v-html="renderedText"
    ></div>
    <ToolEntry
      v-for="(tool, idx) in turn.tools"
      :key="idx"
      :tool="tool"
      :latest="latest"
    />
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { TurnItem } from '../types'
import ThinkingBlock from './ThinkingBlock.vue'
import ToolEntry from './ToolEntry.vue'
import { renderMarkdown } from '../utils/markdown'
import { sessionTmpImageSrc } from '../api'
import { useStore } from '../store'

const props = defineProps<{ turn: TurnItem; streaming?: boolean; live?: boolean; latest?: boolean }>()

const { state } = useStore()

// Markdown images the model points at its scratch dir (`/tmp/chart.png`) are
// served from the session's tmp endpoint; other targets stay as written.
const renderedText = computed(() =>
  renderMarkdown(props.turn.text, {
    imageSrc: (src) => sessionTmpImageSrc(state.currentSession, src),
  }),
)
</script>
