<script setup lang="ts">
import { onBeforeUnmount, onMounted } from 'vue'
import {
  LayoutDashboard,
  Store,
  ListOrdered,
  Globe,
  Terminal,
  Settings,
  Sun,
  Moon,
  RefreshCw,
  KeyRound,
  Cloud,
  ArrowUpCircle,
  X,
} from 'lucide-vue-next'
import {
  applyTheme,
  dismissUpdateBanner,
  refreshAll,
  refreshOverview,
  store,
  verifyAndSaveToken,
  type NavTab,
} from './stores/manager'
import DashboardView from './views/DashboardView.vue'
import CatalogView from './views/CatalogView.vue'
import QueueView from './views/QueueView.vue'
import BrowserView from './views/BrowserView.vue'
import LogsView from './views/LogsView.vue'
import GatewaySettingsView from './views/GatewaySettingsView.vue'
import JobDrawer from './components/JobDrawer.vue'

const navItems: { id: NavTab; label: string; icon: unknown }[] = [
  { id: 'dashboard', label: '总览仪表盘', icon: LayoutDashboard },
  { id: 'catalog', label: '游戏商店', icon: Store },
  { id: 'queue', label: '任务队列', icon: ListOrdered },
  { id: 'browser', label: '共享浏览器', icon: Globe },
  { id: 'logs', label: '日志中心', icon: Terminal },
  { id: 'settings', label: '网关与设置', icon: Settings },
]

let pollTimer: number | null = null

function toggleTheme() {
  applyTheme(store.theme === 'dark' ? 'light' : 'dark')
}

async function submitToken() {
  await verifyAndSaveToken(store.tokenInput)
}

onMounted(() => {
  applyTheme(store.theme)
  refreshAll()
  pollTimer = window.setInterval(() => {
    if (store.authenticated) refreshOverview(true)
  }, 6000)
})

onBeforeUnmount(() => {
  if (pollTimer !== null) clearInterval(pollTimer)
})
</script>

