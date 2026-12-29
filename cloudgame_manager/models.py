"""Domain data models for CloudGameManager."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


VALID_TRANSPORT_MODES = ("browser", "native")


def validate_transport_mode(value: str) -> str:
    """Validate and normalize a game instance cloud transport mode ('browser' | 'native')."""
    cleaned = (value or "").strip().lower()
    if not cleaned:
        return "browser"
    if cleaned not in VALID_TRANSPORT_MODES:
        raise ValueError(f"不支持的云游戏传输模式 '{value}'，应为 'browser' 或 'native'")
    return cleaned


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class ManagerSettings:
    """Mutable runtime settings persisted in data/manager/settings.json."""

    pypi_index_url: str = ""
    git_mirror_prefix: str = ""
    http_proxy: str = ""
    https_proxy: str = ""
    browser_path: str = ""
    browser_headless: bool = True
    browser_mute_audio: bool = True
    browser_cdp_port: int = 9222
    login_browser_cdp_port: int = 9223
    native_sidecar_port: int = 9225
    native_sidecar_idle_timeout_minutes: int = 10
    game_idle_timeout_minutes: int = 15
    browser_idle_timeout_sec: int = 300
    browser_window_width: int = 1280
    browser_window_height: int = 720
    browser_extra_args: list[str] = field(default_factory=list)
    default_task_timeout_sec: int = 1800
    default_login_ttl_sec: int = 300
    log_retention_days: int = 7
    auto_wake_on_proxy: bool = False
    self_update_repo_url: str = "https://github.com/Neroliu/CloudGameManager.git"
    self_update_branch: str = "main"
    self_update_auto_check: bool = True
    self_update_check_time: str = "04:00"
    self_update_auto_apply: bool = False
    self_update_webui_url: str = ""
    self_update_sidecar_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ManagerSettings:
        valid = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
        return cls(**valid)


@dataclass
class GameInstanceRecord:
    """Persisted metadata & configuration of an installed game backend."""

    game_id: str
    installed: bool = True
    install_mode: str = "git"  # "git" | "local"
    repo_url: str = ""
    branch: str = "main"
    commit_sha: str = ""
    local_source_path: str = ""
    port: int = 15074
    internal_token: str = ""
    transport: str = "tcp"  # "tcp" | "uds"
    uds_path: str = ""
    auto_start: bool = False
    auto_restart: bool = False
    auto_wake: bool = True
    browser_mode: str = "cdp"  # "cdp" | "exclusive"
    transport_mode: str = "browser"  # "browser" | "native"
    extra_env: dict[str, str] = field(default_factory=dict)
    installed_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def __post_init__(self) -> None:
        self.transport_mode = validate_transport_mode(self.transport_mode)

    def to_dict(self, *, mask_secret: bool = False) -> dict[str, Any]:
        data = asdict(self)
        if mask_secret:
            data["internal_token"] = "***" if self.internal_token else ""
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> GameInstanceRecord:
        valid = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
        return cls(**valid)


@dataclass
class JobRecord:
    """Background installation / update / uninstall job."""

    job_id: str
    game_id: str
    action: str  # "install" | "update" | "reinstall" | "uninstall"
    status: str = "pending"  # "pending" | "running" | "succeeded" | "failed" | "cancelled"
    stage: str = "queued"
    progress: int = 0
    started_at: str = field(default_factory=utc_now_iso)
    finished_at: str = ""
    error: str = ""
    log_file: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BrowserLease:
    """Exclusive lease over the shared BrowserHub instance."""

    lease_id: str
    game_id: str
    account_tag: str
    purpose: str  # "task" | "login" | "manual"
    profile_dir: str
    cdp_url: str
    mode: str  # "cdp" | "exclusive"
    pool: str = "task"  # "task" | "login"
    acquired_at: str = field(default_factory=utc_now_iso)
    expires_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class NativeLease:
    """Active lease tracked by NativeStreamHub for a game task using the cgm-webrtc sidecar."""

    lease_id: str
    game_id: str
    account_tag: str
    purpose: str = "task"
    sidecar_url: str = ""
    acquired_at: str = field(default_factory=utc_now_iso)
    expires_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class QueuedTask:
    """Unified serialized cloud-game task managed by TaskQueueManager."""

    task_id: str
    game_id: str
    kind: str  # "run_tasks" | "single_task" | "login_session" | "custom"
    account_tag: str = "default"
    payload: dict[str, Any] = field(default_factory=dict)
    source: str = "api"  # "cloudgameuid" | "webui" | "scheduler" | "api"
    requester: dict[str, Any] = field(default_factory=dict)
    priority: int = 0
    timeout_sec: int = 1800
    status: str = "queued"  # "queued" | "preparing" | "running" | "completed" | "failed" | "timeout" | "cancelled"
    created_at: str = field(default_factory=utc_now_iso)
    started_at: str = ""
    finished_at: str = ""
    result: Any = None
    error: str = ""
    lease_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> QueuedTask:
        valid = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
        return cls(**valid)
