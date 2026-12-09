<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { Play, Square, RotateCw, Camera, Trash2, ShieldAlert } from 'lucide-vue-next'
import { apiRequest, withTokenQuery } from '../api/client'
import { notify, refreshBrowserProfiles, refreshOverview, store } from '../stores/manager'
import StatusBadge from '../components/StatusBadge.vue'

const busy = ref(false)
const screenshotUrl = ref('')
const autoRefreshShot = ref(false)
let shotTimer: number | null = null

async function browserAction(action: 'start' | 'stop' | 'restart', force = false) {
  busy.value = true
  try {
    const res = await apiRequest(`/api/browser/${action}`, {
      method: 'POST',
      body: { force },
    })
    notify(res.message, 'success')
    await refreshOverview(true)
    await refreshBrowserProfiles(true)
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  } finally {
    busy.value = false
  }
}

function captureShot() {
  screenshotUrl.value = withTokenQuery(`/api/browser/screenshot?t=${Date.now()}`)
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
        <h2 class="text-base font-semibold">共享无头浏览器中心（BrowserHub）</h2>
        <p class="mt-0.5 text-xs text-muted">
          所有云游戏引擎共享唯一托管 Chromium（CDP），按「游戏 / 账号」热切换隔离 Profile 并在空闲时自动回收内存。
        </p>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <button
          v-if="!store.browserStatus?.running"
          type="button"
          :disabled="busy"
          class="inline-flex items-center gap-1.5 rounded-lg bg-emerald-500 px-3.5 py-1.5 text-xs font-semibold text-slate-950 hover:bg-emerald-400 disabled:opacity-50"
          @click="browserAction('start')"
        >
          <Play class="h-3.5 w-3.5" /> 启动浏览器
        </button>
        <template v-else>
          <button
            type="button"
            :disabled="busy"
            class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs hover:border-sky-400/60"
            @click="browserAction('restart')"
          >
            <RotateCw class="h-3.5 w-3.5" /> 重启
          </button>
          <button
            type="button"
            :disabled="busy"
            class="inline-flex items-center gap-1.5 rounded-lg border border-rose-500/40 bg-rose-500/15 px-3 py-1.5 text-xs text-rose-300 hover:bg-rose-500/25"
            @click="browserAction('stop', false)"
          >
            <Square class="h-3.5 w-3.5" /> 停止
          </button>
          <button
            v-if="store.browserStatus?.lease"
            type="button"
            :disabled="busy"
            class="inline-flex items-center gap-1.5 rounded-lg bg-rose-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-rose-500"
            @click="browserAction('stop', true)"
          >
            <ShieldAlert class="h-3.5 w-3.5" /> 强制释放并停止
          </button>
        </template>
      </div>
    </div>

    <div class="grid grid-cols-1 gap-4 lg:grid-cols-3">
      <!-- Status metrics -->
      <div class="surface-card rounded-2xl p-5 space-y-4">
        <div class="flex items-center justify-between">
          <h3 class="text-sm font-semibold">运行指标</h3>
          <StatusBadge
            :tone="store.browserStatus?.running ? 'ok' : 'muted'"
            :pulse="Boolean(store.browserStatus?.running)"
            :label="store.browserStatus?.running ? '运行中' : '已休眠'"
          />
        </div>
        <dl class="space-y-2.5 text-xs">
          <div class="flex justify-between gap-2">
            <dt class="text-muted">CDP 端点</dt>
            <dd class="font-mono text-sky-400">{{ store.browserStatus?.cdp_url || '-' }}</dd>
          </div>
          <div class="flex justify-between gap-2">
            <dt class="text-muted">内核版本</dt>
            <dd class="truncate font-mono">{{ store.browserStatus?.browser_version || '-' }}</dd>
          </div>
          <div class="flex justify-between gap-2">
            <dt class="text-muted">PID / 进程数</dt>
            <dd class="font-mono">
              {{ store.browserStatus?.pid ?? '-' }} / {{ store.browserStatus?.process_count ?? 0 }}
            </dd>
          </div>
          <div class="flex justify-between gap-2">
            <dt class="text-muted">内存占用</dt>
            <dd class="font-mono">{{ store.browserStatus?.memory_mb ?? 0 }} MB</dd>
          </div>
          <div class="flex justify-between gap-2">
            <dt class="text-muted">空闲回收阈值</dt>
            <dd class="font-mono">
              {{ store.browserStatus?.idle_timeout_sec ? `${store.browserStatus.idle_timeout_sec}s` : '永不自动关闭' }}
            </dd>
          </div>
          <div class="flex justify-between gap-2">
            <dt class="text-muted">当前 Profile</dt>
            <dd class="font-mono">
              {{ store.browserStatus?.active_game_id ? `${store.browserStatus.active_game_id}/${store.browserStatus.active_account_tag}` : '-' }}
            </dd>
          </div>
          <div class="flex justify-between gap-2">
            <dt class="text-muted">独占租约</dt>
            <dd class="font-mono text-amber-300">
              {{ store.browserStatus?.lease ? `${store.browserStatus.lease.game_id}/${store.browserStatus.lease.account_tag} (${store.browserStatus.lease.purpose})` : '空闲' }}
            </dd>
          </div>
        </dl>
      </div>

      <!-- Live CDP screenshot -->
      <div class="surface-card rounded-2xl p-5 lg:col-span-2 flex flex-col gap-3">
        <div class="flex items-center justify-between">
          <h3 class="text-sm font-semibold">共享浏览器 CDP 实时画面</h3>
          <div class="flex items-center gap-2">
            <button
              type="button"
              :disabled="!store.browserStatus?.running"
              class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs hover:border-sky-400/60 disabled:opacity-40"
              @click="captureShot"
            >
              <Camera class="h-3.5 w-3.5" /> 截取一帧
            </button>
            <button
              type="button"
              :disabled="!store.browserStatus?.running"
              class="rounded-lg border px-3 py-1.5 text-xs disabled:opacity-40"
              :class="autoRefreshShot ? 'border-sky-400 bg-sky-500/15 text-sky-300' : 'border-theme text-muted'"
              @click="toggleAutoShot"
            >
              {{ autoRefreshShot ? '停止自动刷新' : '自动刷新画面' }}
            </button>
          </div>
        </div>
        <div class="flex aspect-video w-full items-center justify-center overflow-hidden rounded-xl border border-theme bg-[#05080f]">
          <img
            v-if="screenshotUrl && store.browserStatus?.running"
            :src="screenshotUrl"
            alt="CDP screenshot"
            class="h-full w-full object-contain"
          />
          <div v-else class="text-center text-xs text-muted">
            {{ store.browserStatus?.running ? '点击「截取一帧」通过 CDP 查看当前画面' : '共享浏览器当前未运行' }}
          </div>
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
                <StatusBadge :tone="p.active ? 'ok' : 'muted'" :pulse="p.active" :label="p.active ? '当前加载' : '磁盘持久化'" />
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
