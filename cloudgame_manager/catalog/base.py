"""Abstract GameAdapter and declarative GameSpec for cloud game engines."""

from __future__ import annotations

import asyncio
import copy
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from cloudgame_manager.config import detect_browser_path
from cloudgame_manager.models import GameInstanceRecord, ManagerSettings, QueuedTask, validate_transport_mode

logger = logging.getLogger("cloudgame_manager.catalog")

_LOOPBACK_NO_PROXY = ("127.0.0.1", "localhost", "::1")
_FAILED_RESULT_STATES = frozenset(
    {"failed", "error", "login_required", "timeout", "cancelled", "stopped", "aborted", "no_playtime", "zero_duration"}
)


class UnresponsiveBackendError(RuntimeError):
    """Raised when a child game backend becomes unresponsive during task polling."""


class CloudPlaytimeExhaustedError(RuntimeError):
    """Raised when a cloud game backend stops early because cloud gaming playtime is exhausted."""

    def __init__(
        self,
        message: str,
        cloud_quota: dict[str, Any] | None = None,
        stop_reason: str = "no_playtime",
    ) -> None:
        super().__init__(message)
        self.cloud_quota: dict[str, Any] = copy.deepcopy(cloud_quota) if isinstance(cloud_quota, dict) else {}
        self.stop_reason: str = str(stop_reason or "no_playtime")


def format_exception_brief(exc: BaseException) -> str:
    """Format an exception with its class name so exceptions with empty str(exc) (e.g. httpx.ReadTimeout) are readable."""
    msg = str(exc).strip()
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


def resolve_effective_browser_path(settings: ManagerSettings) -> str:
    """Resolve browser executable path from mutable settings, CGM_BROWSER_PATH, or system detection."""
    return (settings.browser_path or detect_browser_path()).strip()


def merge_no_proxy(existing: str = "") -> str:
    """Ensure loopback hosts are always present in NO_PROXY/no_proxy."""
    items: list[str] = []
    seen: set[str] = set()
    for part in (existing or "").split(","):
        cleaned = part.strip()
        if cleaned and cleaned.lower() not in seen:
            items.append(cleaned)
            seen.add(cleaned.lower())
    for host in _LOOPBACK_NO_PROXY:
        if host not in seen:
            items.append(host)
            seen.add(host)
    return ",".join(items)


