<script setup lang="ts">
import { reactive, ref } from 'vue'
import {
  Download,
  RefreshCw,
  Trash2,
  Settings2,
  Play,
  Square,
  Terminal,
  ExternalLink,
  X,
} from 'lucide-vue-next'
import { apiRequest, withTokenQuery } from '../api/client'
import { notify, openJobDrawer, refreshAll, store } from '../stores/manager'
import type { GameView, JobRecord } from '../types'
import StatusBadge from '../components/StatusBadge.vue'

const installModalGame = ref<GameView | null>(null)
const configModalGame = ref<GameView | null>(null)
const uninstallTarget = ref<GameView | null>(null)
const keepDataOnUninstall = ref(true)

const installForm = reactive({
  install_mode: 'git' as 'git' | 'local',
  repo_url: '',
  branch: 'main',
  local_source_path: '',
  port: 15074,
  browser_mode: 'cdp' as 'cdp' | 'exclusive',
  transport_mode: 'browser' as 'browser' | 'native',
  auto_start: false,
  auto_wake: true,
  skip_deps: false,
  reinstall: false,
})

const configForm = reactive({
  port: 15074,
  repo_url: '',
  branch: 'main',
  browser_mode: 'cdp' as 'cdp' | 'exclusive',
  transport_mode: 'browser' as 'browser' | 'native',
  auto_start: false,
  auto_restart: false,
  auto_wake: true,
  extra_env_text: '',
})

function openInstallModal(game: GameView, reinstall = false) {
  installModalGame.value = game
  installForm.install_mode = game.instance?.install_mode || 'git'
  installForm.repo_url = game.instance?.repo_url || game.spec.default_repo_url
  installForm.branch = game.instance?.branch || game.spec.default_branch
  installForm.local_source_path = game.instance?.local_source_path || ''
  installForm.port = game.instance?.port || game.spec.default_port
  installForm.browser_mode = game.instance?.browser_mode || 'cdp'
  installForm.transport_mode = game.instance?.transport_mode || game.spec.default_transport_mode || 'browser'
  installForm.auto_start = game.instance?.auto_start || false
  installForm.auto_wake = game.instance?.auto_wake ?? true
  installForm.skip_deps = false
  installForm.reinstall = reinstall
}

async function submitInstall() {
  if (!installModalGame.value) return
  const gid = installModalGame.value.spec.id
  const endpoint = installForm.reinstall
    ? `/api/manager/games/${encodeURIComponent(gid)}/reinstall`
    : `/api/manager/games/${encodeURIComponent(gid)}/install`
  try {
    const res = await apiRequest<JobRecord>(endpoint, {
      method: 'POST',
      body: { ...installForm },
    })
    installModalGame.value = null
    openJobDrawer(res.data)
    notify(`已启动 ${gid} 安装任务`, 'info')
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  }
}

async function triggerUpdate(game: GameView) {
  try {
    const res = await apiRequest<JobRecord>(`/api/manager/games/${encodeURIComponent(game.spec.id)}/update`, {
      method: 'POST',
      body: {},
    })
    openJobDrawer(res.data)
    notify(`已启动 ${game.spec.id} 更新任务`, 'info')
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  }
}

async function confirmUninstall() {
  if (!uninstallTarget.value) return
  const gid = uninstallTarget.value.spec.id
  try {
    const res = await apiRequest<JobRecord>(
      `/api/manager/games/${encodeURIComponent(gid)}?keep_data=${keepDataOnUninstall.value}`,
      { method: 'DELETE' },
    )
    uninstallTarget.value = null
    openJobDrawer(res.data)
    notify(`已启动 ${gid} 卸载任务`, 'info')
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  }
}

