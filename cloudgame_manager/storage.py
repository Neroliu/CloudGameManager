"""Atomic JSON storage for manager settings, installed game instances, and queue history."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from cloudgame_manager.config import ManagerConfig
from cloudgame_manager.models import GameInstanceRecord, ManagerSettings, QueuedTask


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


class SettingsStore:
    """Thread-safe store for ManagerSettings."""

    def __init__(self, config: ManagerConfig):
        self._config = config
        self._path = config.manager_dir / "settings.json"
        self._lock = threading.Lock()
        self._settings = self._load()

    def _load(self) -> ManagerSettings:
        raw = _read_json(self._path, {})
        base = ManagerSettings(
            browser_path=self._config.browser_path,
            browser_headless=self._config.browser_headless,
            browser_cdp_port=self._config.browser_cdp_port,
            login_browser_cdp_port=self._config.login_browser_cdp_port,
            native_sidecar_port=self._config.native_sidecar_port,
            native_sidecar_idle_timeout_minutes=self._config.native_sidecar_idle_timeout_minutes,
            game_idle_timeout_minutes=self._config.game_idle_timeout_minutes,
            browser_idle_timeout_sec=self._config.browser_idle_timeout_sec,
            log_retention_days=self._config.log_retention_days,
            self_update_repo_url=self._config.self_update_repo_url,
            self_update_branch=self._config.self_update_branch,
            self_update_auto_check=self._config.self_update_auto_check,
            self_update_check_time=self._config.self_update_check_time,
            self_update_auto_apply=self._config.self_update_auto_apply,
            self_update_webui_url=self._config.self_update_webui_url,
            self_update_sidecar_url=self._config.self_update_sidecar_url,
        )
        if isinstance(raw, dict) and raw:
            merged = {**base.to_dict(), **raw}
            if not merged.get("browser_path") and self._config.browser_path:
                merged["browser_path"] = self._config.browser_path
            # Explicit CLI/env overrides take precedence over stale settings.json values
            for key in self._config.explicit_settings_overrides:
                if key in merged and hasattr(self._config, key):
                    merged[key] = getattr(self._config, key)
            return ManagerSettings.from_dict(merged)
        return base

    def get(self) -> ManagerSettings:
        with self._lock:
            return ManagerSettings.from_dict(self._settings.to_dict())

    def update(self, patch: dict[str, Any]) -> ManagerSettings:
        with self._lock:
            current = self._settings.to_dict()
            for key, value in patch.items():
                if key in current and value is not None:
                    current[key] = value
            self._settings = ManagerSettings.from_dict(current)
            _write_json_atomic(self._path, self._settings.to_dict())
            return ManagerSettings.from_dict(self._settings.to_dict())


class InstanceStore:
    """Thread-safe store for installed game instances."""

    def __init__(self, config: ManagerConfig):
        self._config = config
        self._path = config.manager_dir / "instances.json"
        self._lock = threading.Lock()
        self._instances: dict[str, GameInstanceRecord] = self._load()

    def _load(self) -> dict[str, GameInstanceRecord]:
        raw = _read_json(self._path, {})
        if not isinstance(raw, dict):
            return {}
        out: dict[str, GameInstanceRecord] = {}
        for game_id, item in raw.items():
            if isinstance(item, dict):
                item.setdefault("game_id", game_id)
                out[game_id] = GameInstanceRecord.from_dict(item)
        return out

    def _save_locked(self) -> None:
        _write_json_atomic(self._path, {k: v.to_dict() for k, v in self._instances.items()})

    def list_all(self) -> list[GameInstanceRecord]:
        with self._lock:
            return [GameInstanceRecord.from_dict(v.to_dict()) for v in self._instances.values()]

    def get(self, game_id: str) -> GameInstanceRecord | None:
        with self._lock:
            rec = self._instances.get(game_id)
            return GameInstanceRecord.from_dict(rec.to_dict()) if rec else None

    def upsert(self, record: GameInstanceRecord) -> GameInstanceRecord:
        with self._lock:
            self._instances[record.game_id] = GameInstanceRecord.from_dict(record.to_dict())
            self._save_locked()
            return GameInstanceRecord.from_dict(record.to_dict())

    def delete(self, game_id: str) -> bool:
        with self._lock:
            existed = game_id in self._instances
            if existed:
                del self._instances[game_id]
                self._save_locked()
            return existed

    def allocate_port(self, preferred: int | None = None, *, reserved_ports: set[int] | None = None) -> int:
        with self._lock:
            used = {rec.port for rec in self._instances.values() if rec.port > 0}
            if reserved_ports:
                used |= {p for p in reserved_ports if p > 0}
            candidate = preferred or self._config.base_game_port
            if candidate < 1 or candidate > 65535:
                candidate = self._config.base_game_port
            while candidate in used:
                candidate += 1
                if candidate > 65535:
                    raise ValueError("没有可用的 TCP 端口可供分配")
            return candidate

    def validate_port(
        self,
        port: int,
        *,
        exclude_game_id: str = "",
        reserved_ports: set[int] | None = None,
    ) -> None:
        if not isinstance(port, int) or port < 1 or port > 65535:
            raise ValueError(f"端口 {port} 超出有效 TCP 范围 (1-65535)")
        if reserved_ports and port in reserved_ports:
            raise ValueError(f"端口 {port} 与 Manager、共享浏览器 CDP 或原生侧车端口冲突")
        with self._lock:
            for rec in self._instances.values():
                if rec.game_id != exclude_game_id and rec.port == port:
                    raise ValueError(f"端口 {port} 已被游戏实例 {rec.game_id} 占用")


class QueueHistoryStore:
    """Persistent bounded history of finished queued tasks."""

    def __init__(self, config: ManagerConfig, max_items: int = 200):
        self._path = config.manager_dir / "queue_history.json"
        self._max_items = max_items
        self._lock = threading.Lock()
        self._items: list[QueuedTask] = self._load()

    def _load(self) -> list[QueuedTask]:
        raw = _read_json(self._path, [])
        if not isinstance(raw, list):
            return []
        return [QueuedTask.from_dict(item) for item in raw if isinstance(item, dict)][-self._max_items :]

    def append(self, task: QueuedTask) -> None:
        with self._lock:
            self._items.append(QueuedTask.from_dict(task.to_dict()))
            if len(self._items) > self._max_items:
                self._items = self._items[-self._max_items :]
            _write_json_atomic(self._path, [t.to_dict() for t in self._items])

    def list_recent(self, limit: int = 50) -> list[QueuedTask]:
        with self._lock:
            items = self._items[-limit:] if limit > 0 else list(self._items)
            return [QueuedTask.from_dict(t.to_dict()) for t in reversed(items)]
