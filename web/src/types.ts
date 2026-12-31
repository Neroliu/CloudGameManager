export interface ApiEnvelope<T = unknown> {
  success: boolean
  message: string
  data: T
  code?: string
}

export interface GameSpec {
  id: string
  name: string
  game_name: string
  description: string
  default_repo_url: string
  default_branch: string
  default_port: number
  health_path: string
  supports_cdp: boolean
  supports_webui_proxy: boolean
  tags: string[]
  capabilities: string[]
  submodule_paths?: string[]
  sync_submodules?: boolean
  runtime_type?: 'python' | 'dotnet' | 'binary' | string
  preferred_viewport?: [number, number] | null
  default_transport_mode?: 'browser' | 'native'
  docs_url: string
}

export interface GameInstance {
  game_id: string
  installed: boolean
  install_mode: 'git' | 'local'
  repo_url: string
  branch: string
  commit_sha: string
  local_source_path: string
  port: number
  internal_token: string
  transport: string
  auto_start: boolean
  auto_restart: boolean
  auto_wake: boolean
  browser_mode: 'cdp' | 'exclusive'
  transport_mode: 'browser' | 'native'
  extra_env: Record<string, string>
  installed_at: string
  updated_at: string
}

export interface GameProcessStatus {
  game_id: string
  installed: boolean
  state: 'not_installed' | 'stopped' | 'starting' | 'running' | 'error'
  running: boolean
  healthy: boolean
  pid: number | null
  port: number | null
  memory_mb: number
  cpu_percent: number
  uptime_seconds: number
  last_error: string
}

export interface JobRecord {
  job_id: string
  game_id: string
  action: 'install' | 'update' | 'reinstall' | 'uninstall' | 'self_update'
  status: 'pending' | 'running' | 'succeeded' | 'failed' | 'cancelled'
  stage: string
  progress: number
  started_at: string
  finished_at: string
  error: string
  log_file: string
}

export interface SelfUpdateCommit {
  sha: string
  message: string
  date?: string
}

export interface SelfUpdateStatus {
  current_version: string
  current_sha: string
  remote_sha: string
  update_available: boolean
  commits: SelfUpdateCommit[]
  mode: 'docker_overlay' | 'host_git' | string
  running_from_overlay: boolean
  overlay_enabled: boolean
  overlay_dir: string
  previous_sha: string
  rollback_available: boolean
  rollback_reason: string
  last_checked_at: string
  last_updated_at: string
  last_error: string
  repo_url: string
  branch: string
  webui_url: string
  auto_check: boolean
  check_time: string
  auto_apply: boolean
  next_check_at: string
  active_job: JobRecord | null
}

export interface GameView {
  spec: GameSpec
  installed: boolean
  instance: GameInstance | null
  process: GameProcessStatus
  active_job: JobRecord | null
  gateway_prefix: string
  webui_proxy_url: string
}

export interface BrowserLease {
  lease_id: string
  game_id: string
  account_tag: string
  purpose: string
  profile_dir: string
  cdp_url: string
  mode: string
  pool?: 'task' | 'login' | string
  acquired_at: string
  expires_at: string
}

export interface BrowserPoolStatus {
  pool?: 'task' | 'login' | string
  running: boolean
  cdp_ready: boolean
  cdp_url: string
  cdp_port: number
  browser_version: string
  browser_path: string
  headless: boolean
  mute_audio: boolean
  idle_timeout_sec: number
  idle_seconds: number
  uptime_seconds: number
  active_game_id: string
  active_account_tag: string
  active_profile_dir: string
  lease: BrowserLease | null
  pid: number | null
  process_count: number
  memory_mb: number
  cpu_percent: number
}

export interface BrowserStatus extends BrowserPoolStatus {
  login_cdp_url?: string
  login_cdp_port?: number
  pools?: {
    task: BrowserPoolStatus
    login: BrowserPoolStatus
  }
}

export interface BrowserProfile {
  game_id: string
  account_tag: string
  path: string
  size_mb: number
  active: boolean
  active_pool?: string
}

export interface NativeLease {
  lease_id: string
  game_id: string
  account_tag: string
  purpose: string
  sidecar_url: string
  acquired_at: string
  expires_at: string
}

export interface NativeHubStatus {
  available: boolean
  binary_path: string
  running: boolean
  healthy: boolean
  url: string
  port: number
  version: string
  protocols: string[]
  codecs: Record<string, unknown>
  sidecar_active_sessions: number
  idle_timeout_minutes: number
  idle_seconds: number
  uptime_seconds: number
  active_leases: NativeLease[]
  active_lease_count: number
  pid: number | null
  process_count: number
  memory_mb: number
  cpu_percent: number
}

export interface QueuedTask {
  task_id: string
  game_id: string
  kind: 'run_tasks' | 'single_task' | 'login_session' | 'custom'
  account_tag: string
  payload: Record<string, unknown>
  source: string
  requester: Record<string, unknown>
  priority: number
  timeout_sec: number
  status: 'queued' | 'preparing' | 'running' | 'completed' | 'failed' | 'timeout' | 'cancelled'
  created_at: string
  started_at: string
  finished_at: string
  result: unknown
  error: string
  lease_id: string
  position?: number
}

export interface QueueLaneSnapshot {
  current: QueuedTask | null
  waiting: QueuedTask[]
  waiting_count: number
}

export interface QueueSnapshot {
  current: QueuedTask | null
  waiting: QueuedTask[]
  waiting_count: number
  login_current?: QueuedTask | null
  login_waiting?: QueuedTask[]
  login_waiting_count?: number
  queues?: {
    task: QueueLaneSnapshot
    login: QueueLaneSnapshot
  }
  history: QueuedTask[]
}

export interface LogEntry {
  ts: string
  channel: string
  level: string
  logger: string
  message: string
}

export interface LogFileItem {
  path: string
  name: string
  size: number
  modified_at: string
}

export interface ManagerSettings {
  pypi_index_url: string
  git_mirror_prefix: string
  http_proxy: string
  https_proxy: string
  browser_path: string
  browser_headless: boolean
  browser_mute_audio: boolean
  browser_cdp_port: number
  login_browser_cdp_port: number
  native_sidecar_port: number
  native_sidecar_idle_timeout_minutes: number
  game_idle_timeout_minutes: number
  browser_idle_timeout_sec: number
  browser_window_width: number
  browser_window_height: number
  browser_extra_args: string[]
  default_task_timeout_sec: number
  default_login_ttl_sec: number
  log_retention_days?: number
  auto_wake_on_proxy: boolean
  self_update_repo_url: string
  self_update_branch: string
  self_update_auto_check: boolean
  self_update_check_time: string
  self_update_auto_apply: boolean
  self_update_webui_url: string
}

export interface SystemInfo {
  version: string
  running_in_docker: boolean
  platform: string
  python_version: string
  data_dir: string
  auth_required: boolean
  tools: {
    git: string
    git_lfs?: string
    uv: string
    browser: string
    chromedriver?: string
    dotnet?: string
    cgm_webrtc?: string
  }
  resources: {
    cpu_percent: number
    cpu_count: number
    memory_total_mb: number
    memory_used_mb: number
    memory_percent: number
    disk_total_gb: number
    disk_free_gb: number
    disk_percent: number
  }
  installed_count: number
  running_count: number
  browser: BrowserStatus
  native?: NativeHubStatus
  queue: {
    running: boolean
    waiting_count: number
    login_running?: boolean
    login_waiting_count?: number
  }
  ts: string
}
