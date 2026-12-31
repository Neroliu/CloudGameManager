"""Managed lifecycle hub for the cgm-webrtc Go native streaming sidecar."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import shutil
import signal
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
import psutil

from cloudgame_manager.config import SYSTEM_NATIVE_SIDECAR_BIN, ManagerConfig, sanitize_account_tag
from cloudgame_manager.logging_setup import LogManager
from cloudgame_manager.models import NativeLease
from cloudgame_manager.storage import SettingsStore

logger = logging.getLogger("cloudgame_manager.native")


class NativeHubError(RuntimeError):
    """Base error raised by NativeStreamHub."""


class NativeHubBusyError(NativeHubError):
    """Raised when cgm-webrtc sidecar cannot be stopped because active leases exist."""


class NativeStreamHub:
    """Manages the cgm-webrtc Go sidecar process, health checks, bearer auth, leases, and idle shutdown."""

    def __init__(
        self,
        config: ManagerConfig,
        settings_store: SettingsStore,
        log_manager: LogManager,
        *,
        health_probe: Callable[[str], Any] | None = None,
        on_lease_interrupted: Callable[[NativeLease, str], Any] | None = None,
        on_lease_released: Callable[[NativeLease], Any] | None = None,
        monitor_interval_sec: float = 10.0,
        startup_timeout_sec: float = 10.0,
    ):
        self.config = config
        self.settings_store = settings_store
        self.log_manager = log_manager
        self._health_probe = health_probe
        self._on_lease_interrupted = on_lease_interrupted
        self._on_lease_released = on_lease_released
        self._monitor_interval_sec = max(0.05, float(monitor_interval_sec))
        self._startup_timeout_sec = max(0.5, float(startup_timeout_sec))

        self._token: str = secrets.token_urlsafe(24)
        self.log_manager.register_secret(self._token)

        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._monitor_task: asyncio.Task[None] | None = None
        self._stopping = False

        self._port: int = self._configured_port()
        self._launched_binary: str = ""
        self._started_at: float | None = None
        self._last_activity_at: float | None = None
        self._last_health: dict[str, Any] = {}
        self._leases: dict[str, NativeLease] = {}
        self._lease_expires_monotonic: dict[str, float] = {}

    def set_lease_interrupted_callback(self, callback: Callable[[NativeLease, str], Any] | None) -> None:
        self._on_lease_interrupted = callback

    def set_lease_released_callback(self, callback: Callable[[NativeLease], Any] | None) -> None:
        self._on_lease_released = callback

    async def _notify_lease_interrupted(self, lease: NativeLease, reason: str) -> None:
        if self._on_lease_interrupted is None:
            return
        try:
            res = self._on_lease_interrupted(lease, reason)
            if asyncio.iscoroutine(res):
                await res
        except Exception as err:
            logger.warning("NativeStreamHub on_lease_interrupted callback failed (%s): %s", reason, err)

    async def _notify_lease_released(self, lease: NativeLease) -> None:
        if self._on_lease_released is None:
            return
        try:
            res = self._on_lease_released(lease)
            if asyncio.iscoroutine(res):
                await res
        except Exception as err:
            logger.debug("NativeStreamHub on_lease_released callback failed: %s", err)

    def _configured_port(self) -> int:
        settings = self.settings_store.get()
        return int(settings.native_sidecar_port or self.config.native_sidecar_port or 9225)

    @property
    def port(self) -> int:
        if self._is_process_alive():
            return self._port
        return self._configured_port()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def token(self) -> str:
        return self._token

    def _is_process_alive(self) -> bool:
        return self._process is not None and self._process.returncode is None

    @staticmethod
    def _validate_binary_candidate(candidate: str) -> str:
        cleaned = (candidate or "").strip()
        if not cleaned:
            return ""
        p = Path(cleaned)
        if p.is_file():
            return str(p)
        found = shutil.which(cleaned)
        if found:
            return found
        return ""

    def resolve_binary(self) -> str:
        """Locate cgm-webrtc binary: CGM_NATIVE_SIDECAR_BIN -> explicit override -> <repo>/native_webrtc/bin -> /usr/local/bin -> fallback config -> PATH."""
        env_override = os.environ.get("CGM_NATIVE_SIDECAR_BIN", "").strip()
        if env_override:
            return self._validate_binary_candidate(env_override)

        if "native_sidecar_bin" in self.config.explicit_settings_overrides:
            return self._validate_binary_candidate(self.config.native_sidecar_bin)

        repo_root = Path(__file__).resolve().parent.parent
        for cand in (
            repo_root / "native_webrtc" / "bin" / "cgm-webrtc",
            SYSTEM_NATIVE_SIDECAR_BIN,
        ):
            if cand.is_file():
                return str(cand)

        if self.config.native_sidecar_bin:
            found = self._validate_binary_candidate(self.config.native_sidecar_bin)
            if found:
                return found

        return shutil.which("cgm-webrtc") or ""

    def is_available(self) -> bool:
        return bool(self.resolve_binary())

    async def _probe_health(self, base_url: str) -> dict[str, Any] | None:
        if self._health_probe is not None:
            res = self._health_probe(base_url)
            if asyncio.iscoroutine(res):
                return await res
            return res
        try:
            async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
                resp = await client.get(f"{base_url}/health")
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict) and data.get("status") == "ok":
                        return data
        except Exception:
            return None
        return None

    async def list_sessions(self) -> list[dict[str, Any]]:
        """Query GET /api/sessions on the running cgm-webrtc sidecar."""
        if not self._is_process_alive():
            return []
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        try:
            async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
                resp = await client.get(f"{self.url}/api/sessions", headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, list):
                        return data
                    if isinstance(data, dict) and isinstance(data.get("sessions"), list):
                        return data["sessions"]
                    if isinstance(data, dict) and isinstance(data.get("data"), list):
                        return data["data"]
        except Exception:
            return []
        return []

    async def _pipe_stream(self, stream: asyncio.StreamReader | None, stream_name: str) -> None:
        if stream is None:
            return
        log_file = self.config.logs_dir / "native_sidecar.log"
        while True:
            try:
                raw = await stream.readline()
            except ValueError as err:
                self.log_manager.write_channel_line(
                    "native",
                    f"[cgm-webrtc:{stream_name}] [truncated oversized output line: {err}]",
                    level="WARNING",
                    logger_name=f"cloudgame_manager.native.{stream_name}",
                    file_path=log_file,
                )
                continue
            if not raw:
                break
            text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if text:
                lvl = "WARNING" if stream_name == "stderr" else "INFO"
                self.log_manager.write_channel_line(
                    "native",
                    f"[cgm-webrtc:{stream_name}] {text}",
                    level=lvl,
                    logger_name=f"cloudgame_manager.native.{stream_name}",
                    file_path=log_file,
                )

    @staticmethod
    def _is_pgrp_alive(pgid: int) -> bool:
        try:
            os.killpg(pgid, 0)
            return True
        except (ProcessLookupError, PermissionError):
            return False

    async def _stop_process_locked(self, *, reason: str = "") -> None:
        proc = self._process
        self._process = None
        if proc is not None:
            logger.info("Stopping cgm-webrtc sidecar (pid=%s, reason=%s)", proc.pid, reason or "requested")
            if proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass

            if sys.platform != "win32":
                pgid = proc.pid if (proc.pid and proc.pid > 0 and proc.pid != os.getpgrp()) else 0
                if proc.returncode is None:
                    if pgid:
                        try:
                            os.killpg(pgid, signal.SIGTERM)
                        except (ProcessLookupError, PermissionError):
                            pass
                        except Exception:
                            pass
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=0.5)
                        except asyncio.TimeoutError:
                            pass
                        if proc.returncode is None or self._is_pgrp_alive(pgid):
                            try:
                                os.killpg(pgid, signal.SIGKILL)
                            except (ProcessLookupError, PermissionError):
                                pass
                            except Exception:
                                try:
                                    proc.kill()
                                except Exception:
                                    pass
                    else:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    if proc.returncode is None:
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=3.0)
                        except Exception:
                            pass
                elif pgid and self._is_pgrp_alive(pgid):
                    try:
                        os.killpg(pgid, signal.SIGTERM)
                    except (ProcessLookupError, PermissionError):
                        pass
                    grace_deadline = time.monotonic() + 0.5
                    while self._is_pgrp_alive(pgid) and time.monotonic() < grace_deadline:
                        await asyncio.sleep(0.05)
                    if self._is_pgrp_alive(pgid):
                        try:
                            os.killpg(pgid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
            elif proc.returncode is None:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except Exception:
                    pass

        pipe_tasks = [t for t in (self._stdout_task, self._stderr_task) if t is not None]
        self._stdout_task = None
        self._stderr_task = None
        for t in pipe_tasks:
            if not t.done():
                t.cancel()
        if pipe_tasks:
            await asyncio.gather(*pipe_tasks, return_exceptions=True)

        self._started_at = None
        self._last_activity_at = None
        self._last_health = {}
        self._launched_binary = ""

    async def _launch_locked(self) -> None:
        binary = self.resolve_binary()
        if not binary:
            raise NativeHubError(
                "未找到 cgm-webrtc 原生侧车可执行文件（请检查 CGM_NATIVE_SIDECAR_BIN、/usr/local/bin/cgm-webrtc 或 native_webrtc/bin/cgm-webrtc）"
            )

        port = self._configured_port()
        self._port = port
        listen_addr = f"127.0.0.1:{port}"
        cloud_data_dir = self.config.data_dir / "native_cloud_data"
        cloud_data_dir.mkdir(parents=True, exist_ok=True)
        cmd = [binary, "--listen", listen_addr, "--token", self._token]
        logger.info("Launching cgm-webrtc native sidecar on %s (bin=%s, data_dir=%s)", listen_addr, binary, cloud_data_dir)

        proc_env = os.environ.copy()
        proc_env.setdefault("CGM_WEBRTC_DATA_DIR", str(cloud_data_dir))
        kwargs: dict[str, Any] = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "limit": 1024 * 1024,
            "env": proc_env,
        }
        if sys.platform != "win32":
            kwargs["start_new_session"] = True

        self._process = await asyncio.create_subprocess_exec(*cmd, **kwargs)
        self._launched_binary = binary
        self._started_at = time.monotonic()
        self._last_activity_at = self._started_at
        self._stdout_task = asyncio.create_task(self._pipe_stream(self._process.stdout, "stdout"))
        self._stderr_task = asyncio.create_task(self._pipe_stream(self._process.stderr, "stderr"))

        try:
            deadline = time.monotonic() + self._startup_timeout_sec
            while time.monotonic() < deadline:
                if not self._is_process_alive():
                    rc = self._process.returncode if self._process else -1
                    await self._stop_process_locked(reason="early exit")
                    raise NativeHubError(
                        f"cgm-webrtc 原生侧车启动后提前退出 (exit_code={rc})，请查看 native_sidecar.log"
                    )
                health = await self._probe_health(self.url)
                if health is not None:
                    self._last_health = health
                    logger.info(
                        "cgm-webrtc sidecar ready on %s (version=%s, protocols=%s)",
                        self.url,
                        health.get("version", "unknown"),
                        health.get("protocols", []),
                    )
                    return
                await asyncio.sleep(0.2)

            await self._stop_process_locked(reason="health timeout")
            raise NativeHubError(
                f"cgm-webrtc 原生侧车在 {self.url}/health 启动超时 ({self._startup_timeout_sec:.1f}s)，请检查日志"
            )
        except BaseException:
            if self._process is not None or self._stdout_task is not None or self._stderr_task is not None:
                await self._stop_process_locked(reason="launch aborted")
            raise

    async def _ensure_running_locked(self) -> None:
        desired_port = self._configured_port()
        if self._is_process_alive() and self._port == desired_port:
            health = await self._probe_health(self.url)
            if health is not None:
                self._last_health = health
                self._last_activity_at = time.monotonic()
                return
        if self._process is not None:
            await self._stop_process_locked(reason="port change or unhealthy")
        await self._launch_locked()

    async def ensure_running(self) -> dict[str, Any]:
        """Start the cgm-webrtc sidecar if not running (or restart if port changed / unhealthy)."""
        async with self._lock:
            await self._ensure_running_locked()
        return await self.status()

    async def start(self) -> dict[str, Any]:
        """Alias for ensure_running()."""
        return await self.ensure_running()

    async def stop(self, *, force: bool = False) -> dict[str, Any]:
        """Stop the cgm-webrtc sidecar subprocess."""
        interrupted: list[NativeLease] = []
        async with self._lock:
            if not force and self._leases:
                active_desc = ", ".join(f"{l.game_id}/{l.account_tag}" for l in self._leases.values())
                raise NativeHubBusyError(
                    f"原生协议侧车正在使用中 ({active_desc})，请先停止任务或传入 force=true"
                )
            if force and self._leases:
                interrupted = list(self._leases.values())
                self._leases.clear()
                self._lease_expires_monotonic.clear()
            await self._stop_process_locked(reason="force stop" if force else "manual stop")
        for lease in interrupted:
            await self._notify_lease_interrupted(lease, "native sidecar force stopped")
            await self._notify_lease_released(lease)
        return await self.status()

    async def restart(self, *, force: bool = False) -> dict[str, Any]:
        """Restart the cgm-webrtc sidecar subprocess."""
        interrupted: list[NativeLease] = []
        async with self._lock:
            if not force and self._leases:
                active_desc = ", ".join(f"{l.game_id}/{l.account_tag}" for l in self._leases.values())
                raise NativeHubBusyError(
                    f"原生协议侧车正在被任务占用 ({active_desc})，无法重启"
                )
            if force and self._leases:
                interrupted = list(self._leases.values())
                self._leases.clear()
                self._lease_expires_monotonic.clear()
            await self._stop_process_locked(reason="restart")
            await self._launch_locked()
        for lease in interrupted:
            await self._notify_lease_interrupted(lease, "native sidecar force restarted")
            await self._notify_lease_released(lease)
        return await self.status()

    async def acquire_lease(
        self,
        *,
        game_id: str,
        account_tag: str = "default",
        purpose: str = "task",
        ttl_sec: int | None = None,
    ) -> NativeLease:
        """Ensure cgm-webrtc sidecar is running and acquire a tracked lease."""
        async with self._lock:
            await self._ensure_running_locked()
            now_mono = time.monotonic()
            expires_at = ""
            lease_id = uuid.uuid4().hex[:12]
            if ttl_sec and ttl_sec > 0:
                self._lease_expires_monotonic[lease_id] = now_mono + float(ttl_sec)
                expires_at = (datetime.now(timezone.utc) + timedelta(seconds=ttl_sec)).isoformat(timespec="seconds")
            else:
                self._lease_expires_monotonic[lease_id] = 0.0

            lease = NativeLease(
                lease_id=lease_id,
                game_id=game_id,
                account_tag=account_tag,
                purpose=purpose,
                sidecar_url=self.url,
                expires_at=expires_at,
            )
            self._leases[lease_id] = lease
            self._last_activity_at = now_mono
            logger.info(
                "Acquired native sidecar lease %s (%s/%s, purpose=%s, url=%s)",
                lease_id,
                game_id,
                account_tag,
                purpose,
                self.url,
            )
            return lease

    async def release_lease(self, lease_id: str) -> bool:
        """Release an active native sidecar lease."""
        released: NativeLease | None = None
        async with self._lock:
            released = self._leases.pop(lease_id, None)
            self._lease_expires_monotonic.pop(lease_id, None)
            if released is not None:
                self._last_activity_at = time.monotonic()
                logger.info(
                    "Released native sidecar lease %s (%s/%s)",
                    released.lease_id,
                    released.game_id,
                    released.account_tag,
                )
        if released is not None:
            await self._notify_lease_released(released)
            return True
        return False

    def has_active_lease(self, game_id: str, account_tag: str) -> bool:
        target = (
            sanitize_account_tag(game_id, default="default"),
            sanitize_account_tag(account_tag, default="default"),
        )
        for lease in self._leases.values():
            cur = (
                sanitize_account_tag(lease.game_id, default="default"),
                sanitize_account_tag(lease.account_tag, default="default"),
            )
            if cur == target:
                return True
        return False

    def has_active_lease_for_game(self, game_id: str) -> bool:
        """Return True if any active native sidecar lease belongs to *game_id*."""
        target = sanitize_account_tag(game_id, default="default")
        for lease in self._leases.values():
            if sanitize_account_tag(lease.game_id, default="default") == target:
                return True
        return False

    def get_active_leases(self, game_id: str | None = None) -> list[NativeLease]:
        """Return active native sidecar leases, optionally filtered by *game_id*."""
        if game_id is None:
            return list(self._leases.values())
        target = sanitize_account_tag(game_id, default="default")
        return [
            lease
            for lease in self._leases.values()
            if sanitize_account_tag(lease.game_id, default="default") == target
        ]

    def start_background_monitor(self) -> None:
        if self._monitor_task is None or self._monitor_task.done():
            self._stopping = False
            self._monitor_task = asyncio.create_task(self._idle_monitor_loop(), name="NativeStreamHubMonitor")

    async def shutdown(self) -> None:
        self._stopping = True
        if self._monitor_task is not None:
            self._monitor_task.cancel()
            try:
                await self._monitor_task
            except asyncio.CancelledError:
                pass
            self._monitor_task = None
        async with self._lock:
            self._leases.clear()
            self._lease_expires_monotonic.clear()
            await self._stop_process_locked(reason="manager shutdown")

    async def _check_idle_and_expiry_tick(self) -> None:
        expired_leases: list[NativeLease] = []
        async with self._lock:
            now = time.monotonic()
            for lid, exp in list(self._lease_expires_monotonic.items()):
                if exp > 0 and now >= exp:
                    lease = self._leases.pop(lid, None)
                    self._lease_expires_monotonic.pop(lid, None)
                    if lease is not None:
                        logger.warning(
                            "Native sidecar lease %s (%s/%s) expired; releasing",
                            lease.lease_id,
                            lease.game_id,
                            lease.account_tag,
                        )
                        expired_leases.append(lease)
                        self._last_activity_at = now

            idle_minutes = int(self.settings_store.get().native_sidecar_idle_timeout_minutes or 0)
            idle_timeout_sec = max(0, idle_minutes) * 60.0
            if (
                not self._leases
                and self._is_process_alive()
                and idle_timeout_sec > 0
                and self._last_activity_at is not None
                and (now - self._last_activity_at) >= idle_timeout_sec
            ):
                logger.info(
                    "Native sidecar idle for %d min; stopping to reclaim RAM",
                    idle_minutes,
                )
                await self._stop_process_locked(reason="idle timeout")

        for lease in expired_leases:
            await self._notify_lease_interrupted(lease, "native sidecar lease expired")
            await self._notify_lease_released(lease)

    async def _idle_monitor_loop(self) -> None:
        while not self._stopping:
            try:
                await asyncio.sleep(self._monitor_interval_sec)
                await self._check_idle_and_expiry_tick()
            except asyncio.CancelledError:
                break
            except Exception as err:
                logger.debug("NativeStreamHub monitor error: %s", err)

    def _collect_process_metrics(self) -> dict[str, Any]:
        proc = self._process
        if proc is None or proc.returncode is not None:
            return {"pid": None, "process_count": 0, "memory_mb": 0.0, "cpu_percent": 0.0}
        try:
            root = psutil.Process(proc.pid)
            children = root.children(recursive=True)
            all_procs = [root, *children]
            rss = 0
            cpu = 0.0
            for p in all_procs:
                try:
                    rss += p.memory_info().rss
                    cpu += p.cpu_percent(interval=None)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            return {
                "pid": proc.pid,
                "process_count": len(all_procs),
                "memory_mb": round(rss / (1024 * 1024), 1),
                "cpu_percent": round(cpu, 1),
            }
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return {"pid": proc.pid, "process_count": 0, "memory_mb": 0.0, "cpu_percent": 0.0}

    async def status(self) -> dict[str, Any]:
        settings = self.settings_store.get()
        binary = self.resolve_binary()
        alive = self._is_process_alive()
        health = await self._probe_health(self.url) if alive else None
        if health is not None:
            self._last_health = health
        metrics = (
            self._collect_process_metrics()
            if alive
            else {"pid": None, "process_count": 0, "memory_mb": 0.0, "cpu_percent": 0.0}
        )
        uptime = round(time.monotonic() - self._started_at, 1) if (alive and self._started_at is not None) else 0.0
        idle_sec = (
            round(time.monotonic() - self._last_activity_at, 1)
            if (alive and not self._leases and self._last_activity_at is not None)
            else 0.0
        )
        health_data = health or {}
        leases_list = [l.to_dict() for l in self._leases.values()]
        return {
            "available": bool(binary),
            "binary_path": binary,
            "running": alive,
            "healthy": health is not None,
            "url": self.url,
            "port": self.port,
            "version": str(health_data.get("version") or ""),
            "protocols": list(health_data.get("protocols") or []),
            "codecs": dict(health_data.get("codecs") or {}),
            "sidecar_active_sessions": int(health_data.get("active_sessions") or 0),
            "idle_timeout_minutes": int(settings.native_sidecar_idle_timeout_minutes),
            "idle_seconds": idle_sec,
            "uptime_seconds": uptime,
            "active_leases": leases_list,
            "active_lease_count": len(leases_list),
            **metrics,
        }

    async def get_status(self) -> dict[str, Any]:
        """Alias for status()."""
        return await self.status()
