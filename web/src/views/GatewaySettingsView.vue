<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { Save, Send, Copy, Check, RefreshCw, ArrowUpCircle, RotateCcw, Power } from 'lucide-vue-next'
import { apiRequest } from '../api/client'
import { notify, openJobDrawer, refreshSettings, refreshUpdateStatus, store } from '../stores/manager'
import type { JobRecord, ManagerSettings, SelfUpdateStatus } from '../types'
import StatusBadge from '../components/StatusBadge.vue'

const saving = ref(false)
const checkingUpdate = ref(false)
const applyingUpdate = ref(false)
const rollingBack = ref(false)
const restarting = ref(false)
const copiedKey = ref('')
const probeGameId = ref('okww')
const probePath = ref('/api/health')
const probeResult = ref('')
const probing = ref(false)

const form = reactive<ManagerSettings>({
  pypi_index_url: '',
  git_mirror_prefix: '',
  http_proxy: '',
  https_proxy: '',
  browser_path: '',
  browser_headless: true,
  browser_mute_audio: true,
  browser_cdp_port: 9222,
  login_browser_cdp_port: 9223,
  native_sidecar_port: 9225,
  native_sidecar_idle_timeout_minutes: 10,
  game_idle_timeout_minutes: 15,
  browser_idle_timeout_sec: 300,
  browser_window_width: 1280,
  browser_window_height: 720,
  browser_extra_args: [],
  default_task_timeout_sec: 1800,
  default_login_ttl_sec: 300,
  log_retention_days: 7,
  auto_wake_on_proxy: false,
  self_update_repo_url: 'https://github.com/Neroliu/CloudGameManager.git',
  self_update_branch: 'main',
  self_update_auto_check: true,
  self_update_check_time: '04:00',
  self_update_auto_apply: false,
  self_update_webui_url: '',
})

const origin = window.location.origin

function syncFromStore() {
  if (!store.settings) return
  Object.assign(form, store.settings)
}

async function saveSettings() {
  saving.value = true
  try {
    const res = await apiRequest<ManagerSettings>('/api/manager/settings', {
      method: 'PUT',
      body: { ...form },
    })
    store.settings = res.data
    notify(res.message || '全局设置已保存', 'success')
    await refreshUpdateStatus(true)
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  } finally {
    saving.value = false
  }
}

function waitForRestartReload() {
  let sawDown = false
  let ticks = 0
  const id = window.setInterval(async () => {
    ticks += 1
    try {
      const res = await fetch('/api/health', { cache: 'no-store' })
      if (res.ok && (sawDown || ticks >= 4)) {
        clearInterval(id)
        window.location.reload()
      }
    } catch {
      sawDown = true
    }
    if (ticks > 90) clearInterval(id)
  }, 1500)
}

async function checkSelfUpdate() {
  checkingUpdate.value = true
  try {
    const res = await apiRequest<SelfUpdateStatus>('/api/manager/update/check', { method: 'POST', body: {} })
    store.updateStatus = res.data
    notify(res.message || '检查更新完成', res.data.update_available ? 'info' : 'success')
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  } finally {
    checkingUpdate.value = false
  }
}

async function applySelfUpdate() {
  applyingUpdate.value = true
  try {
    const res = await apiRequest<JobRecord>('/api/manager/update/apply', {
      method: 'POST',
      body: { restart: true, force: false, update_webui: true },
    })
    openJobDrawer(res.data)
    notify(res.message || '已启动自更新任务', 'info')
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  } finally {
    applyingUpdate.value = false
  }
}

async function rollbackSelfUpdate() {
  if (!window.confirm('确认回滚 CloudGameManager 并优雅重启服务吗？')) return
  rollingBack.value = true
  try {
    const res = await apiRequest<SelfUpdateStatus>('/api/manager/update/rollback', {
      method: 'POST',
      body: { restart: true, force: false },
    })
    store.updateStatus = res.data
    notify(res.message || '已触发回滚，等待服务重启...', 'info')
    waitForRestartReload()
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  } finally {
    rollingBack.value = false
  }
}

