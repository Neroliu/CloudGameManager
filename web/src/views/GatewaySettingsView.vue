<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { Save, Send, Copy, Check } from 'lucide-vue-next'
import { apiRequest } from '../api/client'
import { notify, refreshSettings, store } from '../stores/manager'
import type { ManagerSettings } from '../types'

const saving = ref(false)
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
  browser_idle_timeout_sec: 300,
  browser_window_width: 1280,
  browser_window_height: 720,
  browser_extra_args: [],
  default_task_timeout_sec: 1800,
  default_login_ttl_sec: 300,
  auto_wake_on_proxy: false,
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
  } catch (err) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  } finally {
    saving.value = false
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
  await refreshSettings(true)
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
            <label class="mb-1 block text-xs text-muted">CDP 监听端口 (127.0.0.1)</label>
            <input v-model.number="form.browser_cdp_port" type="number" class="input-field" />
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
    </div>
  </div>
</template>
