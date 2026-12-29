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
      @click="onTextClick"
    ></div>
    <ToolEntry
      v-for="(tool, idx) in turn.tools"
      :key="idx"
      :tool="tool"
      :latest="latest"
    />
    <div v-if="zoomed" class="image-zoom" @click="zoomed = null">
      <img :src="zoomed" @click.stop />
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import type { TurnItem } from '../types'
import ThinkingBlock from './ThinkingBlock.vue'
import ToolEntry from './ToolEntry.vue'
import { renderMarkdown } from '../utils/markdown'
import { sessionImageSrc, sessionImageUrl } from '../api'
import { useStore } from '../store'

const props = defineProps<{ turn: TurnItem; streaming?: boolean; live?: boolean; latest?: boolean }>()

const { state } = useStore()

// A picture the model points at (`/tmp/chart.png` in the session scratch dir,
// or a workspace file) is served from the session's image store when the turn
// archived it (the mapping `imageRefs` was recorded at commit time, so the
// picture is the one that belonged to this reply even if the path was
// overwritten later); otherwise it falls back to the session's image endpoint,
// and a target the browser can load itself stays as written.
const renderedText = computed(() =>
  renderMarkdown(props.turn.text, {
    imageSrc: (src) => {
      const archived = props.turn.imageRefs?.[src.trim()]
      if (archived && state.currentSession) return sessionImageUrl(state.currentSession, archived)
      return sessionImageSrc(state.currentSession, src)
    },
  }),
)

// A picture in the reply is capped to half the chat box (see `style.css`), so
// clicking one opens it large; the overlay closes on any click.
const zoomed = ref<string | null>(null)

function onTextClick(event: MouseEvent) {
  const target = event.target as HTMLElement | null
  if (target?.tagName === 'IMG') zoomed.value = target.getAttribute('src')
}
</script>

<style scoped>
.image-zoom {
  position: fixed;
  inset: 0;
  z-index: 1000;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(0, 0, 0, 0.85);
  cursor: zoom-out;
}
.image-zoom img {
  max-width: 90vw;
  max-height: 90vh;
  object-fit: contain;
  border-radius: 6px;
  cursor: default;
}
</style>