function openConfigModal(game: GameView) {
  if (!game.instance) return
  configModalGame.value = game
  configForm.port = game.instance.port
  configForm.repo_url = game.instance.repo_url || game.spec.default_repo_url
  configForm.branch = game.instance.branch
  configForm.browser_mode = game.instance.browser_mode
  configForm.transport_mode = game.instance.transport_mode || 'browser'
  configForm.auto_start = game.instance.auto_start
  configForm.auto_restart = game.instance.auto_restart
  configForm.auto_wake = game.instance.auto_wake
  configForm.extra_env_text = Object.entries(game.instance.extra_env || {})
    .map(([k, v]) => `${k}=${v}`)
    .join('\n')
}

async function saveConfig() {
  if (!configModalGame.value) return
  const gid = configModalGame.value.spec.id
  const extra_env: Record<string, string> = {}
  for (const line of configForm.extra_env_text.split('\n')) {
    const trimmed = line.trim()
    if (!trimmed || trimmed.startsWith('#')) continue
    const eq = trimmed.indexOf('=')
    if (eq > 0) {
      extra_env[trimmed.slice(0, eq).trim()] = trimmed.slice(eq + 1).trim()
    }
  }
  try {
    const res = await apiRequest(`/api/manager/games/${encodeURIComponent(gid)}/config`, {
      method: 'PUT',
      body: {
        port: configForm.port,
        repo_url: configForm.repo_url.trim(),
        branch: configForm.branch.trim(),
        browser_mode: configForm.browser_mode,
        transport_mode: configForm.transport_mode,
        auto_start: configForm.auto_start,
        auto_restart: configForm.auto_restart,
        auto_wake: configForm.auto_wake,
        extra_env,
      },
    })
    configModalGame.value = null
    notify(res.message || '配置已保存', 'success')
    await refreshAll()
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  }
}

async function toggleProcess(game: GameView) {
  const action = game.process.running ? 'stop' : 'start'
  try {
    const res = await apiRequest(`/api/manager/games/${encodeURIComponent(game.spec.id)}/${action}`, { method: 'POST' })
    notify(res.message, 'success')
    await refreshAll()
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  }
}

function openNativeConsole(url: string) {
  window.open(withTokenQuery(url), '_blank', 'noopener')
}
</script>

