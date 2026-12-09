<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Pause, Play, Trash2, Search } from 'lucide-vue-next'
import { withTokenQuery } from '../api/client'
import type { LogEntry } from '../types'

const props = withDefaults(
  defineProps<{
    streamUrl: string
    heightClass?: string
    showFilters?: boolean
    maxLines?: number
  }>(),
  {
    heightClass: 'h-[420px]',
    showFilters: true,
    maxLines: 800,
  },
)

const entries = ref<LogEntry[]>([])
const connected = ref(false)
const autoScroll = ref(true)
const levelFilter = ref('ALL')
const keyword = ref('')
const boxRef = ref<HTMLElement | null>(null)
let es: EventSource | null = null

const filteredEntries = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  const lvl = levelFilter.value
  return entries.value.filter((e) => {
    if (lvl !== 'ALL' && e.level.toUpperCase() !== lvl) return false
    if (kw && !e.message.toLowerCase().includes(kw) && !e.logger.toLowerCase().includes(kw)) return false
    return true
  })
})

function levelColor(level: string): string {
  switch (level.toUpperCase()) {
    case 'ERROR':
    case 'CRITICAL':
      return 'text-rose-400'
    case 'WARNING':
      return 'text-amber-400'
    case 'DEBUG':
      return 'text-slate-400'
    default:
      return 'text-sky-400'
  }
}

function formatTs(ts: string): string {
  if (!ts) return ''
  const tIdx = ts.indexOf('T')
  return tIdx !== -1 ? ts.slice(tIdx + 1, tIdx + 13) : ts
}

function scrollToBottom() {
  if (!autoScroll.value || !boxRef.value) return
  nextTick(() => {
    if (boxRef.value) {
      boxRef.value.scrollTop = boxRef.value.scrollHeight
    }
  })
}

function connect() {
  disconnect()
  entries.value = []
  if (!props.streamUrl) return
  const url = withTokenQuery(props.streamUrl)
  es = new EventSource(url)
  es.onopen = () => {
    connected.value = true
  }
  es.onerror = () => {
    connected.value = false
  }
  es.onmessage = (evt) => {
    try {
      const parsed = JSON.parse(evt.data) as LogEntry
      entries.value.push(parsed)
      if (entries.value.length > props.maxLines) {
        entries.value.splice(0, entries.value.length - props.maxLines)
      }
      scrollToBottom()
    } catch {
      // ignore malformed lines
    }
  }
}

function disconnect() {
  if (es) {
    es.close()
    es = null
  }
  connected.value = false
}

watch(() => props.streamUrl, connect)
onMounted(connect)
onBeforeUnmount(disconnect)
</script>

<template>
  <div class="flex flex-col gap-2">
    <div v-if="showFilters" class="flex flex-wrap items-center gap-2">
      <div class="relative flex-1 min-w-[180px]">
        <Search class="pointer-events-none absolute left-2.5 top-2.5 h-3.5 w-3.5 text-muted" />
        <input v-model="keyword" placeholder="过滤日志关键字..." class="input-field !pl-8 !py-1.5 text-xs" />
      </div>
      <select v-model="levelFilter" class="input-field !w-auto !py-1.5 text-xs">
        <option value="ALL">全部级别</option>
        <option value="DEBUG">DEBUG</option>
        <option value="INFO">INFO</option>
        <option value="WARNING">WARNING</option>
        <option value="ERROR">ERROR</option>
      </select>
      <button
        type="button"
        class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs hover:border-sky-400/60"
        @click="autoScroll = !autoScroll"
      >
        <component :is="autoScroll ? Pause : Play" class="h-3.5 w-3.5" />
        {{ autoScroll ? '暂停滚动' : '继续跟踪' }}
      </button>
      <button
        type="button"
        class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs hover:border-rose-400/60"
        @click="entries = []"
      >
        <Trash2 class="h-3.5 w-3.5" />
        清屏
      </button>
      <span class="ml-auto text-xs" :class="connected ? 'text-emerald-400' : 'text-amber-400'">
        {{ connected ? '● 实时连接' : '○ 重连中...' }}
      </span>
    </div>

    <div
      ref="boxRef"
      class="overflow-y-auto rounded-xl border border-theme bg-[#060911] p-3 font-mono text-xs leading-relaxed text-slate-200"
      :class="heightClass"
    >
      <div v-if="filteredEntries.length === 0" class="py-12 text-center text-slate-500">
        暂无日志输出...
      </div>
      <div
        v-for="(item, idx) in filteredEntries"
        :key="idx"
        class="flex gap-2 whitespace-pre-wrap break-all py-0.5 hover:bg-white/[0.03]"
      >
        <span class="shrink-0 text-slate-500">{{ formatTs(item.ts) }}</span>
        <span class="w-14 shrink-0 font-semibold" :class="levelColor(item.level)">{{ item.level }}</span>
        <span class="flex-1">{{ item.message }}</span>
      </div>
    </div>
  </div>
</template>
