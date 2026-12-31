"""Subprocess lifecycle manager for installed cloud-game backends."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx
import psutil

from cloudgame_manager.browser_hub import BrowserHub
from cloudgame_manager.catalog import GameCatalog
from cloudgame_manager.config import ManagerConfig
from cloudgame_manager.installer import resolve_venv_python
from cloudgame_manager.logging_setup import LogManager
from cloudgame_manager.models import GameInstanceRecord
from cloudgame_manager.native_hub import NativeStreamHub
from cloudgame_manager.storage import InstanceStore, SettingsStore

logger = logging.getLogger("cloudgame_manager.process")


class ProcessManagerError(RuntimeError):
    """Error raised during game process lifecycle operations."""


@dataclass
class _ManagedProc:
    game_id: str
    process: asyncio.subprocess.Process
    started_at: float
    last_activity_at: float = field(default_factory=time.monotonic)
    stdout_task: asyncio.Task[None] | None = None
    stderr_task: asyncio.Task[None] | None = None
    healthy: bool = False
    last_error: str = ""
    restart_attempts: int = 0
    intentional_stop: bool = False


class ProcessManager:
    """Manages child processes, health checks, resource stats, and log piping per game."""

    def __init__(
        self,
        config: ManagerConfig,
        catalog: GameCatalog,
        settings_store: SettingsStore,
        instance_store: InstanceStore,
        browser_hub: BrowserHub,
        log_manager: LogManager,
        native_hub: NativeStreamHub | None = None,
    ):
        self.config = config
        self.catalog = catalog
        self.settings_store = settings_store
        self.instance_store = instance_store
        self.browser_hub = browser_hub
        self.log_manager = log_manager
        self.native_hub = native_hub

        self._procs: dict[str, _ManagedProc] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._restart_attempts: dict[str, int] = {}
        self._restart_cap_warned: set[str] = set()
        self._monitor_task: asyncio.Task[None] | None = None
        self._stopping = False
        self._game_busy_callback: Callable[[str], bool] | None = None

    def set_game_busy_callback(self, callback: Callable[[str], bool] | None) -> None:
        """Register a callback returning True when a game backend must not be idle-stopped."""
        self._game_busy_callback = callback

    def touch_activity(self, game_id: str) -> None:
        """Refresh the last-activity timestamp for a running game backend."""
        mp = self._procs.get(game_id)
        if mp is not None:
            mp.last_activity_at = time.monotonic()

    def _is_game_busy(self, game_id: str) -> bool:
        cb = self._game_busy_callback
        if cb is None:
            return False
        try:
            return bool(cb(game_id))
        except Exception as err:
            logger.warning("Game busy check failed for %s: %s", game_id, err)
            return True

    def _lock_for(self, game_id: str) -> asyncio.Lock:
        lock = self._locks.get(game_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[game_id] = lock
        return lock

    def game_channel(self, game_id: str) -> str:
        return f"game:{game_id}"

    def get_upstream_endpoint(self, game_id: str) -> tuple[str, str | None]:
        """Return (base_url, uds_path_or_none) for transport-agnostic HTTP forwarding."""
        instance = self.instance_store.get(game_id)
        if instance is None:
            raise ProcessManagerError(f"游戏 {game_id} 未安装")
        if instance.transport == "uds" and instance.uds_path:
            return "http://localhost", instance.uds_path
        return f"http://127.0.0.1:{instance.port}", None

    def _resolve_repo_dir(self, instance: GameInstanceRecord) -> Path:
        if instance.install_mode == "local" and instance.local_source_path:
            return Path(instance.local_source_path).resolve()
        return self.config.game_dir(instance.game_id) / "repo"

    def start_background_monitor(self) -> None:
        if self._monitor_task is None or self._monitor_task.done():
            self._stopping = False
            self._monitor_task = asyncio.create_task(self._monitor_loop(), name="ProcessManagerMonitor")

    async def start_auto_start_games(self) -> None:
        for rec in self.instance_store.list_all():
            if rec.internal_token:
                self.log_manager.register_secret(rec.internal_token)
            if rec.installed and rec.auto_start:
                logger.info("Auto-starting game backend: %s", rec.game_id)
                try:
                    await self.start(rec.game_id)
                except Exception as err:
                    logger.error("Failed to auto-start %s: %s", rec.game_id, err)

    async def shutdown_all(self) -> None:
        self._stopping = True
        if self._monitor_task is not None:
            self._monitor_task.cancel()
            try:
                await self._monitor_task
            except asyncio.CancelledError:
                pass
            self._monitor_task = None
        for game_id in list(self._procs.keys()):
            try:
                await self.stop(game_id)
            except Exception as err:
                logger.warning("Error stopping %s during shutdown: %s", game_id, err)

    async def _probe_health(self, instance: GameInstanceRecord) -> bool:
        adapter = self.catalog.get(instance.game_id)
        health_path = adapter.spec.health_path if adapter else "/api/health"
        base_url, uds_path = self.get_upstream_endpoint(instance.game_id)
        transport = httpx.AsyncHTTPTransport(uds=uds_path) if uds_path else None
        try:
            async with httpx.AsyncClient(transport=transport, timeout=2.5, trust_env=False) as client:
                resp = await client.get(f"{base_url}{health_path}")
                return 200 <= resp.status_code < 400
        except Exception:
            return False

    async def _pipe_output(self, game_id: str, stream: asyncio.StreamReader | None, stream_name: str) -> None:
        if stream is None:
            return
        log_file = self.config.game_dir(game_id) / "logs" / "process.log"
        channel = self.game_channel(game_id)
        while True:
            try:
                raw = await stream.readline()
            except ValueError as err:
                self.log_manager.write_channel_line(
                    channel,
                    f"[truncated oversized {stream_name} line: {err}]",
                    level="WARNING",
                    logger_name=f"game.{game_id}.{stream_name}",
                    file_path=log_file,
                )
                continue
            if not raw:
                break
            text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if text:
                lvl = "WARNING" if stream_name == "stderr" else "INFO"
                self.log_manager.write_channel_line(
                    channel,
                    text,
                    level=lvl,
                    logger_name=f"game.{game_id}.{stream_name}",
                    file_path=log_file,
                )

    async def _terminate_proc(self, game_id: str, mp: _ManagedProc, *, grace_sec: float = 10.0) -> None:
        proc = mp.process
        if proc.returncode is None:
            logger.info("Stopping game backend %s (pid=%d)", game_id, proc.pid)
            try:
                if sys.platform != "win32":
                    os.killpg(proc.pid, signal.SIGTERM)
                else:
                    proc.terminate()
            except ProcessLookupError:
                pass
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=grace_sec)
            except asyncio.TimeoutError:
                logger.warning("Force killing game backend %s (pid=%d)", game_id, proc.pid)
                try:
                    if sys.platform != "win32":
                        os.killpg(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except Exception:
                    pass
        pipe_tasks = [t for t in (mp.stdout_task, mp.stderr_task) if t is not None]
        mp.stdout_task = None
        mp.stderr_task = None
        for t in pipe_tasks:
            if not t.done():
                t.cancel()
        if pipe_tasks:
            await asyncio.gather(*pipe_tasks, return_exceptions=True)
        mp.healthy = False

    async def _check_auto_restart_tick(self) -> None:
        idle_timeout_min = max(0, int(getattr(self.settings_store.get(), "game_idle_timeout_minutes", 15) or 0))
        idle_timeout_sec = idle_timeout_min * 60.0
        for game_id, mp in list(self._procs.items()):
            instance = self.instance_store.get(game_id)
            if instance is None:
                continue
            alive = mp.process.returncode is None
            if alive:
                mp.healthy = await self._probe_health(instance)
                now = time.monotonic()
                if mp.healthy and (now - mp.started_at) >= 60.0:
                    self._restart_attempts[game_id] = 0
                    self._restart_cap_warned.discard(game_id)
                if idle_timeout_sec > 0 and not self._stopping:
                    if self._is_game_busy(game_id):
                        mp.last_activity_at = now
                    elif (now - mp.last_activity_at) >= idle_timeout_sec:
                        logger.info(
                            "Game backend %s (pid=%d) idle for %d min; stopping to reclaim RAM",
                            game_id,
                            mp.process.pid,
                            idle_timeout_min,
                        )
                        try:
                            await self.stop(game_id)
                        except Exception as err:
                            logger.warning("Failed to idle-stop game backend %s: %s", game_id, err)
                        continue
            else:
                mp.healthy = False
                if not mp.intentional_stop and instance.auto_restart and not self._stopping:
                    attempts = self._restart_attempts.get(game_id, 0) + 1
                    if attempts <= 5:
                        self._restart_attempts[game_id] = attempts
                        mp.restart_attempts = attempts
                        logger.warning(
                            "Game %s exited unexpectedly (rc=%s); auto-restarting (attempt %d/5)",
                            game_id,
                            mp.process.returncode,
                            attempts,
                        )
                        try:
                            await self.start(game_id, _is_auto_restart=True)
                        except Exception as err:
                            logger.error("Auto-restart failed for %s: %s", game_id, err)
                    elif game_id not in self._restart_cap_warned:
                        self._restart_cap_warned.add(game_id)
                        logger.error(
                            "Game %s exceeded max auto-restart attempts (5); giving up until manual start",
                            game_id,
                        )

    async def _monitor_loop(self) -> None:
        while not self._stopping:
            try:
                await asyncio.sleep(10.0)
                await self._check_auto_restart_tick()
            except asyncio.CancelledError:
                break
            except Exception as err:
                logger.debug("Process monitor error: %s", err)

    async def start(
        self,
        game_id: str,
        *,
        wait_healthy_sec: float = 30.0,
        _is_auto_restart: bool = False,
    ) -> dict[str, Any]:
        adapter = self.catalog.get(game_id)
        if adapter is None:
            raise ProcessManagerError(f"不支持的游戏项目: {game_id}")
        instance = self.instance_store.get(game_id)
        if instance is None or not instance.installed:
            raise ProcessManagerError(f"游戏 {game_id} 尚未安装")

        async with self._lock_for(game_id):
            if not _is_auto_restart:
                self._restart_attempts[game_id] = 0
                self._restart_cap_warned.discard(game_id)

            existing = self._procs.get(game_id)
            if existing is not None and existing.process.returncode is None:
                existing.healthy = await self._probe_health(instance)
                return self.get_status(game_id)

            game_dir = self.config.game_dir(game_id)
            repo_dir = self._resolve_repo_dir(instance)
            if adapter.requires_repo_dir(instance=instance, game_dir=game_dir, repo_dir=repo_dir):
                if not repo_dir.is_dir():
                    raise ProcessManagerError(f"源码目录不存在: {repo_dir}")

            launch_cwd = adapter.resolve_launch_cwd(instance=instance, game_dir=game_dir, repo_dir=repo_dir)
            if not launch_cwd.is_dir():
                raise ProcessManagerError(f"运行目录不存在: {launch_cwd}")

            venv_python = resolve_venv_python(game_dir / "venv")
            if adapter.spec.runtime_type == "python" and not venv_python.is_file():
                raise ProcessManagerError(f"虚拟环境不存在，请先安装或重装 {game_id}: {venv_python}")

            if instance.internal_token:
                self.log_manager.register_secret(instance.internal_token)

            cmd = adapter.build_launch_command(
                instance=instance,
                game_dir=game_dir,
                repo_dir=repo_dir,
                venv_python=venv_python,
            )
            env_kwargs: dict[str, Any] = {
                "instance": instance,
                "game_dir": game_dir,
                "repo_dir": repo_dir,
                "settings": self.settings_store.get(),
                "browser_cdp_url": self.browser_hub.cdp_url,
                "browser_profiles_dir": self.config.browser_profiles_dir,
            }
            sig_params = inspect.signature(adapter.build_launch_env).parameters
            if "browser_login_cdp_url" in sig_params:
                env_kwargs["browser_login_cdp_url"] = self.browser_hub.login_cdp_url
            if "transport_mode" in sig_params:
                env_kwargs["transport_mode"] = instance.transport_mode
            if "native_sidecar_url" in sig_params:
                env_kwargs["native_sidecar_url"] = self.native_hub.url if self.native_hub is not None else ""
            if "native_sidecar_token" in sig_params:
                env_kwargs["native_sidecar_token"] = self.native_hub.token if self.native_hub is not None else ""
            env = adapter.build_launch_env(**env_kwargs)

            logger.info("Starting game backend %s on port %d (cwd=%s)", game_id, instance.port, launch_cwd)
            kwargs: dict[str, Any] = {
                "cwd": str(launch_cwd),
                "env": env,
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.PIPE,
                "limit": 1024 * 1024,
            }
            if sys.platform != "win32":
                kwargs["start_new_session"] = True

            proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
            now_mono = time.monotonic()
            mp = _ManagedProc(
                game_id=game_id,
                process=proc,
                started_at=now_mono,
                last_activity_at=now_mono,
                restart_attempts=self._restart_attempts.get(game_id, 0),
            )
            mp.stdout_task = asyncio.create_task(self._pipe_output(game_id, proc.stdout, "stdout"))
            mp.stderr_task = asyncio.create_task(self._pipe_output(game_id, proc.stderr, "stderr"))
            self._procs[game_id] = mp

            deadline = time.monotonic() + wait_healthy_sec
            while time.monotonic() < deadline:
                if proc.returncode is not None:
                    mp.last_error = f"进程启动后提前退出 (exit_code={proc.returncode})"
                    logger.error("Game %s exited early with code %s", game_id, proc.returncode)
                    raise ProcessManagerError(mp.last_error)
                if await self._probe_health(instance):
                    mp.healthy = True
                    logger.info("Game %s is healthy on 127.0.0.1:%d (pid=%d)", game_id, instance.port, proc.pid)
                    return self.get_status(game_id)
                await asyncio.sleep(0.3)

            mp.last_error = f"进程启动后在 {wait_healthy_sec:.1f}s 内未通过健康检查"
            logger.error("Game %s (pid=%d) failed health check within %.1fs; terminating", game_id, proc.pid, wait_healthy_sec)
            mp.intentional_stop = True
            await self._terminate_proc(game_id, mp, grace_sec=5.0)
            raise ProcessManagerError(mp.last_error)

    async def stop(self, game_id: str, *, grace_sec: float = 10.0) -> dict[str, Any]:
        async with self._lock_for(game_id):
            self._restart_attempts[game_id] = 0
            self._restart_cap_warned.discard(game_id)
            mp = self._procs.get(game_id)
            if mp is None:
                return self.get_status(game_id)
            mp.intentional_stop = True
            await self._terminate_proc(game_id, mp, grace_sec=grace_sec)
            self._procs.pop(game_id, None)
            return self.get_status(game_id)

    async def restart(self, game_id: str) -> dict[str, Any]:
        await self.stop(game_id)
        return await self.start(game_id)

    async def restart_game(self, game_id: str) -> dict[str, Any]:
        """Alias for restart()."""
        return await self.restart(game_id)

    async def ensure_running(self, game_id: str, *, allow_wake: bool = True) -> GameInstanceRecord:
        instance = self.instance_store.get(game_id)
        if instance is None or not instance.installed:
            raise ProcessManagerError(f"游戏 {game_id} 未安装")
        mp = self._procs.get(game_id)
        if mp is not None and mp.process.returncode is None:
            mp.last_activity_at = time.monotonic()
            if mp.healthy or await self._probe_health(instance):
                mp.healthy = True
                return instance
            if allow_wake and instance.auto_wake:
                logger.warning(
                    "Game %s (pid=%d) is alive but failed health check; restarting",
                    game_id,
                    mp.process.pid,
                )
                await self.restart(game_id)
                return instance
            raise ProcessManagerError(f"游戏 {game_id} 进程无响应（健康检查失败）")
        if allow_wake and instance.auto_wake:
            await self.start(game_id)
            return instance
        raise ProcessManagerError(f"游戏 {game_id} 未运行")

    def is_running(self, game_id: str) -> bool:
        mp = self._procs.get(game_id)
        return mp is not None and mp.process.returncode is None

    def _collect_metrics(self, mp: _ManagedProc) -> dict[str, Any]:
        if mp.process.returncode is not None:
            return {"pid": None, "process_count": 0, "memory_mb": 0.0, "cpu_percent": 0.0}
        try:
            root = psutil.Process(mp.process.pid)
            all_procs = [root, *root.children(recursive=True)]
            rss = 0
            cpu = 0.0
            for p in all_procs:
                try:
                    rss += p.memory_info().rss
                    cpu += p.cpu_percent(interval=None)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            return {
                "pid": mp.process.pid,
                "process_count": len(all_procs),
                "memory_mb": round(rss / (1024 * 1024), 1),
                "cpu_percent": round(cpu, 1),
            }
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return {"pid": mp.process.pid, "process_count": 0, "memory_mb": 0.0, "cpu_percent": 0.0}

    def get_status(self, game_id: str) -> dict[str, Any]:
        instance = self.instance_store.get(game_id)
        if instance is None or not instance.installed:
            return {
                "game_id": game_id,
                "installed": False,
                "state": "not_installed",
                "running": False,
                "healthy": False,
                "pid": None,
                "port": None,
                "memory_mb": 0.0,
                "cpu_percent": 0.0,
                "uptime_seconds": 0.0,
                "last_error": "",
            }
        mp = self._procs.get(game_id)
        if mp is None:
            return {
                "game_id": game_id,
                "installed": True,
                "state": "stopped",
                "running": False,
                "healthy": False,
                "pid": None,
                "port": instance.port,
                "memory_mb": 0.0,
                "cpu_percent": 0.0,
                "uptime_seconds": 0.0,
                "last_error": "",
            }
        alive = mp.process.returncode is None
        metrics = self._collect_metrics(mp) if alive else {
            "pid": None,
            "process_count": 0,
            "memory_mb": 0.0,
            "cpu_percent": 0.0,
        }
        idle_timeout_min = max(0, int(getattr(self.settings_store.get(), "game_idle_timeout_minutes", 15) or 0))
        if alive:
            now_mono = time.monotonic()
            state = "running" if mp.healthy else "starting"
            uptime = round(now_mono - mp.started_at, 1)
            idle_seconds = round(max(0.0, now_mono - mp.last_activity_at), 1)
        else:
            state = "error" if (mp.process.returncode not in (0, None) and not mp.intentional_stop) else "stopped"
            uptime = 0.0
            idle_seconds = 0.0
        return {
            "game_id": game_id,
            "installed": True,
            "state": state,
            "running": alive,
            "healthy": alive and mp.healthy,
            "port": instance.port,
            "uptime_seconds": uptime,
            "idle_seconds": idle_seconds,
            "idle_timeout_minutes": idle_timeout_min,
            "last_error": mp.last_error,
            "exit_code": mp.process.returncode,
            **metrics,
        }
