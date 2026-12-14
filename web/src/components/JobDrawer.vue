<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { X, CheckCircle2, AlertTriangle, Loader2 } from 'lucide-vue-next'
import { apiRequest } from '../api/client'
import { refreshAll, store } from '../stores/manager'
import type { JobRecord } from '../types'
import LogTerminal from './LogTerminal.vue'
import StatusBadge from './StatusBadge.vue'

const job = ref<JobRecord | null>(null)
const waitingReconnect = ref(false)
let timer: number | null = null
let reconnectTimer: number | null = null

const streamUrl = computed(() =>
  job.value ? `/api/manager/jobs/${encodeURIComponent(job.value.job_id)}/logs/stream` : '',
)

const tone = computed(() => {
  if (!job.value) return 'muted'
  if (job.value.status === 'succeeded') return 'ok'
  if (job.value.status === 'failed') return 'err'
  return 'info'
})

function startRestartReconnectWatcher() {
  if (reconnectTimer !== null) return
  waitingReconnect.value = true
  let sawDown = false
  let ticks = 0
  reconnectTimer = window.setInterval(async () => {
    ticks += 1
    try {
      const res = await fetch('/api/health', { cache: 'no-store' })
      if (res.ok && (sawDown || ticks >= 4)) {
        stopReconnectWatcher()
        window.location.reload()
      }
    } catch {
      sawDown = true
    }
    if (ticks > 90) {
      stopReconnectWatcher()
    }
  }, 1500)
}

function stopReconnectWatcher() {
  if (reconnectTimer !== null) {
    clearInterval(reconnectTimer)
    reconnectTimer = null
  }
  waitingReconnect.value = false
}

async function pollJob() {
  if (!job.value) return
  try {
    const res = await apiRequest<JobRecord>(`/api/manager/jobs/${encodeURIComponent(job.value.job_id)}`)
    job.value = res.data
    if (res.data.status === 'succeeded' || res.data.status === 'failed' || res.data.status === 'cancelled') {
      stopPolling()
      if (res.data.action === 'self_update' && res.data.status === 'succeeded') {
        startRestartReconnectWatcher()
      } else {
        await refreshAll()
      }
    }
  } catch {
    if (job.value?.action === 'self_update') {
      stopPolling()
      startRestartReconnectWatcher()
    } else {
      stopPolling()
    }
  }
}

function stopPolling() {
  if (timer !== null) {
    clearInterval(timer)
    timer = null
  }
}

watch(
  () => store.activeJobDrawer,
  (next) => {
    stopPolling()
    stopReconnectWatcher()
    job.value = next ? { ...next } : null
    if (next && (next.status === 'pending' || next.status === 'running')) {
      timer = window.setInterval(pollJob, 1500)
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  stopPolling()
  stopReconnectWatcher()
})

function close() {
  stopPolling()
  stopReconnectWatcher()
  store.activeJobDrawer = null
}
</script>

<template>
  <div v-if="job" class="fixed inset-0 z-50 flex justify-end bg-black/60 backdrop-blur-xs" @click.self="close">
    <div class="surface-card flex h-full w-full max-w-2xl flex-col gap-4 border-l p-5 shadow-2xl">
      <div class="flex items-start justify-between gap-3">
        <div>
          <div class="flex items-center gap-2.5">
            <h3 class="text-base font-semibold">
              {{ job.game_id }} · {{ job.action.toUpperCase() }}
            </h3>
            <StatusBadge :tone="tone" :pulse="job.status === 'running'" :label="job.status" />
          </div>
          <p class="mt-1 text-xs text-muted">Job ID: {{ job.job_id }} · 当前阶段：{{ job.stage }}</p>
        </div>
        <button type="button" class="rounded-lg p-1.5 text-muted hover:bg-white/10" @click="close">
          <X class="h-4 w-4" />
        </button>
      </div>

      <div class="space-y-1.5">
        <div class="flex justify-between text-xs text-muted">
          <span class="inline-flex items-center gap-1.5">
            <Loader2 v-if="job.status === 'running' || job.status === 'pending'" class="h-3.5 w-3.5 animate-spin text-sky-400" />
            <CheckCircle2 v-else-if="job.status === 'succeeded'" class="h-3.5 w-3.5 text-emerald-400" />
            <AlertTriangle v-else class="h-3.5 w-3.5 text-rose-400" />
            {{ job.stage }}
          </span>
          <span>{{ job.progress }}%</span>
        </div>
        <div class="h-2 w-full overflow-hidden rounded-full bg-slate-800">
          <div
            class="h-full rounded-full transition-all duration-300"
            :class="job.status === 'failed' ? 'bg-rose-500' : job.status === 'succeeded' ? 'bg-emerald-500' : 'bg-sky-500'"
            :style="{ width: `${job.progress}%` }"
          />
        </div>
      </div>

      <div v-if="waitingReconnect" class="rounded-lg border border-sky-500/40 bg-sky-500/10 p-3 text-xs text-sky-300 flex items-center gap-2">
        <Loader2 class="h-3.5 w-3.5 animate-spin shrink-0" />
        <span>CloudGameManager 正在优雅重启，等待服务恢复后将自动刷新页面...</span>
      </div>

      <div v-if="job.error" class="rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-300">
        {{ job.error }}
      </div>

      <div class="flex-1 min-h-0">
        <LogTerminal :stream-url="streamUrl" height-class="h-[calc(100vh-270px)]" />
      </div>
    </div>
  </div>
</template>