async function restartManager() {
  if (!window.confirm('确认优雅重启 CloudGameManager 吗？')) return
  restarting.value = true
  try {
    const res = await apiRequest('/api/manager/restart', { method: 'POST', body: { force: false } })
    notify(res.message || '正在优雅重启...', 'info')
    waitForRestartReload()
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  } finally {
    restarting.value = false
  }
}

async function copyText(key: string, text: string) {
  try {
    await navigator.clipboard.writeText(text)
    copiedKey.value = key
    setTimeout(() => {
      if (copiedKey.value === key) copiedKey.value = ''
    }, 1500)
  } catch {
    notify('复制失败，请手动复制', 'error')
  }
}

async function runProxyProbe() {
  probing.value = true
  probeResult.value = ''
  try {
    const cleanPath = probePath.value.startsWith('/') ? probePath.value : `/${probePath.value}`
    const res = await apiRequest(`/api/games/${encodeURIComponent(probeGameId.value)}${cleanPath}`)
    probeResult.value = JSON.stringify(res, null, 2)
  } catch (err) {
    probeResult.value = err instanceof Error ? err.message : String(err)
  } finally {
    probing.value = false
  }
}

onMounted(async () => {
  await Promise.all([refreshSettings(true), refreshUpdateStatus(true)])
  syncFromStore()
})
</script>

