<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Play, Square, RotateCw, Camera, Trash2, ShieldAlert } from 'lucide-vue-next'
import { apiRequest, withTokenQuery } from '../api/client'
import { notify, refreshBrowserProfiles, refreshOverview, store } from '../stores/manager'
import type { BrowserPoolStatus } from '../types'
import StatusBadge from '../components/StatusBadge.vue'

type PoolName = 'task' | 'login'

const busyPool = ref<string | null>(null)
const busyNative = ref(false)
const selectedShotPool = ref<PoolName>('task')
const screenshotUrl = ref('')
const autoRefreshShot = ref(false)
let shotTimer: number | null = null

const poolCards = computed<{ key: PoolName; title: string; subtitle: string; data: BrowserPoolStatus | null }[]>(() => {
  const st = store.browserStatus
  return [
    {
      key: 'task',
      title: '任务浏览器池 (Task Pool)',
      subtitle: '供所有游戏日常/单任务串行共享',
      data: st?.pools?.task || st || null,
    },
    {
      key: 'login',
      title: '登录浏览器池 (Login Pool)',
      subtitle: '专供登录会话使用，不阻塞运行中的游戏任务',
      data: st?.pools?.login || null,
    },
  ]
})

const selectedPoolStatus = computed(() =>
  selectedShotPool.value === 'login'
    ? store.browserStatus?.pools?.login || null
    : store.browserStatus?.pools?.task || store.browserStatus || null,
)

async function browserAction(pool: PoolName | 'all', action: 'start' | 'stop' | 'restart', force = false) {
  busyPool.value = pool
  try {
    const res = await apiRequest(`/api/browser/${action}`, {
      method: 'POST',
      body: { pool, force },
    })
    notify(res.message, 'success')
    await refreshOverview(true)
    await refreshBrowserProfiles(true)
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  } finally {
    busyPool.value = null
  }
}

async function nativeAction(action: 'start' | 'stop' | 'restart', force = false) {
  busyNative.value = true
  try {
    const res = await apiRequest(`/api/native/${action}`, {
      method: 'POST',
      body: action === 'start' ? {} : { force },
    })
    notify(res.message, 'success')
    await refreshOverview(true)
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  } finally {
    busyNative.value = false
  }
}

function captureShot() {
  screenshotUrl.value = withTokenQuery(
    `/api/browser/screenshot?pool=${encodeURIComponent(selectedShotPool.value)}&t=${Date.now()}`,
  )
}

function switchShotPool(pool: PoolName) {
  selectedShotPool.value = pool
  screenshotUrl.value = ''
  if (autoRefreshShot.value) {
    captureShot()
  }
}

function toggleAutoShot() {
  autoRefreshShot.value = !autoRefreshShot.value
  if (shotTimer !== null) {
    clearInterval(shotTimer)
    shotTimer = null
  }
  if (autoRefreshShot.value) {
    captureShot()
    shotTimer = window.setInterval(captureShot, 2500)
  }
}

async function deleteProfile(gameId: string, accountTag: string) {
  try {
    const res = await apiRequest(
      `/api/browser/profiles/${encodeURIComponent(gameId)}/${encodeURIComponent(accountTag)}`,
      { method: 'DELETE' },
    )
    notify(res.message, 'success')
    await refreshBrowserProfiles(true)
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  }
}

onMounted(() => {
  refreshBrowserProfiles(true)
})

onBeforeUnmount(() => {
  if (shotTimer !== null) clearInterval(shotTimer)
})
</script>

