<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { Plus, StopCircle, Trash2, CheckCircle2, Clock, X } from 'lucide-vue-next'
import { apiRequest, withTokenQuery } from '../api/client'
import { notify, refreshOverview, store } from '../stores/manager'
import StatusBadge from '../components/StatusBadge.vue'

const showEnqueueModal = ref(false)
let es: EventSource | null = null

const installedGames = computed(() => store.catalog.filter((g) => g.installed))

const DEFAULT_TASK_BY_GAME: Record<string, string> = {
  okww: 'DailyTask',
  m7a: 'main',
  okef: 'DailyTask',
  oknte: 'DailyRoutineTask',
  bgi: 'one_dragon',
}

const enqueueForm = reactive({
  game_id: 'okww',
  kind: 'run_tasks' as 'run_tasks' | 'single_task' | 'login_session',
  account_tag: 'default',
  tasks_text: 'DailyTask',
  priority: 0,
  timeout_sec: 1800,
})

watch(
  () => enqueueForm.game_id,
  (gid, prev) => {
    const prevDef = DEFAULT_TASK_BY_GAME[prev || ''] || 'DailyTask'
    if (!enqueueForm.tasks_text.trim() || enqueueForm.tasks_text.trim() === prevDef) {
      enqueueForm.tasks_text = DEFAULT_TASK_BY_GAME[gid] || 'main'
    }
  },
)

function openEnqueueModal() {
  if (installedGames.value.length > 0 && !installedGames.value.some((g) => g.spec.id === enqueueForm.game_id)) {
    enqueueForm.game_id = installedGames.value[0].spec.id
    enqueueForm.tasks_text = DEFAULT_TASK_BY_GAME[enqueueForm.game_id] || 'main'
  }
  showEnqueueModal.value = true
}

function statusTone(st: string): 'ok' | 'warn' | 'err' | 'info' | 'muted' {
  if (st === 'completed') return 'ok'
  if (st === 'running' || st === 'preparing') return 'info'
  if (st === 'queued') return 'warn'
  if (st === 'failed' || st === 'timeout') return 'err'
  return 'muted'
}

async function submitEnqueue() {
  const payload: Record<string, unknown> = {}
  if (enqueueForm.kind === 'run_tasks') {
    payload.tasks = enqueueForm.tasks_text
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean)
  } else if (enqueueForm.kind === 'single_task') {
    payload.task = enqueueForm.tasks_text.trim() || DEFAULT_TASK_BY_GAME[enqueueForm.game_id] || 'DailyTask'
  }
  try {
    const res = await apiRequest('/api/queue/tasks', {
      method: 'POST',
      body: {
        game_id: enqueueForm.game_id,
        kind: enqueueForm.kind,
        account_tag: enqueueForm.account_tag,
        payload,
        source: 'webui',
        priority: enqueueForm.priority,
        timeout_sec: enqueueForm.timeout_sec,
      },
    })
    showEnqueueModal.value = false
    notify(res.message || '任务已入队', 'success')
    await refreshOverview(true)
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  }
}

async function stopCurrent() {
  try {
    const res = await apiRequest('/api/queue/stop-current', { method: 'POST' })
    notify(res.message, 'info')
    await refreshOverview(true)
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  }
}

async function completeLogin(taskId: string) {
  try {
    const res = await apiRequest(`/api/queue/tasks/${encodeURIComponent(taskId)}/complete`, { method: 'POST', body: {} })
    notify(res.message, 'success')
    await refreshOverview(true)
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  }
}

async function cancelTask(taskId: string) {
  try {
    const res = await apiRequest(`/api/queue/tasks/${encodeURIComponent(taskId)}/cancel`, { method: 'POST', body: {} })
    notify(res.message, 'info')
    await refreshOverview(true)
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  }
}

async function clearWaiting() {
  try {
    const res = await apiRequest('/api/queue/clear', { method: 'POST' })
    notify(res.message, 'info')
    await refreshOverview(true)
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  }
}

onMounted(() => {
  es = new EventSource(withTokenQuery('/api/queue/events/stream'))
  es.onmessage = () => {
    refreshOverview(true)
  }
})

onBeforeUnmount(() => {
  if (es) {
    es.close()
    es = null
  }
})
</script>

