<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  Cpu,
  Globe,
  HardDrive,
  ListOrdered,
  Play,
  Square,
  RotateCw,
  ExternalLink,
  Container,
  Server,
  Gamepad2,
  CheckCircle2,
  XCircle,
  ArrowUpCircle,
} from 'lucide-vue-next'
import { apiRequest, withTokenQuery } from '../api/client'
import { notify, refreshOverview, store } from '../stores/manager'
import StatusBadge from '../components/StatusBadge.vue'

const busyGame = ref<string | null>(null)

const installedGames = computed(() => store.catalog.filter((g) => g.installed))

function processTone(state: string): 'ok' | 'warn' | 'err' | 'muted' {
  if (state === 'running') return 'ok'
  if (state === 'starting') return 'warn'
  if (state === 'error') return 'err'
  return 'muted'
}

function processLabel(state: string): string {
  const map: Record<string, string> = {
    running: '运行中',
    starting: '启动中',
    stopped: '已停止',
    error: '异常退出',
    not_installed: '未安装',
  }
  return map[state] || state
}

async function controlGame(gameId: string, action: 'start' | 'stop' | 'restart') {
  busyGame.value = gameId
  try {
    const res = await apiRequest(`/api/manager/games/${encodeURIComponent(gameId)}/${action}`, { method: 'POST' })
    notify(res.message || `${gameId} ${action} 成功`, 'success')
    await refreshOverview(true)
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  } finally {
    busyGame.value = null
  }
}

function openNativeConsole(url: string) {
  window.open(withTokenQuery(url), '_blank', 'noopener')
}
</script>