<template>
  <div class="flex min-h-screen">
    <!-- Sidebar -->
    <aside class="surface-card hidden w-60 shrink-0 flex-col border-r p-4 md:flex">
      <div class="flex items-center gap-2.5 px-2 pb-5 border-b border-theme">
        <div class="flex h-9 w-9 items-center justify-center rounded-xl bg-gradient-to-br from-sky-400 to-indigo-500 text-slate-950 shadow-lg shadow-sky-500/20">
          <Cloud class="h-5 w-5" />
        </div>
        <div>
          <div class="text-sm font-bold tracking-tight">CloudGameManager</div>
          <div class="text-[11px] text-muted">云游戏统一底座</div>
        </div>
      </div>

      <nav class="mt-4 flex-1 space-y-1">
        <button
          v-for="item in navItems"
          :key="item.id"
          type="button"
          class="flex w-full items-center gap-2.5 rounded-xl px-3 py-2.5 text-xs font-medium transition"
          :class="
            store.activeTab === item.id
              ? 'bg-sky-500/15 text-sky-400 font-semibold'
              : 'text-muted hover:bg-white/[0.04] hover:text-[var(--text-primary)]'
          "
          @click="store.activeTab = item.id"
        >
          <component :is="item.icon" class="h-4 w-4" />
          <span>{{ item.label }}</span>
          <span
            v-if="item.id === 'queue' && (store.queue.current || store.queue.waiting_count > 0 || store.queue.login_current || (store.queue.login_waiting_count || 0) > 0)"
            class="ml-auto rounded-full bg-sky-500/20 px-1.5 py-0.5 font-mono text-[10px] text-sky-300"
          >
            {{ (store.queue.current ? 1 : 0) + store.queue.waiting_count + (store.queue.login_current ? 1 : 0) + (store.queue.login_waiting_count || 0) }}
          </span>
        </button>
      </nav>

      <div class="border-t border-theme pt-3 text-[11px] text-muted flex items-center justify-between px-2">
        <span>v{{ store.systemInfo?.version || '0.1.0' }}</span>
        <span>{{ store.systemInfo?.running_in_docker ? 'Docker' : 'Host' }}</span>
      </div>
    </aside>

    <!-- Main Content -->
    <div class="flex flex-1 flex-col min-w-0">
      <header class="surface-card sticky top-0 z-30 flex items-center justify-between gap-3 border-b px-4 py-3 sm:px-6">
        <div class="flex items-center gap-2 md:hidden">
          <Cloud class="h-5 w-5 text-sky-400" />
          <span class="text-sm font-bold">CloudGameManager</span>
        </div>
        <div class="hidden text-sm font-semibold md:block">
          {{ navItems.find((i) => i.id === store.activeTab)?.label }}
        </div>

        <div class="flex items-center gap-2">
          <button
            v-if="store.updateStatus?.update_available"
            type="button"
            class="inline-flex items-center gap-1.5 rounded-lg border border-amber-400/40 bg-amber-500/15 px-2.5 py-1.5 text-xs font-medium text-amber-300 hover:bg-amber-500/25"
            title="点击前往设置页查看并更新 CloudGameManager"
            @click="store.activeTab = 'settings'"
          >
            <ArrowUpCircle class="h-3.5 w-3.5" />
            <span class="hidden sm:inline">发现新版本</span>
          </button>
          <button
            type="button"
            class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs hover:border-sky-400/60"
            @click="refreshAll"
          >
            <RefreshCw class="h-3.5 w-3.5" :class="{ 'animate-spin': store.loading }" />
            <span class="hidden sm:inline">刷新</span>
          </button>
          <button
            type="button"
            class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs hover:border-sky-400/60"
            @click="store.authModalOpen = true"
          >
            <KeyRound class="h-3.5 w-3.5" />
            <span class="hidden sm:inline">令牌</span>
          </button>
          <button
            type="button"
            class="elevated-card rounded-lg p-1.5 hover:border-sky-400/60"
            :title="store.theme === 'dark' ? '切换浅色主题' : '切换深色主题'"
            @click="toggleTheme"
          >
            <component :is="store.theme === 'dark' ? Sun : Moon" class="h-4 w-4" />
          </button>
        </div>
      </header>

      <!-- Mobile bottom/top nav -->
      <div class="surface-card flex gap-1 overflow-x-auto border-b px-3 py-2 md:hidden">
        <button
          v-for="item in navItems"
          :key="item.id"
          type="button"
          class="shrink-0 rounded-lg px-3 py-1.5 text-xs font-medium"
          :class="store.activeTab === item.id ? 'bg-sky-500 text-slate-950 font-semibold' : 'text-muted'"
          @click="store.activeTab = item.id"
        >
          {{ item.label }}
        </button>
      </div>

      <main class="mx-auto w-full max-w-7xl flex-1 p-4 sm:p-6">
        <!-- First-entry / available self-update reminder banner -->
        <div
          v-if="
            store.authenticated &&
            store.updateStatus?.update_available &&
            store.updateBannerDismissedSha !== (store.updateStatus.remote_sha || 'dismissed') &&
            !['pending', 'running'].includes(store.updateStatus.active_job?.status || '')
          "
          class="mb-4 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-400/40 bg-amber-500/12 px-4 py-3 text-xs text-amber-200"
        >
          <div class="flex items-start gap-2.5 min-w-0">
            <ArrowUpCircle class="mt-0.5 h-4 w-4 shrink-0 text-amber-300" />
            <div class="min-w-0">
              <div class="font-semibold text-amber-200">
                发现 CloudGameManager 新版本
                <span class="ml-1 font-mono text-[11px] text-amber-300/90">
                  ({{ (store.updateStatus.current_sha || '?').slice(0, 8) }} → {{ (store.updateStatus.remote_sha || 'latest').slice(0, 8) }})
                </span>
              </div>
              <div v-if="store.updateStatus.commits?.[0]?.message" class="mt-0.5 truncate text-[11px] text-amber-100/80">
                最新提交：{{ store.updateStatus.commits[0].message }}
              </div>
            </div>
          </div>
          <div class="flex items-center gap-2 shrink-0">
            <button
              type="button"
              class="rounded-lg bg-amber-400 px-3 py-1.5 text-xs font-semibold text-slate-950 hover:bg-amber-300"
              @click="store.activeTab = 'settings'"
            >
              前往更新
            </button>
            <button
              type="button"
              class="rounded-lg border border-amber-300/30 p-1.5 text-amber-200/80 hover:bg-amber-500/20 hover:text-amber-100"
              title="稍后提醒"
              @click="dismissUpdateBanner"
            >
              <X class="h-3.5 w-3.5" />
            </button>
          </div>
        </div>

        <DashboardView v-if="store.activeTab === 'dashboard'" />
        <CatalogView v-else-if="store.activeTab === 'catalog'" />
        <QueueView v-else-if="store.activeTab === 'queue'" />
        <BrowserView v-else-if="store.activeTab === 'browser'" />
        <LogsView v-else-if="store.activeTab === 'logs'" />
        <GatewaySettingsView v-else-if="store.activeTab === 'settings'" />
      </main>
    </div>

    <!-- Live install job drawer -->
    <JobDrawer />

    <!-- Token auth modal -->
    <div
      v-if="store.authModalOpen"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-xs"
    >
      <div class="surface-card w-full max-w-sm rounded-2xl p-5 shadow-2xl space-y-4">
        <div class="flex items-center gap-2">
          <KeyRound class="h-5 w-5 text-sky-400" />
          <h3 class="text-base font-semibold">访问令牌认证</h3>
        </div>
        <p class="text-xs text-muted">请输入服务端配置的 CGM_ACCESS_TOKEN（若服务端未启用鉴权可直接留空确认）。</p>
        <input
          v-model="store.tokenInput"
          type="password"
          placeholder="输入访问令牌..."
          class="input-field"
          @keyup.enter="submitToken"
        />
        <div class="flex justify-end gap-2">
          <button
            v-if="store.authenticated"
            type="button"
            class="elevated-card rounded-lg px-3.5 py-2 text-xs"
            @click="store.authModalOpen = false"
          >
            关闭
          </button>
          <button
            type="button"
            class="rounded-lg bg-sky-500 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-sky-400"
            @click="submitToken"
          >
            验证并保存
          </button>
        </div>
      </div>
    </div>

    <!-- Toast notifications -->
    <div class="fixed bottom-4 right-4 z-50 flex flex-col gap-2 max-w-sm">
      <div
        v-for="t in store.toasts"
        :key="t.id"
        class="rounded-xl border px-4 py-2.5 text-xs font-medium shadow-xl backdrop-blur"
        :class="
          t.kind === 'success'
            ? 'border-emerald-500/40 bg-emerald-950/90 text-emerald-200'
            : t.kind === 'error'
              ? 'border-rose-500/40 bg-rose-950/90 text-rose-200'
              : t.kind === 'warn'
                ? 'border-amber-400/50 bg-amber-950/95 text-amber-200'
                : 'border-sky-500/40 bg-slate-900/95 text-sky-200'
        "
      >
        {{ t.text }}
      </div>
    </div>
  </div>
</template>
