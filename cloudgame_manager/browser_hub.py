"""Dual shared headless Chromium hub (`task` + `login` pools, CDP endpoints, cross-pool profile isolation)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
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

from cloudgame_manager.config import ManagerConfig, detect_browser_path
from cloudgame_manager.logging_setup import LogManager
from cloudgame_manager.models import BrowserLease
from cloudgame_manager.storage import SettingsStore

logger = logging.getLogger("cloudgame_manager.browser")

_LOCK_FILES = ("SingletonLock", "SingletonSocket", "SingletonCookie", "lockfile")
VALID_BROWSER_POOLS = ("task", "login")


class BrowserHubError(RuntimeError):
    """Base error raised by BrowserHub."""


class BrowserBusyError(BrowserHubError):
    """Raised when a browser pool or target profile is currently leased by another task/session."""


def build_shared_chromium_args(
    *,
    cdp_port: int,
    profile_dir: Path,
    headless: bool = True,
    mute_audio: bool = True,
    width: int = 1280,
    height: int = 720,
    extra_args: list[str] | None = None,
) -> list[str]:
    """Build Chromium flags suitable for Docker & desktop headless cloud gaming."""
    args = [
        "--remote-debugging-address=127.0.0.1",
        f"--remote-debugging-port={cdp_port}",
        "--remote-allow-origins=*",
        f"--user-data-dir={profile_dir}",
        f"--window-size={width},{height}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        "--disable-dev-shm-usage",
        "--autoplay-policy=no-user-gesture-required",
        "--disable-blink-features=AutomationControlled",
        "--force-device-scale-factor=1",
        "--force-color-profile=srgb",
        "--webrtc-ip-handling-policy=default",
        "--enable-unsafe-swiftshader",
        "--lang=zh-CN",
        "--accept-lang=zh-CN,zh",
    ]
    if sys.platform != "win32":
        args.extend(["--no-sandbox", "--disable-setuid-sandbox"])
    if sys.platform.startswith("linux"):
        args.append("--password-store=basic")
    if headless:
        args.append("--headless=new")
        args.append(f"--screen-info={{{width}x{height}}}")
    if mute_audio:
        args.append("--mute-audio")
    for item in extra_args or []:
        cleaned = str(item).strip()
        if cleaned and cleaned not in args:
            args.append(cleaned)
    return args


def _clean_profile_locks(profile_dir: Path) -> None:
    for name in _LOCK_FILES:
        p = profile_dir / name
        if p.exists() or p.is_symlink():
            try:
                p.unlink()
            except OSError:
                pass


class _BrowserPool:
    """Single managed shared headless Chromium instance belonging to a named pool ('task' or 'login')."""

    def __init__(
        self,
        *,
        name: str,
        config: ManagerConfig,
        settings_store: SettingsStore,
        log_manager: LogManager,
        cdp_probe: Callable[[str], Any] | None = None,
    ):
        self.name = name
        self.config = config
        self.settings_store = settings_store
        self.log_manager = log_manager
        self._cdp_probe = cdp_probe

        self._process: asyncio.subprocess.Process | None = None
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._active_profile_dir: Path | None = None
        self._active_game_id: str = ""
        self._active_account_tag: str = ""
        self._active_launch_fingerprint: tuple[Any, ...] | None = None
        self._started_at: float = 0.0
        self._last_activity_at: float = 0.0
        self._lease: BrowserLease | None = None
        self._lease_expires_monotonic: float = 0.0
        self._cdp_port: int = self._configured_port()

    def _configured_port(self) -> int:
        settings = self.settings_store.get()
        if self.name == "login":
            return int(settings.login_browser_cdp_port or self.config.login_browser_cdp_port or 9223)
        return int(settings.browser_cdp_port or self.config.browser_cdp_port or 9222)

    @property
    def cdp_port(self) -> int:
        if self._is_process_alive():
            return self._cdp_port
        return self._configured_port()

    @property
    def cdp_url(self) -> str:
        return f"http://127.0.0.1:{self.cdp_port}"

    def _is_process_alive(self) -> bool:
        return self._process is not None and self._process.returncode is None

    def _resolve_browser_binary(self) -> str:
        settings = self.settings_store.get()
        candidate = (settings.browser_path or self.config.browser_path or detect_browser_path()).strip()
        if not candidate:
            raise BrowserHubError(
                "未找到可用的 Chromium/Chrome 可执行文件，请在系统设置中填写 browser_path 或安装 chromium。"
            )
        if not Path(candidate).is_file() and shutil.which(candidate) is None:
            raise BrowserHubError(f"浏览器路径不存在: {candidate}")
        return candidate

    async def _probe_cdp_ready(self, cdp_url: str) -> dict[str, Any] | None:
        if self._cdp_probe is not None:
            res = self._cdp_probe(cdp_url)
            if asyncio.iscoroutine(res):
                return await res
            return res
        try:
            async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
                resp = await client.get(f"{cdp_url}/json/version")
                if resp.status_code == 200:
                    return resp.json()
        except Exception:
            return None
        return None

    async def _pipe_stream(self, stream: asyncio.StreamReader | None, stream_name: str) -> None:
        if stream is None:
            return
        log_file = self.config.logs_dir / "browser.log"
        while True:
            try:
                raw = await stream.readline()
            except ValueError as err:
                self.log_manager.write_channel_line(
                    "browser",
                    f"[chromium:{self.name}:{stream_name}] [truncated oversized output line: {err}]",
                    level="WARNING",
                    logger_name=f"cloudgame_manager.browser.{self.name}",
                    file_path=log_file,
                )
                continue
            if not raw:
                break
            text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if text:
                lvl = "WARNING" if stream_name == "stderr" else "INFO"
                self.log_manager.write_channel_line(
                    "browser",
                    f"[chromium:{self.name}:{stream_name}] {text}",
                    level=lvl,
                    logger_name=f"cloudgame_manager.browser.{self.name}",
                    file_path=log_file,
                )

    def _resolve_launch_spec(
        self,
        *,
        viewport: tuple[int, int] | None = None,
    ) -> tuple[str, int, bool, bool, int, int, tuple[str, ...]]:
        binary = self._resolve_browser_binary()
        settings = self.settings_store.get()
        cdp_port = self._configured_port()
        width = int(viewport[0]) if viewport and viewport[0] > 0 else int(settings.browser_window_width or 1280)
        height = int(viewport[1]) if viewport and viewport[1] > 0 else int(settings.browser_window_height or 720)
        extra_args = tuple(str(x).strip() for x in (settings.browser_extra_args or []) if str(x).strip())
        return (
            binary,
            cdp_port,
            bool(settings.browser_headless),
            bool(settings.browser_mute_audio),
            width,
            height,
            extra_args,
        )

    async def launch(
        self,
        game_id: str,
        account_tag: str,
        profile_dir: Path,
        *,
        viewport: tuple[int, int] | None = None,
    ) -> None:
        spec = self._resolve_launch_spec(viewport=viewport)
        binary, cdp_port, headless, mute_audio, width, height, extra_args = spec
        self._cdp_port = cdp_port

        profile_dir.mkdir(parents=True, exist_ok=True)
        _clean_profile_locks(profile_dir)

        args = build_shared_chromium_args(
            cdp_port=self._cdp_port,
            profile_dir=profile_dir,
            headless=headless,
            mute_audio=mute_audio,
            width=width,
            height=height,
            extra_args=list(extra_args),
        )
        cmd = [binary, *args, "about:blank"]
        logger.info(
            "Launching shared Chromium [%s] for %s/%s on CDP :%d (headless=%s, viewport=%dx%d)",
            self.name,
            game_id,
            account_tag,
            self._cdp_port,
            headless,
            width,
            height,
        )

        launch_env = os.environ.copy()
        launch_env["LANGUAGE"] = "zh_CN:zh"
        if not launch_env.get("LANG"):
            launch_env["LANG"] = "C.UTF-8"

        kwargs: dict[str, Any] = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "limit": 1024 * 1024,
            "env": launch_env,
        }
        if sys.platform != "win32":
            kwargs["start_new_session"] = True

        self._process = await asyncio.create_subprocess_exec(*cmd, **kwargs)
        self._active_profile_dir = profile_dir
        self._active_game_id = game_id
        self._active_account_tag = account_tag
        self._active_launch_fingerprint = spec
        self._started_at = time.monotonic()
        self._last_activity_at = self._started_at
        self._stdout_task = asyncio.create_task(self._pipe_stream(self._process.stdout, "stdout"))
        self._stderr_task = asyncio.create_task(self._pipe_stream(self._process.stderr, "stderr"))

        try:
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                if not self._is_process_alive():
                    rc = self._process.returncode if self._process else -1
                    await self.stop_process(reason="early exit")
                    raise BrowserHubError(
                        f"共享无头浏览器 [{self.name}] 启动后提前退出 (exit_code={rc})，请查看 browser.log"
                    )
                info = await self._probe_cdp_ready(self.cdp_url)
                if info is not None:
                    logger.info(
                        "Shared Chromium [%s] ready on %s (%s)",
                        self.name,
                        self.cdp_url,
                        info.get("Browser", "Chromium"),
                    )
                    return
                await asyncio.sleep(0.25)

            await self.stop_process(reason="cdp timeout")
            raise BrowserHubError(f"共享无头浏览器 [{self.name}] 在 {self.cdp_url} 启动超时，请检查 Chromium 依赖与日志")
        except BaseException:
            if self._process is not None or self._stdout_task is not None or self._stderr_task is not None:
                await self.stop_process(reason="launch aborted")
            raise

    @staticmethod
    def _is_pgrp_alive(pgid: int) -> bool:
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return False

    async def _try_cdp_browser_close(self, cdp_url: str, *, timeout: float = 1.0) -> bool:
        """Best-effort CDP Browser.close so Chromium flushes Cookies/LocalStorage cleanly."""
        try:
            async def _send_close() -> bool:
                if self._cdp_probe is not None:
                    res = self._cdp_probe(cdp_url)
                    info = await res if asyncio.iscoroutine(res) else res
                else:
                    async with httpx.AsyncClient(timeout=min(timeout, 0.8), trust_env=False) as client:
                        resp = await client.get(f"{cdp_url}/json/version")
                        info = resp.json() if resp.status_code == 200 else None
                if not isinstance(info, dict):
                    return False
                ws_url = str(info.get("webSocketDebuggerUrl") or "").strip()
                if not ws_url:
                    return False

                import websockets

                async with websockets.connect(
                    ws_url,
                    open_timeout=min(timeout, 0.8),
                    close_timeout=0.3,
                ) as ws:
                    await ws.send(json.dumps({"id": 1, "method": "Browser.close"}))
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=0.3)
                        msg = json.loads(raw)
                        if isinstance(msg, dict) and "error" in msg:
                            return False
                    except Exception:
                        # Chromium may close the DevTools socket immediately upon accepting Browser.close
                        pass
                return True

            return await asyncio.wait_for(_send_close(), timeout=timeout)
        except Exception:
            return False

    async def _sweep_pgrp_stragglers(self, pgid: int, *, grace_sec: float = 0.5) -> None:
        """Sweep any remaining straggler children in process group `pgid` with SIGTERM -> grace -> SIGKILL."""
        if not pgid or not self._is_pgrp_alive(pgid):
            return
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            return
        except Exception:
            pass
        grace_deadline = time.monotonic() + grace_sec
        while self._is_pgrp_alive(pgid) and time.monotonic() < grace_deadline:
            await asyncio.sleep(0.05)
        if self._is_pgrp_alive(pgid):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    async def stop_process(self, *, reason: str = "") -> None:
        proc = self._process
        self._process = None
        launched_cdp_port = self._cdp_port if self._active_launch_fingerprint is not None else 0
        if proc is not None:
            logger.info("Stopping shared Chromium [%s] (pid=%s, reason=%s)", self.name, proc.pid, reason or "requested")
            # Step 1a: If root is still alive and CDP was launched, try graceful CDP Browser.close first.
            if (
                proc.returncode is None
                and launched_cdp_port > 0
                and reason not in ("early exit", "cdp timeout", "launch aborted")
            ):
                if await self._try_cdp_browser_close(f"http://127.0.0.1:{launched_cdp_port}", timeout=1.0):
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=3.0)
                    except asyncio.TimeoutError:
                        pass

            # Step 1b: Gracefully terminate ONLY the root Chromium process (SIGTERM to proc.pid ONLY,
            # NOT killpg!) so NetworkService / StorageService / zygote stay alive while the browser
            # flushes Cookies, Local Storage, and Session Storage WALs cleanly to disk.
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

            # Step 2: ONLY AFTER root exited (or timed out), sweep any remaining straggler/orphan
            # children in process group `pgid` (SIGTERM -> 0.5s grace -> SIGKILL).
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
                        grace_deadline = time.monotonic() + 0.5
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=0.5)
                        except asyncio.TimeoutError:
                            pass
                        while self._is_pgrp_alive(pgid) and time.monotonic() < grace_deadline:
                            await asyncio.sleep(0.05)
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
                else:
                    await self._sweep_pgrp_stragglers(pgid, grace_sec=0.5)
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
        self._active_profile_dir = None
        self._active_game_id = ""
        self._active_account_tag = ""
        self._active_launch_fingerprint = None
        self._started_at = 0.0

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

    async def get_status(self) -> dict[str, Any]:
        settings = self.settings_store.get()
        alive = self._is_process_alive()
        cdp_info = await self._probe_cdp_ready(self.cdp_url) if alive else None
        metrics = (
            self._collect_process_metrics()
            if alive
            else {"pid": None, "process_count": 0, "memory_mb": 0.0, "cpu_percent": 0.0}
        )
        uptime = round(time.monotonic() - self._started_at, 1) if (alive and self._started_at > 0) else 0.0
        idle_sec = (
            round(time.monotonic() - self._last_activity_at, 1)
            if (alive and self._lease is None and self._last_activity_at > 0)
            else 0.0
        )
        return {
            "pool": self.name,
            "running": alive,
            "cdp_ready": cdp_info is not None,
            "cdp_url": self.cdp_url,
            "cdp_port": self.cdp_port,
            "browser_version": (cdp_info or {}).get("Browser", ""),
            "browser_path": settings.browser_path or self.config.browser_path or detect_browser_path(),
            "headless": settings.browser_headless,
            "mute_audio": settings.browser_mute_audio,
            "idle_timeout_sec": settings.browser_idle_timeout_sec,
            "idle_seconds": idle_sec,
            "uptime_seconds": uptime,
            "active_game_id": self._active_game_id,
            "active_account_tag": self._active_account_tag,
            "active_profile_dir": str(self._active_profile_dir) if self._active_profile_dir else "",
            "lease": self._lease.to_dict() if self._lease else None,
            **metrics,
        }


class BrowserHub:
    """Manages two dedicated shared headless Chromium pools ('task' and 'login') with cross-pool profile safety."""

    def __init__(
        self,
        config: ManagerConfig,
        settings_store: SettingsStore,
        log_manager: LogManager,
        *,
        cdp_probe: Callable[[str], Any] | None = None,
        on_lease_interrupted: Callable[[BrowserLease, str], Any] | None = None,
        on_lease_released: Callable[[BrowserLease], Any] | None = None,
    ):
        self.config = config
        self.settings_store = settings_store
        self.log_manager = log_manager
        self._cdp_probe = cdp_probe
        self._on_lease_interrupted = on_lease_interrupted
        self._on_lease_released = on_lease_released

        self._lock = asyncio.Lock()
        self._pools: dict[str, _BrowserPool] = {
            "task": _BrowserPool(
                name="task",
                config=config,
                settings_store=settings_store,
                log_manager=log_manager,
                cdp_probe=cdp_probe,
            ),
            "login": _BrowserPool(
                name="login",
                config=config,
                settings_store=settings_store,
                log_manager=log_manager,
                cdp_probe=cdp_probe,
            ),
        }
        self._monitor_task: asyncio.Task[None] | None = None
        self._stopping = False

    def set_lease_interrupted_callback(self, callback: Callable[[BrowserLease, str], Any] | None) -> None:
        self._on_lease_interrupted = callback

    def set_lease_released_callback(self, callback: Callable[[BrowserLease], Any] | None) -> None:
        self._on_lease_released = callback

    async def _notify_lease_interrupted(self, lease: BrowserLease | None, reason: str) -> None:
        if lease is None or self._on_lease_interrupted is None:
            return
        try:
            res = self._on_lease_interrupted(lease, reason)
            if asyncio.iscoroutine(res):
                await res
        except Exception as err:
            logger.warning("on_lease_interrupted callback failed (%s): %s", reason, err)

    async def _notify_lease_released(self, lease: BrowserLease | None) -> None:
        if lease is None or self._on_lease_released is None:
            return
        try:
            res = self._on_lease_released(lease)
            if asyncio.iscoroutine(res):
                await res
        except Exception as err:
            logger.debug("on_lease_released callback failed: %s", err)

    def get_pool(self, name: str = "task") -> _BrowserPool:
        key = (name or "task").strip().lower()
        pool = self._pools.get(key)
        if pool is None:
            raise BrowserHubError(f"不支持的浏览器池: {name}（应为 task 或 login）")
        return pool

    def _sibling_pool(self, name: str) -> _BrowserPool:
        return self._pools["login" if name == "task" else "task"]

    @property
    def cdp_port(self) -> int:
        return self._pools["task"].cdp_port

    @property
    def cdp_url(self) -> str:
        return self._pools["task"].cdp_url

    @property
    def login_cdp_port(self) -> int:
        return self._pools["login"].cdp_port

    @property
    def login_cdp_url(self) -> str:
        return self._pools["login"].cdp_url

    def is_profile_leased_in_other_pool(self, pool_name: str, game_id: str, account_tag: str) -> bool:
        sibling = self._sibling_pool(self.get_pool(pool_name).name)
        if sibling._lease is None:
            return False
        target_dir = self.config.browser_profile_dir(game_id, account_tag)
        return Path(sibling._lease.profile_dir) == target_dir

    def start_background_monitor(self) -> None:
        if self._monitor_task is None or self._monitor_task.done():
            self._stopping = False
            self._monitor_task = asyncio.create_task(self._idle_monitor_loop(), name="BrowserHubMonitor")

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
            for p in self._pools.values():
                p._lease = None
                p._lease_expires_monotonic = 0.0
                await p.stop_process(reason="manager shutdown")

    async def _idle_monitor_loop(self) -> None:
        while not self._stopping:
            try:
                await asyncio.sleep(10.0)
                expired_leases: list[BrowserLease] = []
                async with self._lock:
                    now = time.monotonic()
                    idle_timeout = self.settings_store.get().browser_idle_timeout_sec
                    for p in self._pools.values():
                        if p._lease is not None and p._lease_expires_monotonic > 0:
                            if now >= p._lease_expires_monotonic:
                                logger.warning(
                                    "Browser lease %s [%s] (%s/%s, purpose=%s) expired; releasing",
                                    p._lease.lease_id,
                                    p.name,
                                    p._lease.game_id,
                                    p._lease.account_tag,
                                    p._lease.purpose,
                                )
                                expired_leases.append(p._lease)
                                p._lease = None
                                p._lease_expires_monotonic = 0.0
                                p._last_activity_at = now
                                if p._process is not None:
                                    await p.stop_process(reason=f"{p.name} lease expired")
                        if (
                            p._lease is None
                            and p._is_process_alive()
                            and idle_timeout > 0
                            and (now - p._last_activity_at) >= idle_timeout
                        ):
                            logger.info(
                                "Shared browser [%s] idle for %ds; stopping to reclaim RAM",
                                p.name,
                                idle_timeout,
                            )
                            await p.stop_process(reason="idle timeout")
                for lease in expired_leases:
                    await self._notify_lease_interrupted(lease, "browser lease expired")
                    await self._notify_lease_released(lease)
            except asyncio.CancelledError:
                break
            except Exception as err:
                logger.debug("BrowserHub monitor error: %s", err)

    async def _ensure_profile_free_in_sibling_locked(self, pool_name: str, profile_dir: Path) -> None:
        """Prevent Chromium SingletonLock conflicts across 'task' and 'login' pools on the same profile_dir."""
        sibling = self._sibling_pool(pool_name)
        if sibling._lease is not None and Path(sibling._lease.profile_dir) == profile_dir:
            raise BrowserBusyError(
                f"账号 Profile ({sibling._lease.game_id}/{sibling._lease.account_tag}) "
                f"正被 {sibling.name} 浏览器池占用 ({sibling._lease.purpose})"
            )
        if sibling._process is not None and sibling._active_profile_dir == profile_dir:
            logger.info(
                "Stopping idle [%s] Chromium holding profile %s before [%s] pool opens it",
                sibling.name,
                profile_dir,
                pool_name,
            )
            await sibling.stop_process(reason=f"profile needed by {pool_name} pool")

    async def start(
        self,
        *,
        game_id: str = "shared",
        account_tag: str = "default",
        viewport: tuple[int, int] | None = None,
        pool: str = "task",
    ) -> dict[str, Any]:
        """Explicitly start or ensure the requested browser pool is running for a given profile."""
        target = self.get_pool(pool)
        async with self._lock:
            if target._lease is not None:
                raise BrowserBusyError(
                    f"共享浏览器 [{target.name}] 正被 {target._lease.game_id}/{target._lease.account_tag} ({target._lease.purpose}) 占用"
                )
            profile_dir = self.config.browser_profile_dir(game_id, account_tag)
            await self._ensure_profile_free_in_sibling_locked(target.name, profile_dir)
            desired_fp = target._resolve_launch_spec(viewport=viewport)
            if (
                target._is_process_alive()
                and target._active_profile_dir == profile_dir
                and target._active_launch_fingerprint == desired_fp
                and (await target._probe_cdp_ready(target.cdp_url)) is not None
            ):
                target._last_activity_at = time.monotonic()
            else:
                if target._process is not None:
                    await target.stop_process(reason="profile or settings change")
                await target.launch(game_id, account_tag, profile_dir, viewport=viewport)
        return await self.get_status()

    async def stop(self, *, force: bool = False, pool: str = "task") -> dict[str, Any]:
        """Stop one ('task' | 'login') or both ('all') shared Chromium pools."""
        pool_key = (pool or "task").strip().lower()
        targets = list(self._pools.values()) if pool_key == "all" else [self.get_pool(pool_key)]
        interrupted: list[BrowserLease] = []
        async with self._lock:
            if not force:
                for p in targets:
                    if p._lease is not None:
                        raise BrowserBusyError(
                            f"共享浏览器 [{p.name}] 正在使用中 ({p._lease.game_id}/{p._lease.account_tag})，请先停止任务或传入 force=true"
                        )
            for p in targets:
                if force and p._lease is not None:
                    interrupted.append(p._lease)
                    p._lease = None
                    p._lease_expires_monotonic = 0.0
                await p.stop_process(reason="manual stop" if not force else "force stop")
        for lease in interrupted:
            await self._notify_lease_interrupted(lease, f"shared browser [{lease.pool}] force stopped")
            await self._notify_lease_released(lease)
        return await self.get_status()

    async def restart(
        self,
        *,
        game_id: str = "",
        account_tag: str = "",
        force: bool = False,
        viewport: tuple[int, int] | None = None,
        pool: str = "task",
    ) -> dict[str, Any]:
        pool_key = (pool or "task").strip().lower()
        targets = list(self._pools.values()) if pool_key == "all" else [self.get_pool(pool_key)]
        interrupted: list[BrowserLease] = []
        async with self._lock:
            if not force:
                for p in targets:
                    if p._lease is not None:
                        raise BrowserBusyError(f"共享浏览器 [{p.name}] 正在被任务占用，无法重启")
            for p in targets:
                default_game = "shared-login" if p.name == "login" else "shared"
                target_game = game_id or p._active_game_id or default_game
                target_acc = account_tag or p._active_account_tag or "default"
                if force and p._lease is not None:
                    interrupted.append(p._lease)
                    p._lease = None
                    p._lease_expires_monotonic = 0.0
                await p.stop_process(reason="restart")
                profile_dir = self.config.browser_profile_dir(target_game, target_acc)
                await self._ensure_profile_free_in_sibling_locked(p.name, profile_dir)
                await p.launch(target_game, target_acc, profile_dir, viewport=viewport)
        for lease in interrupted:
            await self._notify_lease_interrupted(lease, f"shared browser [{lease.pool}] force restarted")
            await self._notify_lease_released(lease)
        return await self.get_status()

    async def acquire_lease(
        self,
        *,
        game_id: str,
        account_tag: str = "default",
        purpose: str = "task",
        mode: str = "cdp",
        ttl_sec: int | None = None,
        viewport: tuple[int, int] | None = None,
        pool: str = "task",
    ) -> BrowserLease:
        """Acquire exclusive ownership over the specified browser pool ('task' or 'login')."""
        target = self.get_pool(pool)
        async with self._lock:
            if target._lease is not None:
                raise BrowserBusyError(
                    f"共享浏览器 [{target.name}] 正被 {target._lease.game_id}/{target._lease.account_tag} ({target._lease.purpose}) 占用"
                )
            profile_dir = self.config.browser_profile_dir(game_id, account_tag)
            profile_dir.mkdir(parents=True, exist_ok=True)
            await self._ensure_profile_free_in_sibling_locked(target.name, profile_dir)

            if mode == "cdp":
                desired_fp = target._resolve_launch_spec(viewport=viewport)
                reuse = (
                    target._is_process_alive()
                    and target._active_profile_dir == profile_dir
                    and target._active_launch_fingerprint == desired_fp
                    and (await target._probe_cdp_ready(target.cdp_url)) is not None
                )
                if reuse:
                    logger.info(
                        "Hot-reusing shared Chromium [%s] for %s/%s (%s)",
                        target.name,
                        game_id,
                        account_tag,
                        purpose,
                    )
                else:
                    if target._process is not None:
                        logger.info(
                            "Switching shared Chromium [%s] profile/settings: %s/%s -> %s/%s",
                            target.name,
                            target._active_game_id,
                            target._active_account_tag,
                            game_id,
                            account_tag,
                        )
                        await target.stop_process(reason="switch profile or settings")
                    await target.launch(game_id, account_tag, profile_dir, viewport=viewport)
            else:
                if target._process is not None:
                    await target.stop_process(reason="exclusive engine lease")

            expires_at = ""
            target._lease_expires_monotonic = 0.0
            if ttl_sec and ttl_sec > 0:
                target._lease_expires_monotonic = time.monotonic() + ttl_sec
                expires_at = (datetime.now(timezone.utc) + timedelta(seconds=ttl_sec)).isoformat(timespec="seconds")

            lease = BrowserLease(
                lease_id=uuid.uuid4().hex[:12],
                game_id=game_id,
                account_tag=account_tag,
                purpose=purpose,
                profile_dir=str(profile_dir),
                cdp_url=target.cdp_url if mode == "cdp" else "",
                mode=mode,
                pool=target.name,
                expires_at=expires_at,
            )
            target._lease = lease
            target._last_activity_at = time.monotonic()
            logger.info(
                "Acquired browser lease %s [%s] (%s/%s, mode=%s, purpose=%s)",
                lease.lease_id,
                target.name,
                game_id,
                account_tag,
                mode,
                purpose,
            )
            return lease

    async def release_lease(
        self,
        lease_id: str,
        *,
        stop_browser: bool | None = None,
        pool: str | None = None,
    ) -> bool:
        """Release an active browser lease from the given pool (or whichever pool holds lease_id).

        When ``stop_browser`` is ``None`` (default), releasing either a ``task`` or ``login`` pool
        lease immediately tears down its shared Chromium process so no WebRTC stream, SwiftShader
        GPU memory, or stale tabs can linger. Callers may pass ``stop_browser=False`` explicitly to
        keep the browser warm until idle timeout or profile switch.
        """
        released: BrowserLease | None = None
        async with self._lock:
            candidates = [self.get_pool(pool)] if pool else list(self._pools.values())
            for p in candidates:
                if p._lease is not None and (not lease_id or p._lease.lease_id == lease_id):
                    released = p._lease
                    p._lease = None
                    p._lease_expires_monotonic = 0.0
                    p._last_activity_at = time.monotonic()
                    logger.info(
                        "Released browser lease %s [%s] (%s/%s)",
                        released.lease_id,
                        p.name,
                        released.game_id,
                        released.account_tag,
                    )
                    should_stop = True if stop_browser is None else bool(stop_browser)
                    if should_stop and p._process is not None:
                        await p.stop_process(
                            reason=f"{p.name} lease released" if stop_browser is None else "release_lease stop_browser"
                        )
                    break
        if released is not None:
            await self._notify_lease_released(released)
            return True
        return False

    def get_active_lease(self, pool: str = "task") -> BrowserLease | None:
        return self.get_pool(pool)._lease

    async def get_status(self) -> dict[str, Any]:
        task_st = await self._pools["task"].get_status()
        login_st = await self._pools["login"].get_status()
        return {
            **task_st,
            "login_cdp_url": login_st["cdp_url"],
            "login_cdp_port": login_st["cdp_port"],
            "pools": {
                "task": task_st,
                "login": login_st,
            },
        }

    @staticmethod
    def _select_screenshot_target(targets: list[dict[str, Any]]) -> dict[str, Any] | None:
        pages = [
            t
            for t in targets
            if isinstance(t, dict) and t.get("type") == "page" and t.get("webSocketDebuggerUrl")
        ]
        if not pages:
            return None
        for t in pages:
            url = str(t.get("url") or "").strip().lower()
            if url and url != "about:blank" and not url.startswith(("chrome://", "devtools://", "chrome-extension://")):
                return t
        return pages[0]

    async def capture_screenshot(
        self,
        *,
        fmt: str = "jpeg",
        quality: int = 75,
        pool: str = "task",
    ) -> tuple[bytes, str]:
        """Capture current page screenshot directly via CDP WebSocket for the given pool."""
        target = self.get_pool(pool)
        async with self._lock:
            if not target._is_process_alive():
                raise BrowserHubError(f"共享无头浏览器 [{target.name}] 未运行")
            cdp_url = target.cdp_url
            try:
                async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
                    resp = await client.get(f"{cdp_url}/json/list")
                    resp.raise_for_status()
                    targets = resp.json()
            except Exception as err:
                raise BrowserHubError(f"无法获取共享浏览器 [{target.name}] 页面列表: {err}") from err

            page_target = self._select_screenshot_target(targets if isinstance(targets, list) else [])
            if not page_target:
                raise BrowserHubError(f"共享浏览器 [{target.name}] 当前没有可截图的页面标签")

            import websockets

            ws_url = page_target["webSocketDebuggerUrl"]
            img_fmt = "png" if fmt.lower() == "png" else "jpeg"
            params: dict[str, Any] = {"format": img_fmt}
            if img_fmt == "jpeg":
                params["quality"] = max(10, min(100, int(quality)))

            try:
                async with websockets.connect(ws_url, max_size=20 * 1024 * 1024) as ws:
                    await ws.send(json.dumps({"id": 1, "method": "Page.captureScreenshot", "params": params}))
                    deadline = time.monotonic() + 8.0
                    while time.monotonic() < deadline:
                        raw = await asyncio.wait_for(ws.recv(), timeout=max(0.5, deadline - time.monotonic()))
                        msg = json.loads(raw)
                        if msg.get("id") == 1:
                            if "error" in msg:
                                raise BrowserHubError(f"CDP 截图失败: {msg['error']}")
                            b64 = (msg.get("result") or {}).get("data", "")
                            if not b64:
                                raise BrowserHubError("CDP 截图返回空数据")
                            return base64.b64decode(b64), f"image/{img_fmt}"
            except BrowserHubError:
                raise
            except Exception as err:
                raise BrowserHubError(f"CDP 截图连接异常: {err}") from err
            raise BrowserHubError("CDP 截图超时")

    def list_profiles(self) -> list[dict[str, Any]]:
        """List persisted per-(game_id, account_tag) Chromium profile directories."""
        root = self.config.browser_profiles_dir
        if not root.is_dir():
            return []
        profiles: list[dict[str, Any]] = []
        for game_dir in sorted(root.iterdir()):
            if not game_dir.is_dir():
                continue
            for acc_dir in sorted(game_dir.iterdir()):
                if not acc_dir.is_dir():
                    continue
                size_bytes = sum(p.stat().st_size for p in acc_dir.rglob("*") if p.is_file())
                active_pool = ""
                for pname, p in self._pools.items():
                    if p._active_profile_dir == acc_dir and p._is_process_alive():
                        active_pool = pname
                        break
                profiles.append(
                    {
                        "game_id": game_dir.name,
                        "account_tag": acc_dir.name,
                        "path": str(acc_dir),
                        "size_mb": round(size_bytes / (1024 * 1024), 2),
                        "active": bool(active_pool),
                        "active_pool": active_pool,
                    }
                )
        return profiles

    async def delete_profile(self, game_id: str, account_tag: str) -> bool:
        profile_dir = self.config.browser_profile_dir(game_id, account_tag)
        async with self._lock:
            for p in self._pools.values():
                if p._lease is not None and Path(p._lease.profile_dir) == profile_dir:
                    raise BrowserBusyError(f"该账号 Profile 正在被 [{p.name}] 浏览器池占用，无法删除")
            for p in self._pools.values():
                if p._process is not None and p._active_profile_dir == profile_dir:
                    await p.stop_process(reason="delete profile")
            if not profile_dir.exists():
                return False
            shutil.rmtree(profile_dir)
            return True
