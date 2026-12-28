<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { Download, RefreshCw, FileText, Trash2 } from 'lucide-vue-next'
import { apiRequest, withTokenQuery } from '../api/client'
import { notify, store } from '../stores/manager'
import type { LogFileItem } from '../types'
import LogTerminal from '../components/LogTerminal.vue'

const selectedChannel = ref('manager')
const logFiles = ref<LogFileItem[]>([])
const cleaning = ref(false)

const channels = computed(() => {
  const base = [
    { id: 'manager', label: 'Manager 主日志' },
    { id: 'browser', label: '共享浏览器' },
    { id: 'native', label: '原生侧车' },
    { id: 'queue', label: '任务队列' },
  ]
  for (const g of store.catalog) {
    if (g.installed) {
      base.push({ id: `game:${g.spec.id}`, label: `游戏: ${g.spec.id}` })
    }
  }
  return base
})

const streamUrl = computed(() => `/api/logs/${encodeURIComponent(selectedChannel.value)}/stream`)

async function loadFiles() {
  try {
    const res = await apiRequest<LogFileItem[]>('/api/logs/files')
    logFiles.value = res.data
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  }
}

async function cleanupExpiredLogs() {
  cleaning.value = true
  try {
    const res = await apiRequest<{ deleted_files: number; freed_bytes: number; retention_days: number }>(
      '/api/logs/cleanup',
      { method: 'POST', body: {} },
    )
    notify(res.message || '过期日志清理完成', 'success')
    await loadFiles()
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  } finally {
    cleaning.value = false
  }
}

function downloadFile(relPath: string) {
  window.open(withTokenQuery(`/api/logs/files/${encodeURI(relPath)}`), '_blank', 'noopener')
}

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

onMounted(loadFiles)
</script>

<template>
  <div class="space-y-5">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div>
        <h2 class="text-base font-semibold">实时日志与落盘调试中心</h2>
        <p class="mt-0.5 text-xs text-muted">
          Manager、BrowserHub、任务队列、安装 Job 与各游戏进程日志均自动轮转落盘，且自动脱敏访问令牌。
        </p>
      </div>
    </div>

    <!-- Channel Tabs -->
    <div class="surface-card rounded-2xl p-4 space-y-4">
      <div class="flex flex-wrap gap-2">
        <button
          v-for="ch in channels"
          :key="ch.id"
          type="button"
          class="rounded-xl px-3.5 py-1.5 text-xs font-medium transition"
          :class="
            selectedChannel === ch.id
              ? 'bg-sky-500 text-slate-950 font-semibold'
              : 'elevated-card text-muted hover:text-white'
          "
          @click="selectedChannel = ch.id"
        >
          {{ ch.label }}
        </button>
      </div>

      <LogTerminal :stream-url="streamUrl" height-class="h-[460px]" />
    </div>

    <!-- Disk Log Files -->
    <div class="surface-card rounded-2xl p-5">
      <div class="flex items-center justify-between">
        <div class="flex items-center gap-2">
          <FileText class="h-4 w-4 text-sky-400" />
          <h3 class="text-sm font-semibold">磁盘落盘日志文件（自动轮转 · 默认保留 7 天）</h3>
        </div>
        <div class="flex items-center gap-2">
          <button
            type="button"
            :disabled="cleaning"
            class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs hover:border-amber-400/60 disabled:opacity-50"
            @click="cleanupExpiredLogs"
          >
            <Trash2 class="h-3.5 w-3.5 text-amber-300" /> {{ cleaning ? '清理中...' : '清理过期日志' }}
          </button>
          <button
            type="button"
            class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs hover:border-sky-400/60"
            @click="loadFiles"
          >
            <RefreshCw class="h-3 w-3" /> 刷新列表
          </button>
        </div>
      </div>

      <div v-if="logFiles.length === 0" class="mt-3 text-xs text-muted">暂无日志文件。</div>
      <div v-else class="mt-3 overflow-x-auto">
        <table class="w-full text-left text-xs">
          <thead class="border-b border-theme text-muted">
            <tr>
              <th class="pb-2 pr-3 font-medium">相对路径</th>
              <th class="pb-2 pr-3 font-medium">大小</th>
              <th class="pb-2 pr-3 font-medium">最后修改</th>
              <th class="pb-2 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-white/5">
            <tr v-for="f in logFiles" :key="f.path">
              <td class="py-2 pr-3 font-mono">{{ f.path }}</td>
              <td class="py-2 pr-3 font-mono text-muted">{{ formatSize(f.size) }}</td>
              <td class="py-2 pr-3 font-mono text-muted">{{ f.modified_at }}</td>
              <td class="py-2 text-right">
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-sky-400 hover:bg-sky-500/10"
                  @click="downloadFile(f.path)"
                >
                  <Download class="h-3.5 w-3.5" /> 下载
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>