<template>
  <div class="space-y-5">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div>
        <h2 class="text-base font-semibold">全局串行任务队列</h2>
        <p class="mt-0.5 text-xs text-muted">
          所有来自 CloudGameUID / Web 后台的任务统一在此串行排队，并自动与共享无头浏览器租约联动。
        </p>
      </div>
      <div class="flex items-center gap-2">
        <button
          v-if="store.queue.waiting_count > 0"
          type="button"
          class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs text-rose-300 hover:border-rose-400/60"
          @click="clearWaiting"
        >
          <Trash2 class="h-3.5 w-3.5" /> 清空等待队列
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg bg-sky-500 px-3.5 py-1.5 text-xs font-semibold text-slate-950 hover:bg-sky-400"
          @click="openEnqueueModal"
        >
          <Plus class="h-3.5 w-3.5" /> 手动入队测试
        </button>
      </div>
    </div>

    <!-- Active Task -->
    <div class="surface-card rounded-2xl p-5">
      <div class="flex items-center justify-between">
        <h3 class="text-sm font-semibold">当前正在执行</h3>
        <div v-if="store.queue.current" class="flex items-center gap-2">
          <button
            v-if="store.queue.current.kind === 'login_session'"
            type="button"
            class="inline-flex items-center gap-1.5 rounded-lg bg-emerald-500 px-3 py-1.5 text-xs font-semibold text-slate-950 hover:bg-emerald-400"
            @click="completeLogin(store.queue.current.task_id)"
          >
            <CheckCircle2 class="h-3.5 w-3.5" /> 完成登录并释放浏览器
          </button>
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-lg border border-rose-500/40 bg-rose-500/15 px-3 py-1.5 text-xs font-medium text-rose-300 hover:bg-rose-500/25"
            @click="stopCurrent"
          >
            <StopCircle class="h-3.5 w-3.5" /> 强停当前任务
          </button>
        </div>
      </div>

      <div v-if="!store.queue.current" class="mt-4 rounded-xl bg-black/20 p-6 text-center text-xs text-muted">
        当前队列空闲，没有正在执行的云游戏任务。
      </div>
      <div v-else class="mt-4 grid grid-cols-2 gap-3 rounded-xl bg-black/25 p-4 text-xs sm:grid-cols-5">
        <div>
          <span class="text-muted">Task ID</span>
          <div class="mt-1 font-mono font-medium">{{ store.queue.current.task_id }}</div>
        </div>
        <div>
          <span class="text-muted">游戏 / 账号</span>
          <div class="mt-1 font-medium">{{ store.queue.current.game_id }} / {{ store.queue.current.account_tag }}</div>
        </div>
        <div>
          <span class="text-muted">类型 / 来源</span>
          <div class="mt-1">{{ store.queue.current.kind }} ({{ store.queue.current.source }})</div>
        </div>
        <div>
          <span class="text-muted">状态</span>
          <div class="mt-1">
            <StatusBadge :tone="statusTone(store.queue.current.status)" pulse :label="store.queue.current.status" />
          </div>
        </div>
        <div>
          <span class="text-muted">浏览器租约</span>
          <div class="mt-1 font-mono text-sky-400">{{ store.queue.current.lease_id || '申请中...' }}</div>
        </div>
      </div>
    </div>

    <!-- Waiting Queue -->
    <div class="surface-card rounded-2xl p-5">
      <h3 class="text-sm font-semibold">等待队列（{{ store.queue.waiting_count }}）</h3>
      <div v-if="store.queue.waiting.length === 0" class="mt-3 text-xs text-muted">暂无排队中的任务。</div>
      <div v-else class="mt-3 space-y-2">
        <div
          v-for="t in store.queue.waiting"
          :key="t.task_id"
          class="elevated-card flex flex-wrap items-center justify-between gap-3 rounded-xl px-4 py-3 text-xs"
        >
          <div class="flex items-center gap-3">
            <span class="flex h-6 w-6 items-center justify-center rounded-full bg-sky-500/20 font-mono text-sky-300">
              #{{ t.position }}
            </span>
            <div>
              <div class="font-medium">{{ t.game_id }} · {{ t.kind }}（账号：{{ t.account_tag }}）</div>
              <div class="text-[11px] text-muted">
                ID: {{ t.task_id }} · 来源: {{ t.source }} · 优先级: {{ t.priority }}
              </div>
            </div>
          </div>
          <button
            type="button"
            class="rounded-lg px-2.5 py-1 text-rose-400 hover:bg-rose-500/10"
            @click="cancelTask(t.task_id)"
          >
            取消排队
          </button>
        </div>
      </div>
    </div>

    <!-- History -->
    <div class="surface-card rounded-2xl p-5">
      <div class="flex items-center gap-2">
        <Clock class="h-4 w-4 text-muted" />
        <h3 class="text-sm font-semibold">近期执行历史</h3>
      </div>
      <div v-if="store.queue.history.length === 0" class="mt-3 text-xs text-muted">暂无历史执行记录。</div>
      <div v-else class="mt-3 overflow-x-auto">
        <table class="w-full text-left text-xs">
          <thead class="border-b border-theme text-muted">
            <tr>
              <th class="pb-2 pr-3 font-medium">Task ID</th>
              <th class="pb-2 pr-3 font-medium">游戏 / 账号</th>
              <th class="pb-2 pr-3 font-medium">类型</th>
              <th class="pb-2 pr-3 font-medium">状态</th>
              <th class="pb-2 pr-3 font-medium">完成时间</th>
              <th class="pb-2 font-medium">结果 / 错误</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-white/5">
            <tr v-for="h in store.queue.history" :key="h.task_id">
              <td class="py-2.5 pr-3 font-mono">{{ h.task_id }}</td>
              <td class="py-2.5 pr-3">{{ h.game_id }} / {{ h.account_tag }}</td>
              <td class="py-2.5 pr-3">{{ h.kind }}</td>
              <td class="py-2.5 pr-3">
                <StatusBadge :tone="statusTone(h.status)" :label="h.status" />
              </td>
              <td class="py-2.5 pr-3 font-mono text-muted">{{ h.finished_at || '-' }}</td>
              <td class="py-2.5 max-w-xs truncate text-muted">{{ h.error || '完成' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Enqueue Modal -->
    <div
      v-if="showEnqueueModal"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-xs"
      @click.self="showEnqueueModal = false"
    >
      <div class="surface-card w-full max-w-md rounded-2xl p-5 shadow-2xl space-y-4">
        <div class="flex items-center justify-between">
          <h3 class="text-base font-semibold">提交任务到全局队列</h3>
          <button type="button" class="rounded-lg p-1 text-muted hover:bg-white/10" @click="showEnqueueModal = false">
            <X class="h-4 w-4" />
          </button>
        </div>
        <div class="space-y-3">
          <div>
            <label class="mb-1 block text-xs text-muted">目标游戏</label>
            <select v-model="enqueueForm.game_id" class="input-field">
              <option v-for="g in installedGames" :key="g.spec.id" :value="g.spec.id">
                {{ g.spec.name }} ({{ g.spec.id }})
              </option>
              <option v-if="installedGames.length === 0" value="okww">okww（请先安装）</option>
            </select>
          </div>
          <div class="grid grid-cols-2 gap-3">
            <div>
              <label class="mb-1 block text-xs text-muted">任务类型</label>
              <select v-model="enqueueForm.kind" class="input-field">
                <option value="run_tasks">多任务 / 每日</option>
                <option value="single_task">单任务</option>
                <option value="login_session">独占登录会话</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs text-muted">账号标签 (account_tag)</label>
              <input v-model="enqueueForm.account_tag" class="input-field" />
            </div>
          </div>
          <div v-if="enqueueForm.kind !== 'login_session'">
            <label class="mb-1 block text-xs text-muted">任务列表（逗号分隔）</label>
            <input v-model="enqueueForm.tasks_text" :placeholder="DEFAULT_TASK_BY_GAME[enqueueForm.game_id] || 'main'" class="input-field" />
          </div>
          <div class="grid grid-cols-2 gap-3">
            <div>
              <label class="mb-1 block text-xs text-muted">优先级（越大越靠前）</label>
              <input v-model.number="enqueueForm.priority" type="number" class="input-field" />
            </div>
            <div>
              <label class="mb-1 block text-xs text-muted">超时 / TTL（秒）</label>
              <input v-model.number="enqueueForm.timeout_sec" type="number" class="input-field" />
            </div>
          </div>
        </div>
        <div class="flex justify-end gap-2">
          <button type="button" class="elevated-card rounded-lg px-3.5 py-2 text-xs" @click="showEnqueueModal = false">
            取消
          </button>
          <button
            type="button"
            class="rounded-lg bg-sky-500 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-sky-400"
            @click="submitEnqueue"
          >
            提交入队
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