<template>
  <div class="space-y-5">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div>
        <h2 class="text-base font-semibold">双共享无头浏览器中心（BrowserHub）</h2>
        <p class="mt-0.5 text-xs text-muted">
          任务池（默认 :9222）与登录池（默认 :9223）双实例独立并行，跨池自动防同账号 Profile 锁冲突，空闲自动回收内存。
        </p>
      </div>
      <div class="flex items-center gap-2">
        <button
          type="button"
          :disabled="busyPool !== null"
          class="inline-flex items-center gap-1.5 rounded-lg border border-rose-500/40 bg-rose-500/15 px-3 py-1.5 text-xs text-rose-300 hover:bg-rose-500/25 disabled:opacity-50"
          @click="browserAction('all', 'stop', false)"
        >
          <Square class="h-3.5 w-3.5" /> 停止全部浏览器
        </button>
      </div>
    </div>

    <!-- Dual Pool Cards -->
    <div class="grid grid-cols-1 gap-4 lg:grid-cols-2">
      <div v-for="card in poolCards" :key="card.key" class="surface-card rounded-2xl p-5 space-y-4">
        <div class="flex flex-wrap items-start justify-between gap-2">
          <div>
            <div class="flex items-center gap-2">
              <h3 class="text-sm font-semibold">{{ card.title }}</h3>
              <StatusBadge
                :tone="card.data?.running ? (card.key === 'login' ? 'info' : 'ok') : 'muted'"
                :pulse="Boolean(card.data?.running)"
                :label="card.data?.running ? '运行中' : '已休眠'"
              />
            </div>
            <p class="mt-0.5 text-[11px] text-muted">{{ card.subtitle }}</p>
          </div>
          <div class="flex flex-wrap items-center gap-1.5">
            <button
              v-if="!card.data?.running"
              type="button"
              :disabled="busyPool !== null"
              class="inline-flex items-center gap-1 rounded-lg bg-emerald-500 px-3 py-1.5 text-xs font-semibold text-slate-950 hover:bg-emerald-400 disabled:opacity-50"
              @click="browserAction(card.key, 'start')"
            >
              <Play class="h-3.5 w-3.5" /> 启动
            </button>
            <template v-else>
              <button
                type="button"
                :disabled="busyPool !== null"
                class="elevated-card inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 text-xs hover:border-sky-400/60"
                @click="browserAction(card.key, 'restart')"
              >
                <RotateCw class="h-3.5 w-3.5" /> 重启
              </button>
              <button
                type="button"
                :disabled="busyPool !== null"
                class="inline-flex items-center gap-1 rounded-lg border border-rose-500/40 bg-rose-500/15 px-2.5 py-1.5 text-xs text-rose-300 hover:bg-rose-500/25"
                @click="browserAction(card.key, 'stop', false)"
              >
                <Square class="h-3.5 w-3.5" /> 停止
              </button>
              <button
                v-if="card.data?.lease"
                type="button"
                :disabled="busyPool !== null"
                class="inline-flex items-center gap-1 rounded-lg bg-rose-600 px-2.5 py-1.5 text-xs font-semibold text-white hover:bg-rose-500"
                @click="browserAction(card.key, 'stop', true)"
              >
                <ShieldAlert class="h-3.5 w-3.5" /> 强停
              </button>
            </template>
          </div>
        </div>

        <dl class="space-y-2 text-xs">
          <div class="flex justify-between gap-2">
            <dt class="text-muted">CDP 端点</dt>
            <dd class="font-mono text-sky-400">{{ card.data?.cdp_url || '-' }}</dd>
          </div>
          <div class="flex justify-between gap-2">
            <dt class="text-muted">内核版本</dt>
            <dd class="truncate font-mono">{{ card.data?.browser_version || '-' }}</dd>
          </div>
          <div class="flex justify-between gap-2">
            <dt class="text-muted">PID / 进程数 / 内存</dt>
            <dd class="font-mono">
              {{ card.data?.pid ?? '-' }} / {{ card.data?.process_count ?? 0 }} / {{ card.data?.memory_mb ?? 0 }} MB
            </dd>
          </div>
          <div class="flex justify-between gap-2">
            <dt class="text-muted">当前 Profile</dt>
            <dd class="font-mono">
              {{ card.data?.active_game_id ? `${card.data.active_game_id}/${card.data.active_account_tag}` : '-' }}
            </dd>
          </div>
          <div class="flex justify-between gap-2">
            <dt class="text-muted">独占租约</dt>
            <dd class="font-mono text-amber-300">
              {{ card.data?.lease ? `${card.data.lease.game_id}/${card.data.lease.account_tag} (${card.data.lease.purpose})` : '空闲' }}
            </dd>
          </div>
        </dl>
      </div>
    </div>

    <!-- NativeStreamHub (cgm-webrtc) Panel -->
    <div class="surface-card rounded-2xl p-5 space-y-4">
      <div class="flex flex-wrap items-start justify-between gap-2">
        <div>
          <div class="flex flex-wrap items-center gap-2">
            <h3 class="text-sm font-semibold">原生协议流媒体中心（NativeStreamHub / cgm-webrtc）</h3>
            <StatusBadge
              :tone="store.nativeStatus?.available ? 'ok' : 'warn'"
              :label="store.nativeStatus?.available ? '二进制可用' : '二进制未安装'"
            />
            <StatusBadge
              :tone="store.nativeStatus?.running ? 'info' : 'muted'"
              :pulse="Boolean(store.nativeStatus?.running)"
              :label="store.nativeStatus?.running ? '运行中' : '已休眠'"
            />
          </div>
          <p class="mt-0.5 text-[11px] text-muted">
            用于低内存「原生协议模式」的 Go WebRTC/H.264/Opus 侧车，任务启用原生模式时自动按需拉起，空闲超时后自动回收。
          </p>
        </div>
        <div class="flex flex-wrap items-center gap-1.5">
          <button
            v-if="!store.nativeStatus?.running"
            type="button"
            :disabled="busyNative || !store.nativeStatus?.available"
            class="inline-flex items-center gap-1 rounded-lg bg-emerald-500 px-3 py-1.5 text-xs font-semibold text-slate-950 hover:bg-emerald-400 disabled:opacity-50"
            @click="nativeAction('start')"
          >
            <Play class="h-3.5 w-3.5" /> 启动
          </button>
          <template v-else>
            <button
              type="button"
              :disabled="busyNative"
              class="elevated-card inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 text-xs hover:border-sky-400/60 disabled:opacity-50"
              @click="nativeAction('restart', false)"
            >
              <RotateCw class="h-3.5 w-3.5" /> 重启
            </button>
            <button
              type="button"
              :disabled="busyNative"
              class="inline-flex items-center gap-1 rounded-lg border border-rose-500/40 bg-rose-500/15 px-2.5 py-1.5 text-xs text-rose-300 hover:bg-rose-500/25 disabled:opacity-50"
              @click="nativeAction('stop', false)"
            >
              <Square class="h-3.5 w-3.5" /> 停止
            </button>
            <button
              v-if="(store.nativeStatus?.active_lease_count ?? 0) > 0"
              type="button"
              :disabled="busyNative"
              class="inline-flex items-center gap-1 rounded-lg bg-rose-600 px-2.5 py-1.5 text-xs font-semibold text-white hover:bg-rose-500 disabled:opacity-50"
              @click="nativeAction('stop', true)"
            >
              <ShieldAlert class="h-3.5 w-3.5" /> 强停
            </button>
          </template>
        </div>
      </div>

      <dl class="grid grid-cols-1 gap-x-6 gap-y-2 text-xs sm:grid-cols-2 lg:grid-cols-3">
        <div class="flex justify-between gap-2">
          <dt class="text-muted">侧车端点</dt>
          <dd class="font-mono text-sky-400">{{ store.nativeStatus?.url || '-' }}</dd>
        </div>
        <div class="flex justify-between gap-2">
          <dt class="text-muted">PID / 内存</dt>
          <dd class="font-mono">
            {{ store.nativeStatus?.pid ?? '-' }} / {{ store.nativeStatus?.memory_mb ?? 0 }} MB
          </dd>
        </div>
        <div class="flex justify-between gap-2">
          <dt class="text-muted">活跃租约 / 会话</dt>
          <dd class="font-mono text-amber-300">
            {{ store.nativeStatus?.active_lease_count ?? 0 }} 租约 · {{ store.nativeStatus?.sidecar_active_sessions ?? 0 }} 会话
          </dd>
        </div>
        <div class="flex justify-between gap-2">
          <dt class="text-muted">支持协议</dt>
          <dd class="font-mono">
            {{ store.nativeStatus?.protocols?.length ? store.nativeStatus.protocols.join(', ') : '-' }}
          </dd>
        </div>
        <div class="flex justify-between gap-2">
          <dt class="text-muted">空闲超时</dt>
          <dd class="font-mono">
            {{ store.nativeStatus?.idle_timeout_minutes ? `${store.nativeStatus.idle_timeout_minutes} 分钟` : '常驻' }}
          </dd>
        </div>
        <div class="flex justify-between gap-2">
          <dt class="text-muted">二进制路径</dt>
          <dd class="truncate font-mono text-muted" :title="store.nativeStatus?.binary_path || '未检测到 cgm-webrtc'">
            {{ store.nativeStatus?.binary_path || '未检测到 cgm-webrtc' }}
          </dd>
        </div>
      </dl>

      <div
        v-if="store.nativeStatus?.active_leases && store.nativeStatus.active_leases.length > 0"
        class="rounded-xl bg-black/20 p-3 text-xs space-y-1"
      >
        <div class="text-muted font-medium">当前活跃原生租约</div>
        <div
          v-for="lease in store.nativeStatus.active_leases"
          :key="lease.lease_id"
          class="flex items-center justify-between font-mono text-[11px]"
        >
          <span class="text-amber-300">{{ lease.game_id }}/{{ lease.account_tag }} ({{ lease.purpose }})</span>
          <span class="text-muted">{{ lease.lease_id }}</span>
        </div>
      </div>
    </div>

    <!-- Live CDP screenshot -->
    <div class="surface-card rounded-2xl p-5 flex flex-col gap-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-3">
          <h3 class="text-sm font-semibold">共享浏览器 CDP 实时画面</h3>
          <div class="inline-flex rounded-lg border border-theme p-0.5 text-xs">
            <button
              type="button"
              class="rounded-md px-2.5 py-1 transition"
              :class="selectedShotPool === 'task' ? 'bg-sky-500 text-slate-950 font-semibold' : 'text-muted'"
              @click="switchShotPool('task')"
            >
              任务池 (:{{ store.browserStatus?.cdp_port ?? 9222 }})
            </button>
            <button
              type="button"
              class="rounded-md px-2.5 py-1 transition"
              :class="selectedShotPool === 'login' ? 'bg-sky-500 text-slate-950 font-semibold' : 'text-muted'"
              @click="switchShotPool('login')"
            >
              登录池 (:{{ store.browserStatus?.login_cdp_port ?? 9223 }})
            </button>
          </div>
        </div>
        <div class="flex items-center gap-2">
          <button
            type="button"
            :disabled="!selectedPoolStatus?.running"
            class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs hover:border-sky-400/60 disabled:opacity-40"
            @click="captureShot"
          >
            <Camera class="h-3.5 w-3.5" /> 截取一帧
          </button>
          <button
            type="button"
            :disabled="!selectedPoolStatus?.running"
            class="rounded-lg border px-3 py-1.5 text-xs disabled:opacity-40"
            :class="autoRefreshShot ? 'border-sky-400 bg-sky-500/15 text-sky-300' : 'border-theme text-muted'"
            @click="toggleAutoShot"
          >
            {{ autoRefreshShot ? '停止自动刷新' : '自动刷新画面' }}
          </button>
        </div>
      </div>
      <div class="flex aspect-video w-full max-h-[420px] items-center justify-center overflow-hidden rounded-xl border border-theme bg-[#05080f]">
        <img
          v-if="screenshotUrl && selectedPoolStatus?.running"
          :src="screenshotUrl"
          alt="CDP screenshot"
          class="h-full w-full object-contain"
        />
        <div v-else class="text-center text-xs text-muted">
          {{ selectedPoolStatus?.running ? '点击「截取一帧」通过 CDP 查看当前画面' : `共享浏览器 [${selectedShotPool}] 当前未运行` }}
        </div>
      </div>
    </div>

    <!-- Profiles list -->
    <div class="surface-card rounded-2xl p-5">
      <div class="flex items-center justify-between">
        <h3 class="text-sm font-semibold">持久化浏览器 Profile（登录态隔离目录）</h3>
        <button type="button" class="text-xs text-sky-400 hover:underline" @click="refreshBrowserProfiles(false)">
          刷新
        </button>
      </div>
      <div v-if="store.browserProfiles.length === 0" class="mt-3 text-xs text-muted">
        暂无持久化 Profile，执行首次登录或任务后将自动创建。
      </div>
      <div v-else class="mt-3 overflow-x-auto">
        <table class="w-full text-left text-xs">
          <thead class="border-b border-theme text-muted">
            <tr>
              <th class="pb-2 pr-3 font-medium">游戏</th>
              <th class="pb-2 pr-3 font-medium">账号标签</th>
              <th class="pb-2 pr-3 font-medium">占用空间</th>
              <th class="pb-2 pr-3 font-medium">状态</th>
              <th class="pb-2 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-white/5">
            <tr v-for="p in store.browserProfiles" :key="`${p.game_id}/${p.account_tag}`">
              <td class="py-2.5 pr-3 font-medium">{{ p.game_id }}</td>
              <td class="py-2.5 pr-3 font-mono">{{ p.account_tag }}</td>
              <td class="py-2.5 pr-3 font-mono text-muted">{{ p.size_mb }} MB</td>
              <td class="py-2.5 pr-3">
                <StatusBadge
                  :tone="p.active ? (p.active_pool === 'login' ? 'info' : 'ok') : 'muted'"
                  :pulse="p.active"
                  :label="p.active ? `当前加载 (${p.active_pool || 'task'})` : '磁盘持久化'"
                />
              </td>
              <td class="py-2.5 text-right">
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-rose-400 hover:bg-rose-500/10"
                  @click="deleteProfile(p.game_id, p.account_tag)"
                >
                  <Trash2 class="h-3.5 w-3.5" /> 清除登录态
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>
