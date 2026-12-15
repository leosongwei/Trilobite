<template>
  <div v-if="src" class="lightbox" @click.self="emit('close')">
    <button class="lightbox-close" title="Close" @click="emit('close')">
      <span class="ms ms-close"></span>
    </button>
    <img class="lightbox-img" :src="src" />
  </div>
</template>

<script setup lang="ts">
/** Full-screen image view for WI description images (click outside / ✕ closes). */
defineProps<{ src: string | null }>()
const emit = defineEmits<{ close: [] }>()
</script>

<style scoped>
.lightbox {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.85);
  z-index: 1000;
  display: flex;
  align-items: center;
  justify-content: center;
}
.lightbox-close {
  position: absolute;
  top: 16px;
  right: 16px;
  background: transparent;
  border: none;
  color: #ffffff; /* stays white in every theme: it sits on the dark overlay */
  font-size: 24px;
  cursor: pointer;
  line-height: 1;
}
.lightbox-img {
  max-width: 90vw;
  max-height: 90vh;
  object-fit: contain;
  border-radius: 6px;
}
</style>