<template>
  <div class="space-y-6">
    <!-- Top KPI cards -->
    <div class="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
      <div class="surface-card rounded-2xl p-4">
        <div class="flex items-center justify-between">
          <span class="text-xs font-medium text-muted">运行环境</span>
          <component
            :is="store.systemInfo?.running_in_docker ? Container : Server"
            class="h-4 w-4 text-sky-400"
          />
        </div>
        <div class="mt-2 flex items-baseline gap-2">
          <span class="text-xl font-semibold">
            {{ store.systemInfo?.running_in_docker ? 'Docker 容器' : '本机宿主' }}
          </span>
          <span class="text-xs text-muted">v{{ store.systemInfo?.version || '-' }}</span>
        </div>
        <div class="mt-2 flex items-center gap-3 text-xs text-muted">
          <span class="inline-flex items-center gap-1">
            <Cpu class="h-3.5 w-3.5" /> CPU {{ store.systemInfo?.resources.cpu_percent ?? 0 }}%
          </span>
          <span class="inline-flex items-center gap-1">
            <HardDrive class="h-3.5 w-3.5" /> 内存 {{ store.systemInfo?.resources.memory_percent ?? 0 }}%
          </span>
        </div>
      </div>

      <div class="surface-card rounded-2xl p-4 cursor-pointer hover:border-sky-500/50 transition" @click="store.activeTab = 'browser'">
        <div class="flex items-center justify-between">
          <span class="text-xs font-medium text-muted">双共享浏览器（任务 + 登录）</span>
          <Globe class="h-4 w-4 text-emerald-400" />
        </div>
        <div class="mt-2 flex flex-wrap items-center gap-2">
          <StatusBadge
            :tone="store.browserStatus?.running ? 'ok' : 'muted'"
            :pulse="Boolean(store.browserStatus?.running)"
            :label="`任务 :${store.browserStatus?.cdp_port ?? 9222} ${store.browserStatus?.running ? '活跃' : '休眠'}`"
          />
          <StatusBadge
            :tone="store.browserStatus?.pools?.login?.running ? 'info' : 'muted'"
            :pulse="Boolean(store.browserStatus?.pools?.login?.running)"
            :label="`登录 :${store.browserStatus?.login_cdp_port ?? 9223} ${store.browserStatus?.pools?.login?.running ? '活跃' : '休眠'}`"
          />
        </div>
        <p class="mt-2 truncate text-xs text-muted">
          <template v-if="store.browserStatus?.lease">
            任务占用：{{ store.browserStatus.lease.game_id }}/{{ store.browserStatus.lease.account_tag }}
          </template>
          <template v-else-if="store.browserStatus?.pools?.login?.lease">
            登录占用：{{ store.browserStatus.pools.login.lease.game_id }}/{{ store.browserStatus.pools.login.lease.account_tag }}
          </template>
          <template v-else>
            任务与登录物理隔离 · 按需拉起
          </template>
        </p>
      </div>

      <div class="surface-card rounded-2xl p-4 cursor-pointer hover:border-sky-500/50 transition" @click="store.activeTab = 'catalog'">
        <div class="flex items-center justify-between">
          <span class="text-xs font-medium text-muted">云游戏引擎</span>
          <Gamepad2 class="h-4 w-4 text-indigo-400" />
        </div>
        <div class="mt-2 flex items-baseline gap-2">
          <span class="text-xl font-semibold">{{ store.systemInfo?.running_count ?? 0 }}</span>
          <span class="text-xs text-muted">/ {{ store.systemInfo?.installed_count ?? 0 }} 已安装</span>
        </div>
        <p class="mt-2 text-xs text-muted">支持目录内共 {{ store.catalog.length }} 个云游戏项目</p>
      </div>

      <div class="surface-card rounded-2xl p-4 cursor-pointer hover:border-sky-500/50 transition" @click="store.activeTab = 'queue'">
        <div class="flex items-center justify-between">
          <span class="text-xs font-medium text-muted">双串行队列（任务 / 登录）</span>
          <ListOrdered class="h-4 w-4 text-amber-400" />
        </div>
        <div class="mt-2 flex flex-wrap items-center gap-2">
          <StatusBadge
            :tone="store.queue.current ? 'info' : 'muted'"
            :pulse="Boolean(store.queue.current)"
            :label="store.queue.current ? '任务执行中' : '任务空闲'"
          />
          <StatusBadge
            :tone="store.queue.login_current ? 'warn' : 'muted'"
            :pulse="Boolean(store.queue.login_current)"
            :label="store.queue.login_current ? '登录会话中' : '登录空闲'"
          />
        </div>
        <p class="mt-2 truncate text-xs text-muted">
          等待：任务 {{ store.queue.waiting_count }} · 登录 {{ store.queue.login_waiting_count ?? 0 }}
        </p>
      </div>
    </div>

    <!-- Self-update available banner -->
    <div
      v-if="store.updateStatus?.update_available"
      class="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-xs"
    >
      <div class="flex items-center gap-2 text-amber-200">
        <ArrowUpCircle class="h-4 w-4 shrink-0 text-amber-400" />
        <span>
          检测到 CloudGameManager 新版本
          <span class="font-mono font-semibold">{{ store.updateStatus.remote_sha.slice(0, 7) }}</span>
          （当前 <span class="font-mono">{{ store.updateStatus.current_sha ? store.updateStatus.current_sha.slice(0, 7) : 'unknown' }}</span>），无需重建 Docker 镜像即可在线热更新。
        </span>
      </div>
      <button
        type="button"
        class="rounded-lg bg-amber-400 px-3 py-1.5 text-xs font-semibold text-slate-950 hover:bg-amber-300"
        @click="store.activeTab = 'settings'"
      >
        前往更新 →
      </button>
    </div>

    <!-- Toolchain status bar -->
    <div class="surface-card flex flex-wrap items-center justify-between gap-3 rounded-2xl px-4 py-3 text-xs">
      <div class="flex flex-wrap items-center gap-4">
        <span class="font-medium text-muted">底座工具检测：</span>
        <span class="inline-flex items-center gap-1.5">
          <component :is="store.systemInfo?.tools.git ? CheckCircle2 : XCircle" class="h-3.5 w-3.5" :class="store.systemInfo?.tools.git ? 'text-emerald-400' : 'text-rose-400'" />
          Git {{ store.systemInfo?.tools.git ? '已就绪' : '未找到' }}
        </span>
        <span class="inline-flex items-center gap-1.5">
          <component :is="store.systemInfo?.tools.git_lfs ? CheckCircle2 : XCircle" class="h-3.5 w-3.5" :class="store.systemInfo?.tools.git_lfs ? 'text-emerald-400' : 'text-amber-400'" />
          git-lfs {{ store.systemInfo?.tools.git_lfs ? '已就绪' : '未安装' }}
        </span>
        <span class="inline-flex items-center gap-1.5">
          <component :is="store.systemInfo?.tools.uv ? CheckCircle2 : XCircle" class="h-3.5 w-3.5" :class="store.systemInfo?.tools.uv ? 'text-emerald-400' : 'text-amber-400'" />
          uv {{ store.systemInfo?.tools.uv ? '已就绪（极速安装）' : '未安装（回退 pip）' }}
        </span>
        <span class="inline-flex items-center gap-1.5">
          <component :is="store.systemInfo?.tools.browser ? CheckCircle2 : XCircle" class="h-3.5 w-3.5" :class="store.systemInfo?.tools.browser ? 'text-emerald-400' : 'text-rose-400'" />
          Chromium {{ store.systemInfo?.tools.browser ? store.systemInfo.tools.browser : '未检测到' }}
        </span>
        <span class="inline-flex items-center gap-1.5">
          <component :is="store.systemInfo?.tools.chromedriver ? CheckCircle2 : XCircle" class="h-3.5 w-3.5" :class="store.systemInfo?.tools.chromedriver ? 'text-emerald-400' : 'text-amber-400'" />
          chromedriver {{ store.systemInfo?.tools.chromedriver ? '已就绪' : '未检测到' }}
        </span>
        <span class="inline-flex items-center gap-1.5">
          <component :is="store.systemInfo?.tools.dotnet ? CheckCircle2 : XCircle" class="h-3.5 w-3.5" :class="store.systemInfo?.tools.dotnet ? 'text-emerald-400' : 'text-slate-400'" />
          dotnet {{ store.systemInfo?.tools.dotnet ? '已就绪' : '未安装（BGI 使用预构建包）' }}
        </span>
      </div>
      <span class="text-muted">数据目录：{{ store.systemInfo?.data_dir }}</span>
    </div>

    <!-- Installed games section -->
    <div class="space-y-3">
      <div class="flex items-center justify-between">
        <h2 class="text-sm font-semibold tracking-wide">已安装的云游戏服务</h2>
        <button
          type="button"
          class="text-xs font-medium text-sky-400 hover:underline"
          @click="store.activeTab = 'catalog'"
        >
          前往游戏商店安装 →
        </button>
      </div>

      <div v-if="installedGames.length === 0" class="surface-card rounded-2xl p-10 text-center">
        <Gamepad2 class="mx-auto h-10 w-10 text-muted opacity-50" />
        <p class="mt-3 text-sm font-medium">还没有安装任何云游戏项目</p>
        <p class="mt-1 text-xs text-muted">前往「游戏商店」一键安装 OK-WW 等受支持的云游戏后端，或关联本地已有源码目录。</p>
        <button
          type="button"
          class="mt-4 rounded-xl bg-sky-500 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-sky-400"
          @click="store.activeTab = 'catalog'"
        >
          打开游戏商店
        </button>
      </div>

      <div v-else class="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <div
          v-for="item in installedGames"
          :key="item.spec.id"
          class="surface-card flex flex-col justify-between gap-4 rounded-2xl p-5"
        >
          <div class="flex items-start justify-between gap-3">
            <div>
              <div class="flex items-center gap-2.5">
                <h3 class="text-base font-semibold">{{ item.spec.name }}</h3>
                <StatusBadge
                  :tone="processTone(item.process.state)"
                  :pulse="item.process.running"
                  :label="processLabel(item.process.state)"
                />
              </div>
              <p class="mt-1 text-xs text-muted">
                {{ item.spec.game_name }} · 内部端口 :{{ item.instance?.port }} · 浏览器模式：{{ item.instance?.browser_mode?.toUpperCase() }}
              </p>
            </div>
            <span v-if="item.instance?.commit_sha" class="elevated-card rounded-md px-2 py-0.5 font-mono text-[11px] text-muted">
              #{{ item.instance.commit_sha }}
            </span>
          </div>

          <div class="grid grid-cols-3 gap-2 rounded-xl bg-black/20 p-3 text-xs">
            <div>
              <span class="text-muted">PID</span>
              <div class="mt-0.5 font-mono font-medium">{{ item.process.pid ?? '-' }}</div>
            </div>
            <div>
              <span class="text-muted">内存占用</span>
              <div class="mt-0.5 font-mono font-medium">{{ item.process.memory_mb }} MB</div>
            </div>
            <div>
              <span class="text-muted">转发前缀</span>
              <div class="mt-0.5 truncate font-mono text-sky-400">{{ item.gateway_prefix }}</div>
            </div>
          </div>

          <div class="flex flex-wrap items-center gap-2">
            <button
              v-if="!item.process.running"
              type="button"
              :disabled="busyGame === item.spec.id"
              class="inline-flex items-center gap-1.5 rounded-lg bg-emerald-500 px-3 py-1.5 text-xs font-semibold text-slate-950 hover:bg-emerald-400 disabled:opacity-50"
              @click="controlGame(item.spec.id, 'start')"
            >
              <Play class="h-3.5 w-3.5" /> 启动
            </button>
            <button
              v-else
              type="button"
              :disabled="busyGame === item.spec.id"
              class="inline-flex items-center gap-1.5 rounded-lg border border-rose-500/40 bg-rose-500/15 px-3 py-1.5 text-xs font-medium text-rose-300 hover:bg-rose-500/25 disabled:opacity-50"
              @click="controlGame(item.spec.id, 'stop')"
            >
              <Square class="h-3.5 w-3.5" /> 停止
            </button>
            <button
              type="button"
              :disabled="busyGame === item.spec.id"
              class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs hover:border-sky-400/60 disabled:opacity-50"
              @click="controlGame(item.spec.id, 'restart')"
            >
              <RotateCw class="h-3.5 w-3.5" /> 重启
            </button>
            <button
              v-if="item.process.running && item.webui_proxy_url"
              type="button"
              class="elevated-card ml-auto inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs text-sky-400 hover:border-sky-400/60"
              @click="openNativeConsole(item.webui_proxy_url)"
            >
              <ExternalLink class="h-3.5 w-3.5" /> 原生控制台
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
