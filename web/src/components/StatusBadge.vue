<script setup lang="ts">
import { computed } from 'vue'

const props = defineProps<{
  tone?: 'ok' | 'warn' | 'err' | 'info' | 'muted'
  pulse?: boolean
  label: string
}>()

const toneClass = computed(() => {
  switch (props.tone) {
    case 'ok':
      return 'bg-emerald-500/12 text-emerald-400 border-emerald-500/30'
    case 'warn':
      return 'bg-amber-500/12 text-amber-400 border-amber-500/30'
    case 'err':
      return 'bg-rose-500/12 text-rose-400 border-rose-500/30'
    case 'info':
      return 'bg-sky-500/12 text-sky-400 border-sky-500/30'
    default:
      return 'bg-slate-500/12 text-slate-400 border-slate-500/30'
  }
})

const dotClass = computed(() => {
  switch (props.tone) {
    case 'ok':
      return 'bg-emerald-400'
    case 'warn':
      return 'bg-amber-400'
    case 'err':
      return 'bg-rose-400'
    case 'info':
      return 'bg-sky-400'
    default:
      return 'bg-slate-400'
  }
})
</script>

<template>
  <span
    class="inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-medium whitespace-nowrap"
    :class="toneClass"
  >
    <span class="relative flex h-2 w-2">
      <span
        v-if="pulse"
        class="absolute inline-flex h-full w-full animate-ping rounded-full opacity-75"
        :class="dotClass"
      />
      <span class="relative inline-flex h-2 w-2 rounded-full" :class="dotClass" />
    </span>
    {{ label }}
  </span>
</template>
