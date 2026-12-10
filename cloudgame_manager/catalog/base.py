"""Abstract GameAdapter and declarative GameSpec for cloud game engines."""

from __future__ import annotations

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

from cloudgame_manager.config import detect_browser_path
from cloudgame_manager.models import GameInstanceRecord, ManagerSettings, QueuedTask

logger = logging.getLogger("cloudgame_manager.catalog")

_LOOPBACK_NO_PROXY = ("127.0.0.1", "localhost", "::1")
_FAILED_RESULT_STATES = frozenset({"failed", "error", "login_required", "timeout", "cancelled", "stopped", "aborted"})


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

    protected_upper = {k.upper() for k in protected_keys} | {"CGM_ACCESS_TOKEN"}
    for k, v in (instance.extra_env or {}).items():
        key = str(k).strip()
        if not key:
            continue
        if key in protected_keys or key.upper() in protected_upper:
            logger.warning("Ignoring extra_env override for protected key %s on game %s", key, instance.game_id)
            continue
        env[key] = str(v)

    if any(env.get(p) for p in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy")):
        merged_no_proxy = merge_no_proxy(env.get("NO_PROXY") or env.get("no_proxy") or "")
        env["NO_PROXY"] = merged_no_proxy
        env["no_proxy"] = merged_no_proxy
    return env


def _safe_json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except Exception:
        return None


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
    ) -> None:
        """Best-effort hook to detach/close browser session on the child backend (e.g. after login_session)."""
        headers = self.auth_headers(instance)
        try:
            await client.post(f"{base_url}/api/cloudgame/stop", json={}, headers=headers, timeout=15.0)
        except Exception as err:
            logger.debug("release_browser ignored error for %s: %s", instance.game_id, err)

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
                    raise RuntimeError(f"轮询任务状态连续失败 ({consecutive_errors} 次): {err}") from err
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
    ) -> None:
        headers = self.auth_headers(instance)
        try:
            await client.post(f"{base_url}/api/task/stop", json={}, headers=headers, timeout=20.0)
        except Exception as err:
            logger.debug("POST /api/task/stop failed for %s: %s", instance.game_id, err)

        if wait_stopped_sec <= 0:
            return

        deadline = time.monotonic() + wait_stopped_sec
        while time.monotonic() < deadline:
            try:
                resp = await client.get(f"{base_url}/api/task/status", headers=headers, timeout=5.0)
                parsed = _safe_json(resp)
                data = parsed.get("data") if isinstance(parsed, dict) else None
                if isinstance(data, dict) and not data.get("running", False):
                    return
                if resp.status_code >= 400 or not isinstance(data, dict):
                    return
            except Exception:
                return
            await asyncio.sleep(poll_interval)

    @abstractmethod
    async def execute_queued_task(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        instance: GameInstanceRecord,
        task: QueuedTask,
        stop_event: asyncio.Event,
    ) -> dict[str, Any]:
        """Dispatch a queued task to the running game backend and wait until completion."""

    @abstractmethod
    async def abort_running_task(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        instance: GameInstanceRecord,
    ) -> None:
        """Request immediate stop of the currently running task on the game backend."""