def apply_proxy_and_extra_env(
    env: dict[str, str],
    *,
    settings: ManagerSettings,
    instance: GameInstanceRecord,
    protected_keys: set[str] | frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Apply HTTP(S) proxy settings, NO_PROXY loopback exclusions, and extra_env without overwriting protected secrets."""
    if settings.http_proxy:
        env["HTTP_PROXY"] = settings.http_proxy
        env["http_proxy"] = settings.http_proxy
    if settings.https_proxy:
        env["HTTPS_PROXY"] = settings.https_proxy
        env["https_proxy"] = settings.https_proxy

    protected_upper = {k.upper() for k in protected_keys} | {
        "CGM_ACCESS_TOKEN",
        "CGM_TRANSPORT_MODE",
        "CGM_NATIVE_SIDECAR_URL",
        "CGM_NATIVE_SIDECAR_TOKEN",
    }
    for k, v in (instance.extra_env or {}).items():
        key = str(k).strip()
        if not key:
            continue
        if key in protected_keys or key.upper() in protected_upper:
            logger.warning("Ignoring extra_env override for protected key %s on game %s", key, instance.game_id)
            continue
        env[key] = str(v)

    if any(
        env.get(p)
        for p in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
    ):
        merged_no_proxy = merge_no_proxy(env.get("NO_PROXY") or env.get("no_proxy") or "")
        env["NO_PROXY"] = merged_no_proxy
        env["no_proxy"] = merged_no_proxy
    return env


def apply_transport_env(
    env: dict[str, str],
    *,
    instance: GameInstanceRecord,
    prefix: str,
    transport_mode: str | None = None,
    native_sidecar_url: str = "",
    native_sidecar_token: str = "",
) -> dict[str, str]:
    """Inject generic CGM_* native transport env vars and game-prefixed <PREFIX>_TRANSPORT_MODE."""
    raw_mode = transport_mode if (transport_mode is not None and str(transport_mode).strip()) else instance.transport_mode
    effective_mode = validate_transport_mode(str(raw_mode))
    env["CGM_TRANSPORT_MODE"] = effective_mode
    env[f"{prefix}_TRANSPORT_MODE"] = effective_mode
    env["CGM_NATIVE_SIDECAR_URL"] = native_sidecar_url or ""
    env["CGM_NATIVE_SIDECAR_TOKEN"] = native_sidecar_token or ""
    return env


def _safe_json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except Exception:
        return None


def extract_task_config_baseline(data: Any) -> tuple[dict[str, Any], dict[str, str]]:
    """Extract a flat baseline config dict and alias->key map from GET /api/tasks/{id}/config data.

    Supports both:
    - okww/m7a/okef/oknte schemas: {"fields": [{"key": ..., "value": ..., "label"?: ..., "title"?: ...}], "config"?: {...}}
    - bgi schemas: {"task_id": ..., "section": ..., "config": {...}}
    """
    baseline: dict[str, Any] = {}
    alias_to_key: dict[str, str] = {}
    if not isinstance(data, dict):
        return baseline, alias_to_key

    fields = data.get("fields")
    if isinstance(fields, list):
        for item in fields:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip()
            if not key:
                continue
            baseline[key] = copy.deepcopy(item.get("value"))
            alias_to_key[key.lower()] = key
            for alias_field in ("label", "title", "name"):
                alias_val = str(item.get(alias_field) or "").strip()
                if alias_val:
                    alias_to_key[alias_val.lower()] = key

    for map_key in ("values", "config"):
        cfg_map = data.get(map_key)
        if isinstance(cfg_map, dict):
            for k, v in cfg_map.items():
                ks = str(k)
                baseline[ks] = copy.deepcopy(v)
                alias_to_key.setdefault(ks.lower(), ks)

    return baseline, alias_to_key


def build_task_config_restore_patch(
    baseline: dict[str, Any],
    alias_to_key: dict[str, str],
    override_patch: dict[str, Any],
) -> dict[str, Any]:
    """Build a minimal restore patch covering only overridden keys (avoiding masked secret clobbering)."""
    restore: dict[str, Any] = {}
    for raw_key in override_patch:
        key_str = str(raw_key)
        if key_str in baseline:
            target_key = key_str
        else:
            target_key = alias_to_key.get(key_str.strip().lower(), "")
        if target_key and target_key in baseline:
            val = baseline[target_key]
            if val != "***":
                restore[target_key] = copy.deepcopy(val)

    if not restore and baseline:
        restore = {k: copy.deepcopy(v) for k, v in baseline.items() if v != "***"}
    return restore


@dataclass(frozen=True)
class GameSpec:
    """Static catalog descriptor for a supported cloud-game backend."""

    id: str
    name: str
    game_name: str
    description: str
    default_repo_url: str
    default_branch: str = "main"
    default_port: int = 15074
    health_path: str = "/api/health"
    supports_cdp: bool = True
    supports_webui_proxy: bool = True
    tags: list[str] = field(default_factory=list)
    capabilities: list[str] = field(default_factory=list)
    submodule_paths: list[str] = field(default_factory=list)
    sync_submodules: bool = False
    runtime_type: str = "python"  # "python" | "dotnet" | "binary"
    preferred_viewport: tuple[int, int] | None = None
    default_transport_mode: str = "browser"
    docs_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class GameAdapter(ABC):
    """Per-game integration contract for installation, launch, and queued task execution."""

    spec: GameSpec

    @abstractmethod
    def build_install_commands(
        self,
        *,
        repo_dir: Path,
        venv_python: Path,
        use_uv: bool,
        pypi_index_url: str = "",
    ) -> list[tuple[str, list[str]]]:
        """Return ordered (stage_label, command_argv) steps to install dependencies."""

    def build_runtime_install_commands(
        self,
        *,
        game_dir: Path,
        repo_dir: Path,
        venv_python: Path,
        use_uv: bool,
        pypi_index_url: str = "",
        git_mirror_prefix: str = "",
    ) -> list[tuple[str, list[str]]]:
        """Extended install hook with access to game_dir and git_mirror_prefix (used by non-Python runtimes)."""
        return self.build_install_commands(
            repo_dir=repo_dir,
            venv_python=venv_python,
            use_uv=use_uv,
            pypi_index_url=pypi_index_url,
        )

    def post_install(
        self,
        *,
        instance: GameInstanceRecord,
        game_dir: Path,
        repo_dir: Path,
        browser_profiles_dir: Path,
    ) -> None:
        """Optional idempotent setup hook run after dependencies are installed."""

    @abstractmethod
    def build_launch_command(
        self,
        *,
        instance: GameInstanceRecord,
        game_dir: Path,
        repo_dir: Path,
        venv_python: Path,
    ) -> list[str]:
        """Return command argv to start the game's HTTP server on 127.0.0.1."""

    @abstractmethod
    def build_launch_env(
        self,
        *,
        instance: GameInstanceRecord,
        game_dir: Path,
        repo_dir: Path,
        settings: ManagerSettings,
        browser_cdp_url: str,
        browser_profiles_dir: Path,
        browser_login_cdp_url: str = "",
        transport_mode: str | None = None,
        native_sidecar_url: str = "",
        native_sidecar_token: str = "",
    ) -> dict[str, str]:
        """Return environment variables injected into the game subprocess."""

    def auth_headers(self, instance: GameInstanceRecord) -> dict[str, str]:
        if not instance.internal_token:
            return {}
        return {"Authorization": f"Bearer {instance.internal_token}"}

    def requires_repo_dir(
        self,
        *,
        instance: GameInstanceRecord,
        game_dir: Path,
        repo_dir: Path,
    ) -> bool:
        """Whether ProcessManager must verify repo_dir exists before launching."""
        return True

    def resolve_launch_cwd(
        self,
        *,
        instance: GameInstanceRecord,
        game_dir: Path,
        repo_dir: Path,
    ) -> Path:
        """Working directory used when spawning the child game backend."""
        return repo_dir

    async def release_browser(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        instance: GameInstanceRecord,
        purpose: str = "all",
    ) -> None:
        """Best-effort hook to detach/close browser session on the child backend (e.g. after login_session)."""
        headers = self.auth_headers(instance)
        try:
            await client.post(
                f"{base_url}/api/cloudgame/stop",
                json={"purpose": purpose},
                headers=headers,
                timeout=15.0,
            )
        except Exception as err:
            logger.debug(
                "release_browser(purpose=%s) ignored error for %s: %s",
                purpose,
                instance.game_id,
                format_exception_brief(err),
            )

    async def apply_task_config_overrides(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        instance: GameInstanceRecord,
        overrides: dict[str, dict[str, Any]],
        applied_snapshots: list[tuple[str, dict[str, Any]]],
    ) -> None:
        """Snapshot baseline task configs via GET and apply per-user overrides via PUT.

        Populates ``applied_snapshots`` in-place as each task is modified so callers can always
        restore all already-modified tasks in ``finally:`` even if a later task override fails.
        """
        if not isinstance(overrides, dict):
            raise ValueError("task_config_overrides 必须为 {task_id: {key: value}} 字典")

        headers = self.auth_headers(instance)
        for raw_task_id, patch in overrides.items():
            task_id = str(raw_task_id or "").strip()
            if not task_id:
                raise ValueError("task_config_overrides 包含空的 task_id")
            if not isinstance(patch, dict):
                raise ValueError(f"task_config_overrides[{task_id!r}] 必须为 JSON 对象")
            if not patch:
                continue

            encoded_id = quote(task_id, safe="")
            cfg_url = f"{base_url}/api/tasks/{encoded_id}/config"

            get_resp = await client.get(cfg_url, headers=headers, timeout=15.0)
            get_json = _safe_json(get_resp)
            if get_resp.status_code >= 400 or (isinstance(get_json, dict) and get_json.get("success") is False):
                msg = get_json.get("message") if isinstance(get_json, dict) else ""
                raise RuntimeError(
                    msg or f"读取任务 {task_id} 基线配置失败 (HTTP {get_resp.status_code})"
                )
            data_node = get_json.get("data") if isinstance(get_json, dict) else get_json
            baseline, alias_to_key = extract_task_config_baseline(data_node)
            restore_patch = build_task_config_restore_patch(baseline, alias_to_key, patch)

            put_resp = await client.put(cfg_url, json=patch, headers=headers, timeout=15.0)
            put_json = _safe_json(put_resp)
            if put_resp.status_code >= 400 or (isinstance(put_json, dict) and put_json.get("success") is False):
                msg = put_json.get("message") if isinstance(put_json, dict) else ""
                raise RuntimeError(
                    msg or f"应用任务 {task_id} 用户配置覆盖失败 (HTTP {put_resp.status_code})"
                )
            if restore_patch:
                applied_snapshots.append((task_id, restore_patch))

    async def restore_task_config_snapshots(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        instance: GameInstanceRecord,
        snapshots: list[tuple[str, dict[str, Any]]],
    ) -> None:
        """Best-effort restore of baseline task configs in reverse order without masking primary exceptions."""
        if not snapshots:
            return
        headers = self.auth_headers(instance)
        for task_id, restore_patch in reversed(snapshots):
            if not restore_patch:
                continue
            encoded_id = quote(task_id, safe="")
            cfg_url = f"{base_url}/api/tasks/{encoded_id}/config"
            try:
                resp = await client.put(cfg_url, json=restore_patch, headers=headers, timeout=15.0)
                parsed = _safe_json(resp)
                if resp.status_code >= 400 or (isinstance(parsed, dict) and parsed.get("success") is False):
                    logger.error(
                        "Failed to restore baseline config for %s/%s (HTTP %s): %s",
                        instance.game_id,
                        task_id,
                        resp.status_code,
                        parsed.get("message") if isinstance(parsed, dict) else resp.text[:200],
                    )
            except Exception as err:
                logger.error(
                    "Error restoring baseline config for %s/%s: %s",
                    instance.game_id,
                    task_id,
                    format_exception_brief(err),
                )

    async def _execute_custom_http_task(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        instance: GameInstanceRecord,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        headers = self.auth_headers(instance)
        method = str(payload.get("method", "POST")).upper()
        path = "/" + str(payload.get("path", "/api/task/run")).lstrip("/")
        req_body = payload.get("body")
        resp = await client.request(method, f"{base_url}{path}", json=req_body, headers=headers, timeout=60.0)
        parsed = _safe_json(resp)
        data = parsed if parsed is not None else {"text": resp.text}
        if resp.status_code >= 400:
            msg = data.get("message") if isinstance(data, dict) else None
            raise RuntimeError(str(msg or f"HTTP {resp.status_code}: {resp.text[:200]}"))
        if isinstance(data, dict) and data.get("success") is False:
            raise RuntimeError(str(data.get("message") or f"自定义请求失败 ({path})"))
        return data if isinstance(data, dict) else {"data": data}

    async def _dispatch_and_poll_http_task(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        instance: GameInstanceRecord,
        payload: dict[str, Any],
        stop_event: asyncio.Event,
        start_path: str,
        start_body: dict[str, Any],
        error_prefix: str = "任务执行失败",
        on_status: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        headers = self.auth_headers(instance)
        start_resp = await client.post(f"{base_url}{start_path}", json=start_body, headers=headers, timeout=30.0)
        start_json = _safe_json(start_resp)
        if start_resp.status_code >= 400 or not isinstance(start_json, dict) or not start_json.get("success", False):
            msg = start_json.get("message") if isinstance(start_json, dict) else ""
            snippet = (start_resp.text or "").strip()[:200]
            raise RuntimeError(msg or f"启动任务失败 (HTTP {start_resp.status_code}: {snippet or 'invalid response'})")

        start_data = start_json.get("data") if isinstance(start_json.get("data"), dict) else {}
        started_run_id = str(start_data.get("run_id") or "").strip()

        poll_interval = max(0.01, float(payload.get("poll_interval", 2.0)))
        max_poll_errors = max(1, int(payload.get("max_poll_errors", 5)))
        consecutive_errors = 0
        seen_running = bool(start_data.get("running", False))
        run_id_mismatch_grace = 0
        last_status: dict[str, Any] = dict(start_data)

        while True:
            if stop_event.is_set():
                await self.abort_running_task(client=client, base_url=base_url, instance=instance)
                return {"aborted": True, "status": last_status}
            await asyncio.sleep(poll_interval)
            if stop_event.is_set():
                await self.abort_running_task(client=client, base_url=base_url, instance=instance)
                return {"aborted": True, "status": last_status}

            try:
                st_resp = await client.get(f"{base_url}/api/task/status", headers=headers, timeout=15.0)
            except httpx.HTTPError as err:
                consecutive_errors += 1
                if consecutive_errors >= max_poll_errors:
                    raise UnresponsiveBackendError(
                        f"轮询任务状态连续失败 ({consecutive_errors} 次): {format_exception_brief(err)}"
                    ) from err
                continue

            if st_resp.status_code in (401, 403):
                raise RuntimeError(f"轮询任务状态鉴权失败 (HTTP {st_resp.status_code})")

            st_json = _safe_json(st_resp)
            if st_resp.status_code >= 400 or not isinstance(st_json, dict) or st_json.get("success") is False:
                consecutive_errors += 1
                if consecutive_errors >= max_poll_errors:
                    msg = st_json.get("message") if isinstance(st_json, dict) else ""
                    raise RuntimeError(
                        str(msg or f"轮询任务状态返回错误 (HTTP {st_resp.status_code})")
                    )
                continue

            data = st_json.get("data")
            if not isinstance(data, dict):
                consecutive_errors += 1
                if consecutive_errors >= max_poll_errors:
                    raise RuntimeError("轮询任务状态返回空数据或格式非法")
                continue

            consecutive_errors = 0
            last_status = data
            running = bool(data.get("running", False))
            status_run_id = str(data.get("run_id") or "").strip()

            is_stale_run = bool(started_run_id and status_run_id and status_run_id != started_run_id)
            if not is_stale_run and on_status is not None and isinstance(data.get("cloud_quota"), dict):
                try:
                    on_status(data)
                except Exception as cb_err:
                    logger.debug(
                        "on_status callback ignored error for %s: %s",
                        instance.game_id,
                        format_exception_brief(cb_err),
                    )

            if running:
                seen_running = True
                continue

            # If backend returned a run_id on start, guard against stale pre-start or post-restart status
            if started_run_id:
                if status_run_id and status_run_id != started_run_id:
                    if not seen_running and run_id_mismatch_grace < 2:
                        run_id_mismatch_grace += 1
                        continue
                    raise RuntimeError(
                        f"任务状态 run_id 不匹配 (expected={started_run_id}, got={status_run_id})"
                    )
                if seen_running and not status_run_id and data.get("last_exit_code") is None and not (
                    data.get("last_error") or data.get("error")
                ):
                    raise RuntimeError("任务状态丢失，游戏子服务可能在执行期间发生重启")

            err_msg = data.get("last_error") or data.get("error")
            exit_code = data.get("last_exit_code")
            last_result = str(data.get("last_result") or "").strip().lower()
            cloud_quota = data.get("cloud_quota") if isinstance(data.get("cloud_quota"), dict) else None
            is_playtime_exhausted = last_result in ("no_playtime", "zero_duration") or (
                isinstance(cloud_quota, dict)
                and cloud_quota.get("exhausted") is True
                and exit_code not in (None, 0)
            )
            if is_playtime_exhausted:
                default_msg = "云游戏可用时长已耗尽，任务提前结束"
                if isinstance(cloud_quota, dict) and cloud_quota.get("raw_summary"):
                    default_msg = f"云游戏可用时长已耗尽 ({cloud_quota['raw_summary']})"
                raise CloudPlaytimeExhaustedError(
                    str(err_msg or default_msg),
                    cloud_quota=cloud_quota or {},
                    stop_reason="no_playtime",
                )
            if exit_code not in (None, 0) or err_msg or last_result in _FAILED_RESULT_STATES:
                raise RuntimeError(
                    str(err_msg or f"{error_prefix} (exit_code={exit_code}, result={last_result or 'error'})")
                )
            return data

    async def _abort_http_task(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        instance: GameInstanceRecord,
        wait_stopped_sec: float = 15.0,
        poll_interval: float = 0.5,
    ) -> bool:
        headers = self.auth_headers(instance)
        try:
            resp = await client.post(f"{base_url}/api/task/stop", json={}, headers=headers, timeout=20.0)
        except Exception as err:
            logger.warning("POST /api/task/stop failed for %s: %s", instance.game_id, format_exception_brief(err))
            return False
        if resp.status_code >= 500:
            logger.warning("POST /api/task/stop returned HTTP %s for %s", resp.status_code, instance.game_id)
            return False

        if wait_stopped_sec <= 0:
            return True

        deadline = time.monotonic() + wait_stopped_sec
        while time.monotonic() < deadline:
            try:
                resp = await client.get(f"{base_url}/api/task/status", headers=headers, timeout=5.0)
                parsed = _safe_json(resp)
                data = parsed.get("data") if isinstance(parsed, dict) else None
                if isinstance(data, dict) and not data.get("running", False):
                    return True
                if resp.status_code >= 500:
                    return False
                if resp.status_code >= 400 or not isinstance(data, dict):
                    return True
            except Exception as err:
                logger.warning(
                    "GET /api/task/status during abort failed for %s: %s",
                    instance.game_id,
                    format_exception_brief(err),
                )
                return False
            await asyncio.sleep(poll_interval)
        logger.warning(
            "Timed out waiting %.1fs for %s task to stop after /api/task/stop",
            wait_stopped_sec,
            instance.game_id,
        )
        return False

    @abstractmethod
    async def execute_queued_task(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        instance: GameInstanceRecord,
        task: QueuedTask,
        stop_event: asyncio.Event,
        on_status: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Dispatch a queued task to the running game backend and wait until completion."""

    @abstractmethod
    async def abort_running_task(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        instance: GameInstanceRecord,
    ) -> bool | None:
        """Request immediate stop of the currently running task on the game backend.

        Returns False when the backend could not be reached or failed to stop cleanly.
        """