<template>
  <div class="space-y-5">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div>
        <h2 class="text-base font-semibold">支持的云游戏项目目录</h2>
        <p class="mt-0.5 text-xs text-muted">
          每个项目使用独立运行时环境（Python 虚拟环境或原生 .NET/二进制目录）隔离依赖，并接入共享无头浏览器中心与全局任务队列。
        </p>
      </div>
    </div>

    <div class="grid grid-cols-1 gap-4 xl:grid-cols-2">
      <div v-for="game in store.catalog" :key="game.spec.id" class="surface-card flex flex-col gap-4 rounded-2xl p-5">
        <div class="flex items-start justify-between gap-3">
          <div>
            <div class="flex flex-wrap items-center gap-2">
              <h3 class="text-base font-semibold">{{ game.spec.name }}</h3>
              <StatusBadge
                v-if="game.active_job"
                tone="info"
                pulse
                :label="`${game.active_job.action} ${game.active_job.progress}%`"
              />
              <StatusBadge
                v-else-if="game.installed"
                :tone="game.process.running ? 'ok' : 'muted'"
                :pulse="game.process.running"
                :label="game.process.running ? '已安装 · 运行中' : '已安装 · 已停止'"
              />
              <StatusBadge v-else tone="muted" label="未安装" />
              <StatusBadge
                v-if="game.installed && game.instance?.transport_mode === 'native'"
                tone="info"
                label="原生协议"
              />
            </div>
            <p class="mt-1 text-xs font-medium text-sky-400">{{ game.spec.game_name }}</p>
            <p class="mt-2 text-xs leading-relaxed text-muted">{{ game.spec.description }}</p>
          </div>
        </div>

        <div class="flex flex-wrap gap-1.5">
          <span
            v-for="tag in game.spec.tags"
            :key="tag"
            class="elevated-card rounded-md px-2 py-0.5 text-[11px] text-muted"
          >
            {{ tag }}
          </span>
        </div>

        <div v-if="game.installed && game.instance" class="grid grid-cols-2 gap-2 rounded-xl bg-black/20 p-3 text-xs sm:grid-cols-4">
          <div>
            <span class="text-muted">来源模式</span>
            <div class="mt-0.5 font-medium">{{ game.instance.install_mode === 'local' ? '本地目录' : 'Git 仓库' }}</div>
          </div>
          <div>
            <span class="text-muted">内网端口</span>
            <div class="mt-0.5 font-mono">:{{ game.instance.port }}</div>
          </div>
          <div>
            <span class="text-muted">版本提交</span>
            <div class="mt-0.5 font-mono">{{ game.instance.commit_sha || '-' }}</div>
          </div>
          <div>
            <span class="text-muted">浏览器模式</span>
            <div class="mt-0.5 font-mono uppercase">{{ game.instance.browser_mode }}</div>
          </div>
        </div>

        <div class="flex flex-wrap items-center gap-2 pt-1">
          <template v-if="game.active_job">
            <button
              type="button"
              class="inline-flex items-center gap-1.5 rounded-lg bg-sky-500 px-3 py-1.5 text-xs font-semibold text-slate-950 hover:bg-sky-400"
              @click="openJobDrawer(game.active_job)"
            >
              <Terminal class="h-3.5 w-3.5" /> 查看实时进度
            </button>
          </template>
          <template v-else-if="!game.installed">
            <button
              type="button"
              class="inline-flex items-center gap-1.5 rounded-lg bg-sky-500 px-3.5 py-1.5 text-xs font-semibold text-slate-950 hover:bg-sky-400"
              @click="openInstallModal(game, false)"
            >
              <Download class="h-3.5 w-3.5" /> 安装到当前环境
            </button>
          </template>
          <template v-else>
            <button
              type="button"
              class="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold"
              :class="
                game.process.running
                  ? 'border border-rose-500/40 bg-rose-500/15 text-rose-300 hover:bg-rose-500/25'
                  : 'bg-emerald-500 text-slate-950 hover:bg-emerald-400'
              "
              @click="toggleProcess(game)"
            >
              <component :is="game.process.running ? Square : Play" class="h-3.5 w-3.5" />
              {{ game.process.running ? '停止' : '启动' }}
            </button>
            <button
              type="button"
              class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs hover:border-sky-400/60"
              @click="triggerUpdate(game)"
            >
              <RefreshCw class="h-3.5 w-3.5" /> 更新
            </button>
            <button
              type="button"
              class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs hover:border-sky-400/60"
              @click="openInstallModal(game, true)"
            >
              重装
            </button>
            <button
              type="button"
              class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs hover:border-sky-400/60"
              @click="openConfigModal(game)"
            >
              <Settings2 class="h-3.5 w-3.5" /> 配置
            </button>
            <button
              v-if="game.process.running && game.webui_proxy_url"
              type="button"
              class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs text-sky-400 hover:border-sky-400/60"
              @click="openNativeConsole(game.webui_proxy_url)"
            >
              <ExternalLink class="h-3.5 w-3.5" /> 原生控制台
            </button>
            <button
              type="button"
              class="ml-auto inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 text-xs text-rose-400 hover:bg-rose-500/10"
              @click="uninstallTarget = game"
            >
              <Trash2 class="h-3.5 w-3.5" /> 卸载
            </button>
          </template>
        </div>
      </div>
    </div>

    <!-- Install / Reinstall Modal -->
    <div
      v-if="installModalGame"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-xs"
      @click.self="installModalGame = null"
    >
      <div class="surface-card w-full max-w-lg rounded-2xl p-5 shadow-2xl space-y-4">
        <div class="flex items-center justify-between">
          <h3 class="text-base font-semibold">
            {{ installForm.reinstall ? '重装' : '安装' }} {{ installModalGame.spec.name }}
          </h3>
          <button type="button" class="rounded-lg p-1 text-muted hover:bg-white/10" @click="installModalGame = null">
            <X class="h-4 w-4" />
          </button>
        </div>

        <div class="grid grid-cols-2 gap-2">
          <button
            type="button"
            class="rounded-xl border px-3 py-2 text-xs font-medium"
            :class="installForm.install_mode === 'git' ? 'border-sky-400 bg-sky-500/15 text-sky-300' : 'border-theme text-muted'"
            @click="installForm.install_mode = 'git'"
          >
            Git 仓库在线安装
          </button>
          <button
            type="button"
            class="rounded-xl border px-3 py-2 text-xs font-medium"
            :class="installForm.install_mode === 'local' ? 'border-sky-400 bg-sky-500/15 text-sky-300' : 'border-theme text-muted'"
            @click="installForm.install_mode = 'local'"
          >
            关联本地已有目录
          </button>
        </div>

        <div v-if="installForm.install_mode === 'git'" class="space-y-3">
          <div>
            <label class="mb-1 block text-xs text-muted">Git 仓库地址</label>
            <input v-model="installForm.repo_url" class="input-field" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-muted">分支</label>
            <input v-model="installForm.branch" class="input-field" />
          </div>
        </div>
        <div v-else>
          <label class="mb-1 block text-xs text-muted">本地项目源码绝对路径</label>
          <input
            v-model="installForm.local_source_path"
            placeholder="例如 /root/codex-home/okww/ok-wuthering-waves"
            class="input-field"
          />
        </div>

        <div class="grid grid-cols-2 gap-3">
          <div>
            <label class="mb-1 block text-xs text-muted">内部监听端口 (127.0.0.1)</label>
            <input v-model.number="installForm.port" type="number" class="input-field" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-muted">共享浏览器模式</label>
            <select v-model="installForm.browser_mode" class="input-field">
              <option value="cdp">CDP 共享无头浏览器（推荐）</option>
              <option value="exclusive">独占模式（由子项目自启）</option>
            </select>
          </div>
        </div>

        <div>
          <label class="mb-1 block text-xs text-muted">云游戏传输模式</label>
          <select v-model="installForm.transport_mode" class="input-field">
            <option value="browser">浏览器模式（默认）</option>
            <option value="native">原生协议模式（低内存实验性）</option>
          </select>
        </div>

        <div class="flex flex-wrap gap-4 text-xs">
          <label class="inline-flex items-center gap-2 cursor-pointer">
            <input v-model="installForm.auto_start" type="checkbox" class="accent-sky-500" /> 随 Manager 自动启动
          </label>
          <label class="inline-flex items-center gap-2 cursor-pointer">
            <input v-model="installForm.auto_wake" type="checkbox" class="accent-sky-500" /> 队列任务自动唤醒
          </label>
          <label class="inline-flex items-center gap-2 cursor-pointer">
            <input v-model="installForm.skip_deps" type="checkbox" class="accent-sky-500" /> 跳过依赖安装
          </label>
        </div>

        <div class="flex justify-end gap-2 pt-2">
          <button type="button" class="elevated-card rounded-lg px-3.5 py-2 text-xs" @click="installModalGame = null">
            取消
          </button>
          <button
            type="button"
            class="rounded-lg bg-sky-500 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-sky-400"
            @click="submitInstall"
          >
            开始{{ installForm.reinstall ? '重装' : '安装' }}
          </button>
        </div>
      </div>
    </div>

    <!-- Instance Config Modal -->
    <div
      v-if="configModalGame"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-xs"
      @click.self="configModalGame = null"
    >
      <div class="surface-card w-full max-w-lg rounded-2xl p-5 shadow-2xl space-y-4">
        <div class="flex items-center justify-between">
          <h3 class="text-base font-semibold">实例配置 · {{ configModalGame.spec.name }}</h3>
          <button type="button" class="rounded-lg p-1 text-muted hover:bg-white/10" @click="configModalGame = null">
            <X class="h-4 w-4" />
          </button>
        </div>

        <div class="grid grid-cols-2 gap-3">
          <div>
            <label class="mb-1 block text-xs text-muted">内部端口</label>
            <input v-model.number="configForm.port" type="number" class="input-field" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-muted">浏览器模式</label>
            <select v-model="configForm.browser_mode" class="input-field">
              <option value="cdp">CDP 共享无头浏览器</option>
              <option value="exclusive">独占模式</option>
            </select>
          </div>
        </div>

        <div>
          <label class="mb-1 block text-xs text-muted">云游戏传输模式</label>
          <select v-model="configForm.transport_mode" class="input-field">
            <option value="browser">浏览器模式（默认）</option>
            <option value="native">原生协议模式（低内存实验性）</option>
          </select>
        </div>

        <div class="grid grid-cols-3 gap-3">
          <div class="col-span-2">
            <label class="mb-1 block text-xs text-muted">Git 仓库地址</label>
            <input v-model="configForm.repo_url" class="input-field font-mono text-xs" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-muted">分支</label>
            <input v-model="configForm.branch" class="input-field font-mono text-xs" />
          </div>
        </div>

        <div class="flex flex-wrap gap-4 text-xs">
          <label class="inline-flex items-center gap-2 cursor-pointer">
            <input v-model="configForm.auto_start" type="checkbox" class="accent-sky-500" /> 开机自启
          </label>
          <label class="inline-flex items-center gap-2 cursor-pointer">
            <input v-model="configForm.auto_restart" type="checkbox" class="accent-sky-500" /> 崩溃自动拉起
          </label>
          <label class="inline-flex items-center gap-2 cursor-pointer">
            <input v-model="configForm.auto_wake" type="checkbox" class="accent-sky-500" /> 任务自动唤醒
          </label>
        </div>

        <div>
          <label class="mb-1 block text-xs text-muted">额外环境变量（每行 KEY=VALUE）</label>
          <textarea
            v-model="configForm.extra_env_text"
            rows="4"
            placeholder="OKWW_LLM_VISION_ENABLED=true"
            class="input-field font-mono text-xs"
          />
        </div>

        <div class="flex justify-end gap-2 pt-1">
          <button type="button" class="elevated-card rounded-lg px-3.5 py-2 text-xs" @click="configModalGame = null">
            取消
          </button>
          <button
            type="button"
            class="rounded-lg bg-sky-500 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-sky-400"
            @click="saveConfig"
          >
            保存配置
          </button>
        </div>
      </div>
    </div>

    <!-- Uninstall confirm modal -->
    <div
      v-if="uninstallTarget"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-xs"
      @click.self="uninstallTarget = null"
    >
      <div class="surface-card w-full max-w-md rounded-2xl p-5 shadow-2xl space-y-4">
        <h3 class="text-base font-semibold text-rose-400">确认卸载 {{ uninstallTarget.spec.name }}？</h3>
        <p class="text-xs text-muted">将停止运行中的进程并移除独立运行时环境（venv / bin）与托管源码。</p>
        <label class="inline-flex items-center gap-2 text-xs cursor-pointer">
          <input v-model="keepDataOnUninstall" type="checkbox" class="accent-sky-500" />
          保留配置、日志与浏览器登录态 Profile（推荐）
        </label>
        <div class="flex justify-end gap-2">
          <button type="button" class="elevated-card rounded-lg px-3.5 py-2 text-xs" @click="uninstallTarget = null">
            取消
          </button>
          <button
            type="button"
            class="rounded-lg bg-rose-500 px-4 py-2 text-xs font-semibold text-white hover:bg-rose-400"
            @click="confirmUninstall"
          >
            确认卸载
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