<template>
  <div class="space-y-6">
    <!-- Gateway info card -->
    <div class="surface-card rounded-2xl p-5 space-y-4">
      <div>
        <h2 class="text-base font-semibold">统一 HTTP 网关（CloudGameUID 对接入口）</h2>
        <p class="mt-0.5 text-xs text-muted">
          外部服务只需对接以下统一地址与 Manager Token（Authorization: Bearer），即可调度队列或透传任意子游戏指令。
        </p>
      </div>

      <div class="grid grid-cols-1 gap-3 md:grid-cols-3 text-xs">
        <div class="elevated-card rounded-xl p-3 space-y-1.5">
          <div class="flex items-center justify-between text-muted">
            <span>游戏发现清单</span>
            <button type="button" class="hover:text-sky-400" @click="copyText('gw', `${origin}/api/gateway/games`)">
              <component :is="copiedKey === 'gw' ? Check : Copy" class="h-3.5 w-3.5" />
            </button>
          </div>
          <div class="truncate font-mono text-sky-400">GET {{ origin }}/api/gateway/games</div>
        </div>

        <div class="elevated-card rounded-xl p-3 space-y-1.5">
          <div class="flex items-center justify-between text-muted">
            <span>全局任务入队</span>
            <button type="button" class="hover:text-sky-400" @click="copyText('q', `${origin}/api/queue/tasks`)">
              <component :is="copiedKey === 'q' ? Check : Copy" class="h-3.5 w-3.5" />
            </button>
          </div>
          <div class="truncate font-mono text-sky-400">POST {{ origin }}/api/queue/tasks</div>
        </div>

        <div class="elevated-card rounded-xl p-3 space-y-1.5">
          <div class="flex items-center justify-between text-muted">
            <span>子服务透明转发（OK-WW）</span>
            <button type="button" class="hover:text-sky-400" @click="copyText('okww', `${origin}/api/games/okww`)">
              <component :is="copiedKey === 'okww' ? Check : Copy" class="h-3.5 w-3.5" />
            </button>
          </div>
          <div class="truncate font-mono text-sky-400">ALL {{ origin }}/api/games/okww/*</div>
        </div>
      </div>

      <!-- Proxy tester -->
      <div class="rounded-xl bg-black/20 p-4 space-y-3">
        <div class="text-xs font-medium">网关转发连通性测试</div>
        <div class="flex flex-wrap gap-2">
          <input v-model="probeGameId" class="input-field !w-32 font-mono text-xs" placeholder="okww" />
          <input v-model="probePath" class="input-field flex-1 min-w-[200px] font-mono text-xs" placeholder="/api/health" />
          <button
            type="button"
            :disabled="probing"
            class="inline-flex items-center gap-1.5 rounded-lg bg-sky-500 px-3.5 py-1.5 text-xs font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
            @click="runProxyProbe"
          >
            <Send class="h-3.5 w-3.5" /> 测试转发
          </button>
        </div>
        <pre
          v-if="probeResult"
          class="max-h-48 overflow-auto rounded-lg border border-theme bg-[#060911] p-3 font-mono text-xs text-slate-300"
        >{{ probeResult }}</pre>
      </div>
    </div>

    <!-- Version & Self-Update card -->
    <div class="surface-card rounded-2xl p-5 space-y-4">
      <div class="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div class="flex items-center gap-2">
            <h2 class="text-base font-semibold">版本与自更新（Self-Update）</h2>
            <StatusBadge
              v-if="store.updateStatus?.update_available"
              tone="warn"
              pulse
              label="有新版本"
            />
            <StatusBadge
              v-else-if="store.updateStatus"
              tone="ok"
              :label="store.updateStatus.running_from_overlay ? '持久化自更新层' : (store.updateStatus.mode === 'docker_overlay' ? '内置镜像' : '本地 Git')"
            />
          </div>
          <p class="mt-0.5 text-xs text-muted">
            在线更新后端与预构建 Vue 3 控制台（无需重新构建或拉取 Docker 镜像），支持每日自动检查与崩溃自动回滚。
          </p>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <button
            type="button"
            :disabled="checkingUpdate"
            class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs hover:border-sky-400/60 disabled:opacity-50"
            @click="checkSelfUpdate"
          >
            <RefreshCw class="h-3.5 w-3.5" :class="{ 'animate-spin': checkingUpdate }" /> 检查更新
          </button>
          <button
            type="button"
            :disabled="applyingUpdate"
            class="inline-flex items-center gap-1.5 rounded-lg bg-sky-500 px-3.5 py-1.5 text-xs font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
            @click="applySelfUpdate"
          >
            <ArrowUpCircle class="h-3.5 w-3.5" /> 立即更新并重启
          </button>
          <button
            v-if="store.updateStatus?.rollback_available || store.updateStatus?.running_from_overlay"
            type="button"
            :disabled="rollingBack"
            class="inline-flex items-center gap-1.5 rounded-lg border border-amber-500/40 bg-amber-500/15 px-3 py-1.5 text-xs text-amber-300 hover:bg-amber-500/25 disabled:opacity-50"
            @click="rollbackSelfUpdate"
          >
            <RotateCcw class="h-3.5 w-3.5" /> 回滚
          </button>
          <button
            type="button"
            :disabled="restarting"
            class="elevated-card inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs text-rose-300 hover:border-rose-400/60 disabled:opacity-50"
            @click="restartManager"
          >
            <Power class="h-3.5 w-3.5" /> 重启服务
          </button>
        </div>
      </div>

      <div class="grid grid-cols-2 gap-3 rounded-xl bg-black/20 p-3.5 text-xs sm:grid-cols-4">
        <div>
          <span class="text-muted">当前版本 / Commit</span>
          <div class="mt-0.5 font-mono font-medium">
            v{{ store.updateStatus?.current_version || store.systemInfo?.version || '-' }}
            <span class="text-sky-400">
              ({{ store.updateStatus?.current_sha ? store.updateStatus.current_sha.slice(0, 7) : 'unknown' }})
            </span>
          </div>
        </div>
        <div>
          <span class="text-muted">远程最新 Commit</span>
          <div class="mt-0.5 font-mono font-medium">
            {{ store.updateStatus?.remote_sha ? store.updateStatus.remote_sha.slice(0, 7) : '尚未检查' }}
          </div>
        </div>
        <div>
          <span class="text-muted">上次检查</span>
          <div class="mt-0.5 font-mono text-muted">{{ store.updateStatus?.last_checked_at || '-' }}</div>
        </div>
        <div>
          <span class="text-muted">下次定时检查</span>
          <div class="mt-0.5 font-mono text-muted">
            {{ store.updateStatus?.auto_check ? (store.updateStatus?.next_check_at || form.self_update_check_time) : '已关闭' }}
          </div>
        </div>
      </div>

      <div v-if="store.updateStatus?.rollback_reason" class="rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-200">
        回滚记录：{{ store.updateStatus.rollback_reason }}
      </div>
      <div v-if="store.updateStatus?.last_error" class="rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-300">
        上次更新错误：{{ store.updateStatus.last_error }}
      </div>

      <div v-if="store.updateStatus?.commits && store.updateStatus.commits.length > 0" class="rounded-xl bg-black/20 p-3.5 space-y-1.5 text-xs">
        <div class="font-medium text-muted">待更新提交摘要：</div>
        <ul class="space-y-1 font-mono text-[11px]">
          <li v-for="c in store.updateStatus.commits" :key="c.sha" class="flex items-baseline gap-2">
            <span class="shrink-0 text-sky-400">{{ c.sha.slice(0, 7) }}</span>
            <span class="truncate text-slate-200">{{ c.message }}</span>
          </li>
        </ul>
      </div>
    </div>

    <!-- Global settings form -->
    <div class="surface-card rounded-2xl p-5 space-y-5">
      <div class="flex items-center justify-between">
        <div>
          <h2 class="text-base font-semibold">全局系统设置</h2>
          <p class="mt-0.5 text-xs text-muted">修改安装加速镜像、代理、共享无头浏览器与队列默认策略。</p>
        </div>
        <button
          type="button"
          :disabled="saving"
          class="inline-flex items-center gap-1.5 rounded-xl bg-sky-500 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
          @click="saveSettings"
        >
          <Save class="h-3.5 w-3.5" /> 保存设置
        </button>
      </div>

      <div class="grid grid-cols-1 gap-4 md:grid-cols-2">
        <div>
          <label class="mb-1 block text-xs text-muted">PyPI 镜像源（留空用默认，如 https://pypi.tuna.tsinghua.edu.cn/simple）</label>
          <input v-model="form.pypi_index_url" class="input-field" placeholder="https://pypi.tuna.tsinghua.edu.cn/simple" />
        </div>
        <div>
          <label class="mb-1 block text-xs text-muted">GitHub 镜像加速前缀（留空直连）</label>
          <input v-model="form.git_mirror_prefix" class="input-field" placeholder="例如 https://ghfast.top/" />
        </div>
        <div>
          <label class="mb-1 block text-xs text-muted">HTTP 代理</label>
          <input v-model="form.http_proxy" class="input-field" placeholder="http://127.0.0.1:7890" />
        </div>
        <div>
          <label class="mb-1 block text-xs text-muted">HTTPS 代理</label>
          <input v-model="form.https_proxy" class="input-field" placeholder="http://127.0.0.1:7890" />
        </div>
      </div>

      <div class="border-t border-theme pt-4">
        <h3 class="mb-3 text-xs font-semibold uppercase tracking-wider text-muted">共享无头浏览器（BrowserHub）</h3>
        <div class="grid grid-cols-1 gap-4 md:grid-cols-3">
          <div class="md:col-span-2">
            <label class="mb-1 block text-xs text-muted">Chromium / Chrome 可执行文件路径</label>
            <input v-model="form.browser_path" class="input-field font-mono" placeholder="/usr/bin/chromium" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-muted">任务浏览器 CDP 端口 (127.0.0.1)</label>
            <input v-model.number="form.browser_cdp_port" type="number" class="input-field" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-muted">登录浏览器 CDP 端口 (127.0.0.1)</label>
            <input v-model.number="form.login_browser_cdp_port" type="number" class="input-field" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-muted">空闲自动关闭时间（秒，0 表示常驻）</label>
            <input v-model.number="form.browser_idle_timeout_sec" type="number" class="input-field" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-muted">默认任务超时（秒）</label>
            <input v-model.number="form.default_task_timeout_sec" type="number" class="input-field" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-muted">登录会话默认 TTL（秒）</label>
            <input v-model.number="form.default_login_ttl_sec" type="number" class="input-field" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-muted">日志保留天数（天，0 表示不自动清理）</label>
            <input v-model.number="form.log_retention_days" type="number" min="0" class="input-field" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-muted">默认窗口宽度（px）</label>
            <input v-model.number="form.browser_window_width" type="number" class="input-field" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-muted">默认窗口高度（px）</label>
            <input v-model.number="form.browser_window_height" type="number" class="input-field" />
          </div>
        </div>

        <div class="mt-4 flex flex-wrap gap-5 text-xs">
          <label class="inline-flex items-center gap-2 cursor-pointer">
            <input v-model="form.browser_headless" type="checkbox" class="accent-sky-500" /> 无头模式（Headless）
          </label>
          <label class="inline-flex items-center gap-2 cursor-pointer">
            <input v-model="form.browser_mute_audio" type="checkbox" class="accent-sky-500" /> 静音模式
          </label>
          <label class="inline-flex items-center gap-2 cursor-pointer">
            <input v-model="form.auto_wake_on_proxy" type="checkbox" class="accent-sky-500" /> 收到代理转发请求时自动唤醒子进程
          </label>
        </div>
      </div>

      <div class="border-t border-theme pt-4">
        <h3 class="mb-3 text-xs font-semibold uppercase tracking-wider text-muted">
          原生协议流媒体侧车（NativeStreamHub / cgm-webrtc）
        </h3>
        <div class="grid grid-cols-1 gap-4 md:grid-cols-3">
          <div>
            <label class="mb-1 block text-xs text-muted">原生侧车监听端口 (127.0.0.1)</label>
            <input v-model.number="form.native_sidecar_port" type="number" class="input-field" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-muted">原生侧车空闲关闭时间（分钟，0 表示常驻）</label>
            <input v-model.number="form.native_sidecar_idle_timeout_minutes" type="number" min="0" class="input-field" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-muted">游戏后端空闲关闭时间（分钟，0 表示常驻）</label>
            <input v-model.number="form.game_idle_timeout_minutes" type="number" min="0" class="input-field" />
          </div>
        </div>
      </div>

      <div class="border-t border-theme pt-4 space-y-4">
        <h3 class="text-xs font-semibold uppercase tracking-wider text-muted">CloudGameManager 自更新策略</h3>
        <div class="flex flex-wrap gap-5 text-xs">
          <label class="inline-flex items-center gap-2 cursor-pointer">
            <input v-model="form.self_update_auto_check" type="checkbox" class="accent-sky-500" /> 每日自动检查更新
          </label>
          <label class="inline-flex items-center gap-2 cursor-pointer">
            <input v-model="form.self_update_auto_apply" type="checkbox" class="accent-sky-500" /> 空闲时自动应用更新并重启
          </label>
        </div>
        <div class="grid grid-cols-1 gap-4 md:grid-cols-3">
          <div>
            <label class="mb-1 block text-xs text-muted">每日检查时间（HH:MM）</label>
            <input v-model="form.self_update_check_time" class="input-field font-mono" placeholder="04:00" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-muted">自更新分支</label>
            <input v-model="form.self_update_branch" class="input-field font-mono" placeholder="main" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-muted">Git 仓库地址</label>
            <input v-model="form.self_update_repo_url" class="input-field font-mono" />
          </div>
          <div class="md:col-span-3">
            <label class="mb-1 block text-xs text-muted">预构建 WebUI 包地址（留空使用 GitHub Release webui-latest）</label>
            <input
              v-model="form.self_update_webui_url"
              class="input-field font-mono"
              placeholder="https://github.com/Neroliu/CloudGameManager/releases/download/webui-latest/cloudgame-manager-webui.tar.gz"
            />
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
