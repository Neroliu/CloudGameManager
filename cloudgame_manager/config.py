"""Configuration loader for CloudGameManager (env vars + CLI overrides)."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path


def _env_bool(key: str, default: bool) -> bool:
    raw = os.environ.get(key)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _env_int(key: str, default: int) -> int:
    raw = os.environ.get(key)
    if raw is None or raw == "":
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def detect_docker() -> bool:
    if os.environ.get("CGM_IN_DOCKER"):
        return _env_bool("CGM_IN_DOCKER", False)
    return Path("/.dockerenv").exists()


def detect_browser_path() -> str:
    """Best-effort auto-detection of system Chromium / Chrome / Edge binary."""
    env_path = os.environ.get("CGM_BROWSER_PATH", "").strip()
    if env_path:
        return env_path
    candidates = [
        "/usr/local/bin/chromium-container",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    ]
    for path in candidates:
        if Path(path).is_file():
            return path
    for name in ("chromium", "chromium-browser", "google-chrome", "msedge", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return ""


@dataclass
class ManagerConfig:
    """Static boot configuration resolved from environment variables and CLI args."""

    host: str = "0.0.0.0"
    port: int = 5070
    access_token: str = ""
    data_dir: Path = field(default_factory=lambda: Path("./data"))
    log_level: str = "INFO"
    log_max_mb: int = 10
    log_backups: int = 10
    browser_cdp_port: int = 9222
    browser_path: str = ""
    browser_headless: bool = True
    browser_idle_timeout_sec: int = 300
    base_game_port: int = 15074
    running_in_docker: bool = False

    @classmethod
    def from_env(cls, **overrides) -> ManagerConfig:
        raw_data_dir = os.environ.get("CGM_DATA_DIR", "").strip()
        if not raw_data_dir:
            raw_data_dir = "/app/data" if detect_docker() else "./data"
        cfg = cls(
            host=os.environ.get("CGM_HOST", "0.0.0.0").strip() or "0.0.0.0",
            port=_env_int("CGM_PORT", 5070),
            access_token=os.environ.get("CGM_ACCESS_TOKEN", "").strip(),
            data_dir=Path(raw_data_dir).resolve(),
            log_level=os.environ.get("CGM_LOG_LEVEL", "INFO").strip().upper() or "INFO",
            log_max_mb=max(1, _env_int("CGM_LOG_MAX_MB", 10)),
            log_backups=max(1, _env_int("CGM_LOG_BACKUPS", 10)),
            browser_cdp_port=_env_int("CGM_BROWSER_CDP_PORT", 9222),
            browser_path=detect_browser_path(),
            browser_headless=_env_bool("CGM_BROWSER_HEADLESS", True),
            browser_idle_timeout_sec=max(0, _env_int("CGM_BROWSER_IDLE_TIMEOUT", 300)),
            base_game_port=_env_int("CGM_BASE_GAME_PORT", 15074),
            running_in_docker=detect_docker(),
        )
        for key, value in overrides.items():
            if value is not None:
                if key == "data_dir":
                    setattr(cfg, key, Path(value).resolve())
                else:
                    setattr(cfg, key, value)
        return cfg

    @property
    def manager_dir(self) -> Path:
        return self.data_dir / "manager"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def job_logs_dir(self) -> Path:
        return self.logs_dir / "jobs"

    @property
    def games_dir(self) -> Path:
        return self.data_dir / "games"

    @property
    def browser_profiles_dir(self) -> Path:
        return self.data_dir / "browser" / "profiles"

    @property
    def run_dir(self) -> Path:
        return self.data_dir / "run"

    def game_dir(self, game_id: str) -> Path:
        return self.games_dir / game_id

    def browser_profile_dir(self, game_id: str, account_tag: str = "default") -> Path:
        safe_game = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in game_id).strip("_") or "default"
        safe_acc = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in account_tag).strip("_") or "default"
        return self.browser_profiles_dir / safe_game / safe_acc

    def ensure_dirs(self) -> None:
        for path in (
            self.data_dir,
            self.manager_dir,
            self.logs_dir,
            self.job_logs_dir,
            self.games_dir,
            self.browser_profiles_dir,
            self.run_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)
