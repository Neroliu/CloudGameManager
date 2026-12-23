import { reactive } from 'vue'
import { apiRequest, getStoredToken, setStoredToken, UnauthorizedError } from '../api/client'
import type {
  BrowserProfile,
  BrowserStatus,
  GameView,
  JobRecord,
  ManagerSettings,
  NativeHubStatus,
  QueueSnapshot,
  SelfUpdateStatus,
  SystemInfo,
} from '../types'

export type NavTab = 'dashboard' | 'catalog' | 'queue' | 'browser' | 'logs' | 'settings'

export interface ToastItem {
  id: number
  kind: 'success' | 'error' | 'info' | 'warn'
  text: string
}

let toastSeq = 1

export const store = reactive({
  activeTab: 'dashboard' as NavTab,
  theme: (localStorage.getItem('cgm_theme') || 'dark') as 'dark' | 'light',
  authModalOpen: false,
  authenticated: true,
  tokenInput: getStoredToken(),

  loading: false,
  systemInfo: null as SystemInfo | null,
  catalog: [] as GameView[],
  browserStatus: null as BrowserStatus | null,
  nativeStatus: null as NativeHubStatus | null,
  browserProfiles: [] as BrowserProfile[],
  queue: {
    current: null,
    waiting: [],
    waiting_count: 0,
    history: [],
  } as QueueSnapshot,
  settings: null as ManagerSettings | null,
  updateStatus: null as SelfUpdateStatus | null,
  autoUpdateChecked: false,
  autoUpdateChecking: false,
  updateBannerDismissedSha: '',
  lastNotifiedUpdateSha: '',

  activeJobDrawer: null as JobRecord | null,
  toasts: [] as ToastItem[],
})

export function applyTheme(theme: 'dark' | 'light') {
  store.theme = theme
  localStorage.setItem('cgm_theme', theme)
  document.documentElement.classList.toggle('light', theme === 'light')
}

export function notify(text: string, kind: 'success' | 'error' | 'info' | 'warn' = 'info', durationMs = 4000) {
  const id = toastSeq++
  store.toasts.push({ id, kind, text })
  setTimeout(() => {
    const idx = store.toasts.findIndex((t) => t.id === id)
    if (idx !== -1) store.toasts.splice(idx, 1)
  }, durationMs)
}

function handleErr(err: unknown, silent = false) {
  if (err instanceof UnauthorizedError) {
    store.authenticated = false
    store.authModalOpen = true
    return
  }
  if (!silent) {
    notify(err instanceof Error ? err.message : String(err), 'error')
  }
}

export async function verifyAndSaveToken(token: string): Promise<boolean> {
  try {
    setStoredToken(token)
    await apiRequest('/api/auth', { method: 'POST', body: { token } })
    store.authenticated = true
    store.authModalOpen = false
    store.tokenInput = token
    notify('鉴权通过', 'success')
    await refreshAll()
    return true
  } catch (err) {
    setStoredToken('')
    store.authenticated = false
    notify(err instanceof Error ? err.message : '访问令牌无效', 'error')
    return false
  }
}

export async function refreshOverview(silent = true) {
  try {
    const [sysRes, catRes, brRes, nativeRes, qRes] = await Promise.all([
      apiRequest<SystemInfo>('/api/manager/system-info'),
      apiRequest<GameView[]>('/api/manager/catalog'),
      apiRequest<BrowserStatus>('/api/browser/status'),
      apiRequest<NativeHubStatus>('/api/native/status'),
      apiRequest<QueueSnapshot>('/api/queue?history_limit=30'),
    ])
    store.systemInfo = sysRes.data
    store.catalog = catRes.data
    store.browserStatus = brRes.data
    store.nativeStatus = nativeRes.data
    store.queue = qRes.data
    store.authenticated = true
  } catch (err) {
    handleErr(err, silent)
  }
}

export async function refreshBrowserProfiles(silent = true) {
  try {
    const res = await apiRequest<BrowserProfile[]>('/api/browser/profiles')
    store.browserProfiles = res.data
  } catch (err) {
    handleErr(err, silent)
  }
}

export async function refreshSettings(silent = true) {
  try {
    const res = await apiRequest<ManagerSettings>('/api/manager/settings')
    store.settings = res.data
  } catch (err) {
    handleErr(err, silent)
  }
}

export async function refreshUpdateStatus(silent = true) {
  try {
    const res = await apiRequest<SelfUpdateStatus>('/api/manager/update/status')
    store.updateStatus = res.data
  } catch (err) {
    handleErr(err, silent)
  }
}

export function dismissUpdateBanner() {
  const sha = String(store.updateStatus?.remote_sha || '').trim() || 'dismissed'
  store.updateBannerDismissedSha = sha
}

function notifyIfUpdateAvailable(status: SelfUpdateStatus | null) {
  if (!status || !status.update_available) return
  const remoteKey = String(status.remote_sha || '').trim() || 'latest'
  if (store.lastNotifiedUpdateSha === remoteKey) return
  store.lastNotifiedUpdateSha = remoteKey
  const shortSha = remoteKey === 'latest' ? 'latest' : remoteKey.slice(0, 12)
  notify(`发现 CloudGameManager 新版本 (${shortSha})，可点击顶部提示前往更新`, 'warn', 6500)
}

export async function autoCheckUpdateOnEntry() {
  if (!store.authenticated || store.autoUpdateChecked || store.autoUpdateChecking) return
  const activeStatus = store.updateStatus?.active_job?.status
  if (activeStatus === 'pending' || activeStatus === 'running') {
    store.autoUpdateChecked = true
    return
  }
  store.autoUpdateChecked = true
  store.autoUpdateChecking = true
  try {
    const res = await apiRequest<SelfUpdateStatus>('/api/manager/update/check', {
      method: 'POST',
      body: {},
    })
    store.updateStatus = res.data
    notifyIfUpdateAvailable(res.data)
  } catch (err) {
    if (err instanceof UnauthorizedError) {
      store.autoUpdateChecked = false
      handleErr(err, true)
      return
    }
    // Silent on background network/git failures during first-entry auto-check;
    // still surface cached update notice if already known.
    notifyIfUpdateAvailable(store.updateStatus)
  } finally {
    store.autoUpdateChecking = false
  }
}

export async function refreshAll() {
  store.loading = true
  try {
    await Promise.all([
      refreshOverview(false),
      refreshBrowserProfiles(true),
      refreshSettings(true),
      refreshUpdateStatus(true),
    ])
  } finally {
    store.loading = false
  }
  if (store.authenticated) {
    void autoCheckUpdateOnEntry()
  }
}

export function openJobDrawer(job: JobRecord) {
  store.activeJobDrawer = job
}
