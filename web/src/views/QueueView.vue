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
  zzz: 'one_dragon',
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

async function stopCurrent(pool: 'task' | 'login' | 'all' = 'task') {
  try {
    const res = await apiRequest('/api/queue/stop-current', { method: 'POST', body: { pool } })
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

async function clearWaiting(pool: 'task' | 'login' | 'all' = 'task') {
  try {
    const res = await apiRequest('/api/queue/clear', { method: 'POST', body: { pool } })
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
        <h2 class="text-base font-semibold">双串行队列（任务队列 + 登录队列）</h2>
        <p class="mt-0.5 text-xs text-muted">
          游戏任务队列（任务浏览器池）与登录会话队列（登录浏览器池）独立并行执行，互不阻塞，同账号自动串行保护 Profile。
        </p>
      </div>
      <div class="flex items-center gap-2">
        <button
          v-if="store.queue.waiting_count > 0 || (store.queue.login_waiting_count || 0) > 0"
          type="button"
          class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs text-rose-300 hover:border-rose-400/60"
          @click="clearWaiting('all')"
        >
          <Trash2 class="h-3.5 w-3.5" /> 清空全部等待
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

    <!-- Dual Active + Waiting Panels -->
    <div class="grid grid-cols-1 gap-4 lg:grid-cols-2">
      <!-- Task Queue Panel -->
      <div class="surface-card rounded-2xl p-5 space-y-4">
        <div class="flex items-center justify-between gap-2">
          <h3 class="text-sm font-semibold">任务队列（Task Pool）</h3>
          <div class="flex items-center gap-2">
            <button
              v-if="store.queue.waiting_count > 0"
              type="button"
              class="elevated-card rounded-lg px-2.5 py-1 text-xs text-rose-300"
              @click="clearWaiting('task')"
            >
              清空等待
            </button>
            <button
              v-if="store.queue.current"
              type="button"
              class="inline-flex items-center gap-1 rounded-lg border border-rose-500/40 bg-rose-500/15 px-2.5 py-1 text-xs font-medium text-rose-300 hover:bg-rose-500/25"
              @click="stopCurrent('task')"
            >
              <StopCircle class="h-3.5 w-3.5" /> 强停任务
            </button>
          </div>
        </div>

        <div v-if="!store.queue.current" class="rounded-xl bg-black/20 p-5 text-center text-xs text-muted">
          任务队列空闲。
        </div>
        <div v-else class="grid grid-cols-2 gap-3 rounded-xl bg-black/25 p-3.5 text-xs">
          <div>
            <span class="text-muted">Task ID / 来源</span>
            <div class="mt-0.5 font-mono font-medium">{{ store.queue.current.task_id }} ({{ store.queue.current.source }})</div>
          </div>
          <div>
            <span class="text-muted">游戏 / 账号</span>
            <div class="mt-0.5 font-medium">{{ store.queue.current.game_id }} / {{ store.queue.current.account_tag }}</div>
          </div>
          <div>
            <span class="text-muted">状态</span>
            <div class="mt-0.5">
              <StatusBadge :tone="statusTone(store.queue.current.status)" pulse :label="store.queue.current.status" />
            </div>
          </div>
          <div>
            <span class="text-muted">任务池租约</span>
            <div class="mt-0.5 font-mono text-sky-400">{{ store.queue.current.lease_id || '申请中...' }}</div>
          </div>
        </div>

        <div>
          <div class="text-xs font-medium text-muted">等待中的任务（{{ store.queue.waiting_count }}）</div>
          <div v-if="store.queue.waiting.length === 0" class="mt-2 text-xs text-muted">暂无排队中的任务。</div>
          <div v-else class="mt-2 space-y-2">
            <div
              v-for="t in store.queue.waiting"
              :key="t.task_id"
              class="elevated-card flex items-center justify-between gap-2 rounded-xl px-3.5 py-2.5 text-xs"
            >
              <div class="flex items-center gap-2.5 min-w-0">
                <span class="flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-sky-500/20 font-mono text-[11px] text-sky-300">
                  #{{ t.position }}
                </span>
                <div class="truncate">
                  <div class="font-medium truncate">{{ t.game_id }} · {{ t.kind }}（{{ t.account_tag }}）</div>
                  <div class="text-[11px] text-muted">ID: {{ t.task_id }} · 优先级: {{ t.priority }}</div>
                </div>
              </div>
              <button
                type="button"
                class="shrink-0 rounded-lg px-2 py-1 text-rose-400 hover:bg-rose-500/10"
                @click="cancelTask(t.task_id)"
              >
                取消
              </button>
            </div>
          </div>
        </div>
      </div>

      <!-- Login Queue Panel -->
      <div class="surface-card rounded-2xl p-5 space-y-4">
        <div class="flex items-center justify-between gap-2">
          <h3 class="text-sm font-semibold">登录队列（Login Pool）</h3>
          <div class="flex items-center gap-2">
            <button
              v-if="(store.queue.login_waiting_count || 0) > 0"
              type="button"
              class="elevated-card rounded-lg px-2.5 py-1 text-xs text-rose-300"
              @click="clearWaiting('login')"
            >
              清空等待
            </button>
            <button
              v-if="store.queue.login_current"
              type="button"
              class="inline-flex items-center gap-1 rounded-lg bg-emerald-500 px-2.5 py-1 text-xs font-semibold text-slate-950 hover:bg-emerald-400"
              @click="completeLogin(store.queue.login_current.task_id)"
            >
              <CheckCircle2 class="h-3.5 w-3.5" /> 完成登录
            </button>
            <button
              v-if="store.queue.login_current"
              type="button"
              class="inline-flex items-center gap-1 rounded-lg border border-rose-500/40 bg-rose-500/15 px-2.5 py-1 text-xs font-medium text-rose-300 hover:bg-rose-500/25"
              @click="stopCurrent('login')"
            >
              <StopCircle class="h-3.5 w-3.5" /> 中止
            </button>
          </div>
        </div>

        <div v-if="!store.queue.login_current" class="rounded-xl bg-black/20 p-5 text-center text-xs text-muted">
          登录队列空闲（与任务队列并行，不互相阻塞）。
        </div>
        <div v-else class="grid grid-cols-2 gap-3 rounded-xl bg-black/25 p-3.5 text-xs">
          <div>
            <span class="text-muted">Session ID / 来源</span>
            <div class="mt-0.5 font-mono font-medium">{{ store.queue.login_current.task_id }} ({{ store.queue.login_current.source }})</div>
          </div>
          <div>
            <span class="text-muted">游戏 / 账号</span>
            <div class="mt-0.5 font-medium">{{ store.queue.login_current.game_id }} / {{ store.queue.login_current.account_tag }}</div>
          </div>
          <div>
            <span class="text-muted">状态</span>
            <div class="mt-0.5">
              <StatusBadge :tone="statusTone(store.queue.login_current.status)" pulse :label="store.queue.login_current.status" />
            </div>
          </div>
          <div>
            <span class="text-muted">登录池租约</span>
            <div class="mt-0.5 font-mono text-amber-300">{{ store.queue.login_current.lease_id || '申请中...' }}</div>
          </div>
        </div>

        <div>
          <div class="text-xs font-medium text-muted">等待中的登录会话（{{ store.queue.login_waiting_count ?? 0 }}）</div>
          <div v-if="!store.queue.login_waiting || store.queue.login_waiting.length === 0" class="mt-2 text-xs text-muted">
            暂无排队中的登录会话。
          </div>
          <div v-else class="mt-2 space-y-2">
            <div
              v-for="t in store.queue.login_waiting"
              :key="t.task_id"
              class="elevated-card flex items-center justify-between gap-2 rounded-xl px-3.5 py-2.5 text-xs"
            >
              <div class="flex items-center gap-2.5 min-w-0">
                <span class="flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-amber-500/20 font-mono text-[11px] text-amber-300">
                  #{{ t.position }}
                </span>
                <div class="truncate">
                  <div class="font-medium truncate">{{ t.game_id }} · 登录（{{ t.account_tag }}）</div>
                  <div class="text-[11px] text-muted">ID: {{ t.task_id }} · 优先级: {{ t.priority }}</div>
                </div>
              </div>
              <button
                type="button"
                class="shrink-0 rounded-lg px-2 py-1 text-rose-400 hover:bg-rose-500/10"
                @click="cancelTask(t.task_id)"
              >
                取消
              </button>
            </div>
          </div>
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
