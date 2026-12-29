"""Starlette ASGI HTTP server, unified auth, OpenAPI spec, SSE streams, and SPA hosting."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import platform
import secrets
import shutil
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import psutil
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket

from cloudgame_manager import __version__
from cloudgame_manager.browser_hub import BrowserBusyError, BrowserHub, BrowserHubError
from cloudgame_manager.catalog import GameCatalog
from cloudgame_manager.config import ManagerConfig, detect_browser_path, validate_hhmm
from cloudgame_manager.installer import GameInstaller, InstallerError
from cloudgame_manager.logging_setup import LogManager
from cloudgame_manager.models import utc_now_iso, validate_transport_mode
from cloudgame_manager.native_hub import NativeHubBusyError, NativeHubError, NativeStreamHub
from cloudgame_manager.process_manager import ProcessManager, ProcessManagerError
from cloudgame_manager.proxy import GameProxy
from cloudgame_manager.queue_manager import QueueError, TaskQueueManager
from cloudgame_manager.self_updater import SelfUpdateBusyError, SelfUpdateError, SelfUpdater
from cloudgame_manager.storage import InstanceStore, QueueHistoryStore, SettingsStore

logger = logging.getLogger("cloudgame_manager.server")

STATIC_DIR = Path(__file__).resolve().parent / "static"


def envelope(success: bool, message: str = "ok", data: Any = None, *, code: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {"success": bool(success), "message": message, "data": data}
    if code:
        out["code"] = code
    return out


class ManagerRuntime:
    """Top-level dependency container for CloudGameManager."""

    def __init__(
        self,
        config: ManagerConfig | None = None,
        *,
        catalog: GameCatalog | None = None,
        cdp_probe=None,
        native_health_probe=None,
    ):
        self.config = config or ManagerConfig.from_env()
        self.config.ensure_dirs()
        self.log_manager = LogManager(self.config)
        self.log_manager.setup()

        self.settings_store = SettingsStore(self.config)
        self.instance_store = InstanceStore(self.config)
        self.history_store = QueueHistoryStore(self.config)
        self.catalog = catalog or GameCatalog()

        self.browser_hub = BrowserHub(
            self.config,
            self.settings_store,
            self.log_manager,
            cdp_probe=cdp_probe,
        )
        self.native_hub = NativeStreamHub(
            self.config,
            self.settings_store,
            self.log_manager,
            health_probe=native_health_probe,
        )
        self.process_manager = ProcessManager(
            self.config,
            self.catalog,
            self.settings_store,
            self.instance_store,
            self.browser_hub,
            self.log_manager,
            native_hub=self.native_hub,
        )
        self.installer = GameInstaller(
            self.config,
            self.catalog,
            self.settings_store,
            self.instance_store,
            self.log_manager,
            stop_game_callback=self.process_manager.stop,
            is_running_callback=self.process_manager.is_running,
            start_game_callback=self.process_manager.start,
        )
        self.queue_manager = TaskQueueManager(
            self.catalog,
            self.settings_store,
            self.instance_store,
            self.history_store,
            self.process_manager,
            self.browser_hub,
            native_hub=self.native_hub,
        )
        self.proxy = GameProxy(
            self.catalog,
            self.settings_store,
            self.instance_store,
            self.process_manager,
            browser_hub=self.browser_hub,
        )
        self.restart_requested: bool = False
        self._uvicorn_server: Any = None
        self.self_updater = SelfUpdater(
            self.config,
            self.settings_store,
            self.log_manager,
            is_busy_callback=self.is_busy_for_maintenance,
            request_restart_callback=self.request_restart,
        )
        self.browser_hub.set_lease_interrupted_callback(self._on_browser_lease_interrupted)
        self.native_hub.set_lease_interrupted_callback(self._on_native_lease_interrupted)
        self.process_manager.set_game_busy_callback(self._is_game_busy_for_idle_stop)

    def _is_game_busy_for_idle_stop(self, game_id: str) -> bool:
        """Return True if *game_id* has any running/queued task, active lease, or installer job."""
        snap = self.queue_manager.get_snapshot(history_limit=0)
        for key in ("current", "login_current"):
            item = snap.get(key)
            if isinstance(item, dict) and item.get("game_id") == game_id:
                return True
        for key in ("waiting", "login_waiting"):
            for item in snap.get(key) or ():
                if isinstance(item, dict) and item.get("game_id") == game_id:
                    return True
        if self.installer.get_active_job_for_game(game_id) is not None:
            return True
        for pool in ("task", "login"):
            lease = self.browser_hub.get_active_lease(pool=pool)
            if lease is not None and lease.game_id == game_id:
                return True
        native_lease = self.native_hub.get_active_lease()
        if native_lease is not None and native_lease.game_id == game_id:
            return True
        return False

    def attach_uvicorn_server(self, server: Any) -> None:
        self._uvicorn_server = server

    def is_busy_for_maintenance(self) -> tuple[bool, str]:
        snap = self.queue_manager.get_snapshot(history_limit=0)
        cur = snap.get("current")
        if cur is not None:
            return True, f"任务队列正在执行 {cur.get('game_id')}/{cur.get('kind')} ({cur.get('task_id')})"
        login_cur = snap.get("login_current")
        if login_cur is not None:
            return True, f"登录队列正在执行 {login_cur.get('game_id')}/login_session ({login_cur.get('task_id')})"
        for gid in self.catalog.list_ids():
            active = self.installer.get_active_job_for_game(gid)
            if active is not None:
                return True, f"游戏 {gid} 正在执行 {active.action} 任务 ({active.job_id})"
        return False, ""

    def request_restart(self) -> None:
        """Signal uvicorn to exit gracefully so main.py / docker-entrypoint restarts with EXIT_RESTART=42."""
        self.restart_requested = True
        logger.warning("Graceful restart requested for CloudGameManager")
        if self._uvicorn_server is not None:
            self._uvicorn_server.should_exit = True
        else:
            logger.info("No uvicorn server attached (test/ASGI mode); restart_requested flag recorded")

    async def _on_browser_lease_interrupted(self, lease, reason: str) -> None:
        logger.warning(
            "Browser lease %s [%s] (%s/%s) interrupted (%s); notifying TaskQueueManager",
            lease.lease_id,
            lease.pool,
            lease.game_id,
            lease.account_tag,
            reason,
        )
        await self.queue_manager.stop_current(reason=reason, pool=lease.pool or "task")

    async def _on_native_lease_interrupted(self, lease, reason: str) -> None:
        logger.warning(
            "Native sidecar lease %s (%s/%s) interrupted (%s); notifying TaskQueueManager",
            lease.lease_id,
            lease.game_id,
            lease.account_tag,
            reason,
        )
        await self.queue_manager.stop_current(reason=reason, pool="task")

    async def startup(self) -> None:
        logger.info(
            "CloudGameManager v%s starting (docker=%s, overlay=%s, data_dir=%s)",
            __version__,
            self.config.running_in_docker,
            self.self_updater.running_from_overlay,
            self.config.data_dir,
        )
        self.browser_hub.start_background_monitor()
        self.native_hub.start_background_monitor()
        self.process_manager.start_background_monitor()
        self.queue_manager.start()
        self.self_updater.start_scheduler()
        self.log_manager.start_background_cleanup(lambda: self.settings_store.get().log_retention_days)
        await self.process_manager.start_auto_start_games()

    async def shutdown(self) -> None:
        logger.info("CloudGameManager shutting down...")
        await self.log_manager.stop_background_cleanup()
        await self.self_updater.stop_scheduler()
        await self.queue_manager.shutdown()
        await self.process_manager.shutdown_all()
        await self.native_hub.shutdown()
        await self.browser_hub.shutdown()
        self.log_manager.shutdown()

    def build_game_view(self, game_id: str) -> dict[str, Any]:
        adapter = self.catalog.get(game_id)
        if adapter is None:
            raise KeyError(game_id)
        inst = self.instance_store.get(game_id)
        proc = self.process_manager.get_status(game_id)
        active_job = self.installer.get_active_job_for_game(game_id)
        return {
            "spec": adapter.spec.to_dict(),
            "installed": bool(inst and inst.installed),
            "instance": inst.to_dict(mask_secret=True) if inst else None,
            "process": proc,
            "active_job": active_job.to_dict() if active_job else None,
            "gateway_prefix": f"/api/games/{game_id}",
            "webui_proxy_url": f"/ui/{game_id}/" if adapter.spec.supports_webui_proxy else "",
        }

    def get_system_info(self) -> dict[str, Any]:
        vm = psutil.virtual_memory()
        disk = psutil.disk_usage(str(self.config.data_dir))
        settings = self.settings_store.get()
        return {
            "version": __version__,
            "running_in_docker": self.config.running_in_docker,
            "platform": platform.platform(),
            "python_version": sys.version.split()[0],
            "data_dir": str(self.config.data_dir),
            "auth_required": bool(self.config.access_token),
            "tools": {
                "git": shutil.which("git") or "",
                "git_lfs": shutil.which("git-lfs") or "",
                "uv": shutil.which("uv") or "",
                "browser": settings.browser_path or self.config.browser_path or detect_browser_path(),
                "chromedriver": shutil.which("chromedriver") or "",
                "dotnet": shutil.which("dotnet") or "",
                "cgm_webrtc": self.native_hub.resolve_binary(),
            },
            "resources": {
                "cpu_percent": psutil.cpu_percent(interval=None),
                "cpu_count": psutil.cpu_count(logical=True) or 1,
                "memory_total_mb": round(vm.total / (1024 * 1024), 1),
                "memory_used_mb": round(vm.used / (1024 * 1024), 1),
                "memory_percent": vm.percent,
                "disk_total_gb": round(disk.total / (1024**3), 2),
                "disk_free_gb": round(disk.free / (1024**3), 2),
                "disk_percent": disk.percent,
            },
            "installed_count": len([r for r in self.instance_store.list_all() if r.installed]),
            "running_count": len([r for r in self.instance_store.list_all() if self.process_manager.is_running(r.game_id)]),
            "ts": utc_now_iso(),
        }


def build_openapi_spec() -> dict[str, Any]:
    """Build complete OpenAPI 3.0.3 schema covering all CloudGameManager HTTP endpoints."""
    sec = [{"BearerAuth": []}, {"HeaderToken": []}, {"QueryToken": []}]
    env_ref = {"$ref": "#/components/schemas/ApiEnvelope"}

    def _op(
        tag: str,
        summary: str,
        *,
        auth: bool = True,
        params: list[dict[str, Any]] | None = None,
        body_props: dict[str, Any] | None = None,
        body_required: list[str] | None = None,
        status: str = "200",
        content_type: str = "application/json",
    ) -> dict[str, Any]:
        op: dict[str, Any] = {
            "tags": [tag],
            "summary": summary,
            "responses": {
                status: {
                    "description": "Success",
                    "content": (
                        {content_type: {"schema": env_ref}}
                        if content_type == "application/json"
                        else {content_type: {"schema": {"type": "string"}}}
                    ),
                }
            },
        }
        if auth:
            op["security"] = sec
        if params:
            op["parameters"] = params
        if body_props is not None:
            schema: dict[str, Any] = {"type": "object", "properties": body_props}
            if body_required:
                schema["required"] = body_required
            op["requestBody"] = {"content": {"application/json": {"schema": schema}}}
        return op

    def _path_param(name: str, desc: str) -> dict[str, Any]:
        return {"name": name, "in": "path", "required": True, "description": desc, "schema": {"type": "string"}}

    def _query_param(name: str, desc: str, typ: str = "string") -> dict[str, Any]:
        return {"name": name, "in": "query", "required": False, "description": desc, "schema": {"type": typ}}

    return {
        "openapi": "3.0.3",
        "info": {
            "title": "CloudGameManager API",
            "version": __version__,
            "description": (
                "云游戏自动化后端统一管理器 API：覆盖游戏目录安装/更新/配置/进程管理、"
                "共享无头浏览器中心（BrowserHub）、原生协议流媒体中心（NativeStreamHub）、"
                "双串行全局队列（TaskQueueManager）、实时与落盘日志中心、全局系统设置与自更新、"
                "以及统一 HTTP/WebSocket/UI 转发网关。"
            ),
        },
        "components": {
            "securitySchemes": {
                "BearerAuth": {"type": "http", "scheme": "bearer"},
                "HeaderToken": {"type": "apiKey", "in": "header", "name": "X-Access-Token"},
                "QueryToken": {"type": "apiKey", "in": "query", "name": "token"},
            },
            "schemas": {
                "ApiEnvelope": {
                    "type": "object",
                    "properties": {
                        "success": {"type": "boolean"},
                        "message": {"type": "string"},
                        "data": {},
                        "code": {"type": "string"},
                    },
                    "required": ["success", "message"],
                }
            },
        },
        "paths": {
            "/api/health": {"get": _op("Health & Auth", "免鉴权健康检查（版本与容器状态）", auth=False)},
            "/openapi.json": {"get": _op("Health & Auth", "获取 OpenAPI 3.0.3 规范 JSON", auth=False)},
            "/api/docs": {"get": _op("Health & Auth", "内置交互式 API 文档页面（HTML）", auth=False, content_type="text/html")},
            "/api/auth": {"post": _op("Health & Auth", "校验访问令牌", auth=False, body_props={"token": {"type": "string"}})},
            "/api/manager/system-info": {"get": _op("Manager & Settings", "宿主机/容器资源、工具链检测与已安装/运行中游戏计数")},
            "/api/manager/settings": {
                "get": _op("Manager & Settings", "读取全局系统设置（镜像、代理、浏览器池、原生侧车、队列、日志保留与自更新策略）"),
                "put": _op("Manager & Settings", "更新全局系统设置", body_props={
                    "pypi_index_url": {"type": "string"},
                    "git_mirror_prefix": {"type": "string"},
                    "http_proxy": {"type": "string"},
                    "https_proxy": {"type": "string"},
                    "browser_path": {"type": "string"},
                    "browser_headless": {"type": "boolean"},
                    "browser_mute_audio": {"type": "boolean"},
                    "browser_cdp_port": {"type": "integer"},
                    "login_browser_cdp_port": {"type": "integer"},
                    "native_sidecar_port": {"type": "integer"},
                    "native_sidecar_idle_timeout_minutes": {"type": "integer"},
                    "game_idle_timeout_minutes": {"type": "integer"},
                    "browser_idle_timeout_sec": {"type": "integer"},
                    "browser_window_width": {"type": "integer"},
                    "browser_window_height": {"type": "integer"},
                    "default_task_timeout_sec": {"type": "integer"},
                    "default_login_ttl_sec": {"type": "integer"},
                    "log_retention_days": {"type": "integer"},
                    "auto_wake_on_proxy": {"type": "boolean"},
                    "self_update_repo_url": {"type": "string"},
                    "self_update_branch": {"type": "string"},
                    "self_update_auto_check": {"type": "boolean"},
                    "self_update_check_time": {"type": "string"},
                    "self_update_auto_apply": {"type": "boolean"},
                    "self_update_webui_url": {"type": "string"},
                }),
            },
            "/api/manager/update/status": {"get": _op("Self-Update", "获取 CloudGameManager 版本与自更新状态")},
            "/api/manager/update/check": {"post": _op("Self-Update", "检查 CloudGameManager 远程仓库更新", body_props={})},
            "/api/manager/update/apply": {
                "post": _op("Self-Update", "异步应用 CloudGameManager 自更新（含 WebUI）", status="202", body_props={
                    "restart": {"type": "boolean"},
                    "force": {"type": "boolean"},
                    "update_webui": {"type": "boolean"},
                })
            },
            "/api/manager/update/rollback": {
                "post": _op("Self-Update", "回滚 CloudGameManager 自更新层或提交并重启", body_props={
                    "restart": {"type": "boolean"},
                    "force": {"type": "boolean"},
                })
            },
            "/api/manager/restart": {
                "post": _op("Self-Update", "优雅重启 CloudGameManager 服务", body_props={"force": {"type": "boolean"}})
            },
            "/api/manager/catalog": {"get": _op("Games & Lifecycle", "列出所有支持的云游戏目录、安装状态与运行信息")},
            "/api/manager/games": {"get": _op("Games & Lifecycle", "列出已安装的云游戏实例")},
            "/api/manager/games/{game_id}": {
                "get": _op("Games & Lifecycle", "获取单个游戏详情", params=[_path_param("game_id", "游戏 ID，如 okww/m7a/okef/oknte/bgi/zzz")]),
                "delete": _op(
                    "Games & Lifecycle",
                    "异步卸载已安装游戏",
                    status="202",
                    params=[
                        _path_param("game_id", "游戏 ID"),
                        _query_param("keep_data", "是否保留 configs/logs/Browser Profile（默认 true）", "boolean"),
                    ],
                ),
            },
            "/api/manager/games/{game_id}/install": {
                "post": _op("Games & Lifecycle", "异步安装云游戏", status="202", params=[_path_param("game_id", "游戏 ID")], body_props={
                    "install_mode": {"type": "string", "enum": ["git", "local"]},
                    "repo_url": {"type": "string"},
                    "branch": {"type": "string"},
                    "local_source_path": {"type": "string"},
                    "port": {"type": "integer"},
                    "browser_mode": {"type": "string", "enum": ["cdp", "exclusive"]},
                    "transport_mode": {"type": "string", "enum": ["browser", "native"]},
                    "auto_start": {"type": "boolean"},
                    "auto_restart": {"type": "boolean"},
                    "auto_wake": {"type": "boolean"},
                    "skip_deps": {"type": "boolean"},
                    "reinstall": {"type": "boolean"},
                })
            },
            "/api/manager/games/{game_id}/reinstall": {
                "post": _op("Games & Lifecycle", "异步强制重新安装云游戏", status="202", params=[_path_param("game_id", "游戏 ID")], body_props={
                    "branch": {"type": "string"},
                    "transport_mode": {"type": "string", "enum": ["browser", "native"]},
                    "skip_deps": {"type": "boolean"},
                })
            },
            "/api/manager/games/{game_id}/check-update": {
                "get": _op("Games & Lifecycle", "检查已安装游戏的远程 Git 更新（走 Manager 镜像/代理）", params=[_path_param("game_id", "游戏 ID")]),
                "post": _op("Games & Lifecycle", "检查已安装游戏的远程 Git 更新（走 Manager 镜像/代理）", params=[_path_param("game_id", "游戏 ID")]),
            },
            "/api/manager/games/{game_id}/update": {
                "post": _op("Games & Lifecycle", "异步更新已安装游戏", status="202", params=[_path_param("game_id", "游戏 ID")], body_props={
                    "skip_deps": {"type": "boolean"},
                })
            },
            "/api/manager/games/{game_id}/start": {"post": _op("Games & Lifecycle", "启动游戏子服务进程", params=[_path_param("game_id", "游戏 ID")])},
            "/api/manager/games/{game_id}/stop": {"post": _op("Games & Lifecycle", "停止游戏子服务进程", params=[_path_param("game_id", "游戏 ID")])},
            "/api/manager/games/{game_id}/restart": {"post": _op("Games & Lifecycle", "重启游戏子服务进程", params=[_path_param("game_id", "游戏 ID")])},
            "/api/manager/games/{game_id}/config": {
                "get": _op("Games & Lifecycle", "读取游戏实例配置（端口、分支、传输模式、自启、环境变量等）", params=[_path_param("game_id", "游戏 ID")]),
                "put": _op("Games & Lifecycle", "更新游戏实例配置", params=[_path_param("game_id", "游戏 ID")], body_props={
                    "port": {"type": "integer"},
                    "repo_url": {"type": "string"},
                    "branch": {"type": "string"},
                    "browser_mode": {"type": "string", "enum": ["cdp", "exclusive"]},
                    "transport_mode": {"type": "string", "enum": ["browser", "native"]},
                    "auto_start": {"type": "boolean"},
                    "auto_restart": {"type": "boolean"},
                    "auto_wake": {"type": "boolean"},
                    "extra_env": {"type": "object"},
                }),
            },
            "/api/manager/jobs": {"get": _op("Jobs", "列出安装/更新/卸载/自更新作业历史", params=[_query_param("limit", "返回条数上限", "integer")])},
            "/api/manager/jobs/{job_id}": {"get": _op("Jobs", "查询单个作业状态与进度", params=[_path_param("job_id", "作业 ID")])},
            "/api/manager/jobs/{job_id}/logs": {"get": _op("Jobs", "拉取作业日志列表", params=[_path_param("job_id", "作业 ID"), _query_param("limit", "条数上限", "integer")])},
            "/api/manager/jobs/{job_id}/logs/stream": {"get": _op("Jobs", "SSE 实时订阅作业日志流", params=[_path_param("job_id", "作业 ID")], content_type="text/event-stream")},
            "/api/browser/status": {"get": _op("BrowserHub", "查看双共享浏览器池（task / login）状态、CDP 端点、内存与租约")},
            "/api/browser/start": {"post": _op("BrowserHub", "手动启动共享无头浏览器池", body_props={"pool": {"type": "string", "enum": ["task", "login", "all"]}, "game_id": {"type": "string"}, "account_tag": {"type": "string"}})},
            "/api/browser/stop": {"post": _op("BrowserHub", "停止/强停共享无头浏览器池", body_props={"pool": {"type": "string", "enum": ["task", "login", "all"]}, "force": {"type": "boolean"}})},
            "/api/browser/restart": {"post": _op("BrowserHub", "重启共享无头浏览器池", body_props={"pool": {"type": "string", "enum": ["task", "login", "all"]}, "force": {"type": "boolean"}})},
            "/api/browser/screenshot": {"get": _op("BrowserHub", "抓取共享浏览器当前画面（PNG）", params=[_query_param("pool", "task 或 login")], content_type="image/png")},
            "/api/browser/profiles": {"get": _op("BrowserHub", "列出所有按 (game_id, account_tag) 隔离的浏览器 Profile")},
            "/api/browser/profiles/{game_id}/{account_tag}": {
                "delete": _op("BrowserHub", "删除指定游戏账号的持久化浏览器 Profile", params=[
                    _path_param("game_id", "游戏 ID"),
                    _path_param("account_tag", "账号标识"),
                ])
            },
            "/api/native/status": {"get": _op("NativeStreamHub", "查看 cgm-webrtc 原生协议侧车状态、可用性、内存与租约")},
            "/api/native/start": {"post": _op("NativeStreamHub", "手动启动 cgm-webrtc 原生流媒体侧车", body_props={})},
            "/api/native/stop": {"post": _op("NativeStreamHub", "停止/强停 cgm-webrtc 原生流媒体侧车", body_props={"force": {"type": "boolean"}})},
            "/api/native/restart": {"post": _op("NativeStreamHub", "重启 cgm-webrtc 原生流媒体侧车", body_props={"force": {"type": "boolean"}})},
            "/api/queue": {"get": _op("Queue", "获取任务队列与登录队列实时快照及历史记录", params=[_query_param("history_limit", "历史记录条数", "integer")])},
            "/api/queue/tasks": {
                "post": _op("Queue", "提交任务或登录会话到全局队列", status="202", body_props={
                    "game_id": {"type": "string"},
                    "kind": {"type": "string", "enum": ["run_tasks", "single_task", "login_session", "custom"]},
                    "account_tag": {"type": "string"},
                    "payload": {"type": "object"},
                    "source": {"type": "string"},
                    "priority": {"type": "integer"},
                    "timeout_sec": {"type": "integer"},
                }, body_required=["game_id"])
            },
            "/api/queue/tasks/{task_id}": {"get": _op("Queue", "查询单个队列任务详情", params=[_path_param("task_id", "任务 ID")])},
            "/api/queue/tasks/{task_id}/cancel": {"post": _op("Queue", "取消等待中或中止运行中的队列任务", params=[_path_param("task_id", "任务 ID")], body_props={"reason": {"type": "string"}})},
            "/api/queue/tasks/{task_id}/complete": {"post": _op("Queue", "标记登录会话已完成并释放登录租约", params=[_path_param("task_id", "任务 ID")], body_props={"result": {"type": "object"}})},
            "/api/queue/stop-current": {"post": _op("Queue", "强停当前运行中的任务或登录会话", body_props={"pool": {"type": "string", "enum": ["task", "login", "all"]}, "reason": {"type": "string"}})},
            "/api/queue/clear": {"post": _op("Queue", "清空等待中的任务队列或登录队列", body_props={"pool": {"type": "string", "enum": ["task", "login", "all"]}})},
            "/api/queue/events/stream": {"get": _op("Queue", "SSE 实时订阅队列状态变更事件", content_type="text/event-stream")},
            "/api/logs/channels": {"get": _op("Logs", "列出可用日志通道（manager/browser/native/queue/game:<id>/job:<id>）")},
            "/api/logs/files": {"get": _op("Logs", "列出磁盘落盘的轮转日志文件")},
            "/api/logs/cleanup": {"post": _op("Logs", "立即清理过期日志文件", body_props={"retention_days": {"type": "integer"}})},
            "/api/logs/files/{file_path}": {"get": _op("Logs", "下载指定落盘日志文件", params=[_path_param("file_path", "相对路径")], content_type="text/plain")},
            "/api/logs/{channel}": {"get": _op("Logs", "拉取指定通道最近日志", params=[
                _path_param("channel", "通道名，如 manager/browser/native/queue/game:okww"),
                _query_param("limit", "条数上限（1~5000）", "integer"),
                _query_param("level", "日志级别过滤"),
                _query_param("keyword", "关键字过滤"),
            ])},
            "/api/logs/{channel}/stream": {"get": _op("Logs", "SSE 实时订阅指定通道日志流", params=[_path_param("channel", "通道名")], content_type="text/event-stream")},
            "/api/gateway/games": {"get": _op("Gateway & Proxy", "统一游戏发现清单（供 CloudGameUID 等客户端自动发现）")},
            "/api/games/{game_id}/{subpath}": {
                "get": _op("Gateway & Proxy", "透明代理子游戏任意 HTTP/SSE/二进制/WebSocket 接口（支持 ALL HTTP 方法及 WebSocket）", params=[
                    _path_param("game_id", "游戏 ID"),
                    _path_param("subpath", "子游戏接口路径"),
                ]),
                "post": _op("Gateway & Proxy", "透明转发 POST 请求到子游戏后端", params=[
                    _path_param("game_id", "游戏 ID"),
                    _path_param("subpath", "子游戏接口路径"),
                ]),
                "put": _op("Gateway & Proxy", "透明转发 PUT 请求到子游戏后端", params=[
                    _path_param("game_id", "游戏 ID"),
                    _path_param("subpath", "子游戏接口路径"),
                ]),
                "delete": _op("Gateway & Proxy", "透明转发 DELETE 请求到子游戏后端", params=[
                    _path_param("game_id", "游戏 ID"),
                    _path_param("subpath", "子游戏接口路径"),
                ]),
            },
            "/ui/{game_id}/": {"get": _op("Gateway & Proxy", "反代访问子游戏原生 Web 控制台", params=[_path_param("game_id", "游戏 ID")], content_type="text/html")},
        },
    }


def _render_api_docs_html() -> str:
    return """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width,initial-scale=1.0" />
<title>CloudGameManager API 文档</title>
<style>
  :root{--bg:#0b1120;--panel:#111827;--card:#1e293b;--border:#334155;--text:#e2e8f0;--muted:#94a3b8;--accent:#38bdf8;--ok:#34d399;--warn:#fbbf24;--err:#fb7185;}
  *{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--text);font:14px/1.6 system-ui,-apple-system,sans-serif}
  header{position:sticky;top:0;z-index:10;background:rgba(11,17,32,.92);backdrop-filter:blur(10px);border-bottom:1px solid var(--border);padding:14px 24px;display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between}
  h1{margin:0;font-size:18px;display:flex;align-items:center;gap:10px}
  .badge{font-size:11px;padding:2px 8px;border-radius:999px;background:rgba(56,189,248,.16);color:var(--accent);font-family:monospace}
  .controls{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
  input{background:var(--panel);border:1px solid var(--border);color:var(--text);padding:6px 10px;border-radius:8px;font-size:12px;min-width:200px}
  a.btn,button.btn{background:var(--card);border:1px solid var(--border);color:var(--text);padding:6px 12px;border-radius:8px;font-size:12px;cursor:pointer;text-decoration:none}
  button.btn.primary{background:var(--accent);color:#0f172a;border-color:transparent;font-weight:600}
  main{max-width:1120px;margin:20px auto;padding:0 20px 60px}
  .desc{color:var(--muted);margin:0 0 18px;font-size:13px}
  .tag-group{margin-bottom:24px}
  .tag-title{font-size:14px;font-weight:700;color:var(--accent);margin:0 0 10px;padding-bottom:6px;border-bottom:1px solid var(--border)}
  .ep{background:var(--panel);border:1px solid var(--border);border-radius:10px;margin-bottom:8px;overflow:hidden}
  .ep-head{display:flex;align-items:center;gap:10px;padding:10px 14px;cursor:pointer;user-select:none}
  .ep-head:hover{background:rgba(255,255,255,.03)}
  .m{font-family:monospace;font-size:11px;font-weight:700;padding:2px 8px;border-radius:6px;min-width:56px;text-align:center}
  .m-GET{background:rgba(52,211,153,.16);color:var(--ok)}
  .m-POST{background:rgba(56,189,248,.16);color:var(--accent)}
  .m-PUT{background:rgba(251,191,36,.16);color:var(--warn)}
  .m-DELETE{background:rgba(251,113,133,.16);color:var(--err)}
  .path{font-family:monospace;font-size:13px;font-weight:600}
  .sum{color:var(--muted);font-size:12px;margin-left:auto}
  .ep-body{display:none;border-top:1px solid var(--border);padding:12px 14px;background:rgba(0,0,0,.22);font-size:12px}
  .ep.open .ep-body{display:block}
  pre{margin:8px 0 0;padding:10px;border-radius:8px;background:#060911;border:1px solid var(--border);overflow:auto;font-family:monospace;font-size:12px;color:#cbd5e1}
  .meta-row{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:8px}
  .kv{color:var(--muted)} .kv code{color:var(--text)}
</style>
</head>
<body>
<header>
  <h1>CloudGameManager API 文档 <span id="ver" class="badge">v-</span></h1>
  <div class="controls">
    <input id="filter" type="search" placeholder="搜索路径或说明..." />
    <input id="tok" type="password" placeholder="Bearer Token（可选，用于复制 curl）" />
    <a class="btn" href="/openapi.json" target="_blank">OpenAPI JSON</a>
    <a class="btn" href="/">返回控制台</a>
  </div>
</header>
<main>
  <p id="desc" class="desc">正在加载 OpenAPI 规范...</p>
  <div id="root"></div>
</main>
<script>
const tokEl = document.getElementById('tok');
try { tokEl.value = localStorage.getItem('cgm_token') || ''; } catch {}
let SPEC = null;
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function buildCurl(method, path, op){
  const origin = location.origin;
  const tok = tokEl.value.trim() || '<YOUR_TOKEN>';
  const auth = op.security ? ` -H "Authorization: Bearer ${tok}"` : '';
  const hasBody = Boolean(op.requestBody);
  const body = hasBody ? ` -H "Content-Type: application/json" -d '{}'` : '';
  return `curl -X ${method}${auth}${body} "${origin}${path}"`;
}
function render(){
  if (!SPEC) return;
  const q = document.getElementById('filter').value.trim().toLowerCase();
  const groups = {};
  for (const [path, methods] of Object.entries(SPEC.paths || {})){
    for (const [m, op] of Object.entries(methods)){
      const M = m.toUpperCase();
      const hay = `${M} ${path} ${op.summary||''} ${(op.tags||[]).join(' ')}`.toLowerCase();
      if (q && !hay.includes(q)) continue;
      const tag = (op.tags && op.tags[0]) || 'General';
      (groups[tag] ||= []).push({method: M, path, op});
    }
  }
  const root = document.getElementById('root');
  root.innerHTML = Object.entries(groups).map(([tag, items]) => `
    <section class="tag-group">
      <div class="tag-title">${esc(tag)} (${items.length})</div>
      ${items.map(it => {
        const params = (it.op.parameters||[]).map(p=>`<span class="kv"><code>${esc(p.name)}</code> (${esc(p.in)}): ${esc(p.description||'')}</span>`).join(' · ');
        const props = it.op.requestBody?.content?.['application/json']?.schema?.properties;
        const bodyInfo = props ? `<div class="kv">JSON Body 字段: <code>${esc(Object.keys(props).join(', '))}</code></div>` : '';
        return `<div class="ep">
          <div class="ep-head" onclick="this.parentElement.classList.toggle('open')">
            <span class="m m-${esc(it.method)}">${esc(it.method)}</span>
            <span class="path">${esc(it.path)}</span>
            <span class="sum">${esc(it.op.summary||'')}</span>
          </div>
          <div class="ep-body">
            <div class="meta-row"><span class="kv">鉴权: <code>${it.op.security ? 'Bearer / X-Access-Token / ?token=' : '免鉴权'}</code></span></div>
            ${params ? `<div class="meta-row">${params}</div>` : ''}
            ${bodyInfo}
            <pre>${esc(buildCurl(it.method, it.path, it.op))}</pre>
          </div>
        </div>`;
      }).join('')}
    </section>
  `).join('') || '<p class="desc">未匹配到接口。</p>';
}
document.getElementById('filter').addEventListener('input', render);
tokEl.addEventListener('input', render);
fetch('/openapi.json').then(r=>r.json()).then(spec=>{
  SPEC = spec;
  document.getElementById('ver').textContent = 'v' + (spec.info?.version || '');
  document.getElementById('desc').textContent = spec.info?.description || '';
  render();
});
</script>
</body>
</html>"""


def _extract_token(request: Request | WebSocket, body_token: str = "") -> str:
    auth = request.headers.get("authorization", "").strip()
    if auth:
        parts = auth.split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
        return auth
    x_tok = request.headers.get("x-access-token", "").strip()
    if x_tok:
        return x_tok
    q_tok = request.query_params.get("token", "").strip()
    if q_tok:
        return q_tok
    return body_token.strip()


def _ui_cookie_digest(access_token: str) -> str:
    return hmac.new(access_token.encode("utf-8"), b"cgm-ui-session-v1", hashlib.sha256).hexdigest()


def _parse_int_query(
    request: Request,
    name: str,
    default: int,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    raw = request.query_params.get(name)
    if raw is None or not raw.strip():
        val = default
    else:
        try:
            val = int(raw.strip())
        except ValueError as err:
            raise ValueError(f"查询参数 {name} 必须为整数") from err
    if min_val is not None and val < min_val:
        raise ValueError(f"查询参数 {name} 不能小于 {min_val}")
    if max_val is not None and val > max_val:
        raise ValueError(f"查询参数 {name} 不能大于 {max_val}")
    return val


async def _read_json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("JSON body must be an object")
    return data


def create_app(runtime: ManagerRuntime) -> Starlette:
    """Create the Starlette ASGI application."""

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        await runtime.startup()
        try:
            yield
        finally:
            await runtime.shutdown()

    def is_authorized(request: Request | WebSocket, body_token: str = "") -> bool:
        expected = runtime.config.access_token.strip()
        if not expected:
            return True
        candidate = _extract_token(request, body_token=body_token)
        if candidate and secrets.compare_digest(candidate, expected):
            return True
        path = request.url.path
        if path.startswith("/ui/") or path.startswith("/api/games/"):
            cookie_val = (request.cookies.get("cgm_ui_auth") or request.cookies.get("cgm_proxy_auth") or "").strip()
            if cookie_val and secrets.compare_digest(cookie_val, _ui_cookie_digest(expected)):
                return True
        return False

    def unauthorized() -> JSONResponse:
        return JSONResponse(
            envelope(False, "Unauthorized: invalid or missing access token", code="UNAUTHORIZED"),
            status_code=401,
        )

    # ── Unauthenticated & Auth endpoints ──

    async def health(_request: Request) -> Response:
        return JSONResponse(
            envelope(
                True,
                "healthy",
                {
                    "status": "ok",
                    "version": __version__,
                    "docker": runtime.config.running_in_docker,
                },
            )
        )

    async def openapi(_request: Request) -> Response:
        return JSONResponse(build_openapi_spec())

    async def api_docs(_request: Request) -> Response:
        return HTMLResponse(_render_api_docs_html())

    async def auth_check(request: Request) -> Response:
        try:
            body = await _read_json_body(request)
        except Exception:
            body = {}
        ok = is_authorized(request, body_token=str(body.get("token", "")))
        if not ok:
            return unauthorized()
        return JSONResponse(
            envelope(True, "authorized", {"auth_required": bool(runtime.config.access_token)})
        )

    # ── Manager system / catalog / games / jobs / settings ──

    async def system_info(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        info = runtime.get_system_info()
        info["browser"] = await runtime.browser_hub.get_status()
        info["native"] = await runtime.native_hub.status()
        q_snap = runtime.queue_manager.get_snapshot(history_limit=0)
        info["queue"] = {
            "running": q_snap["current"] is not None,
            "waiting_count": q_snap["waiting_count"],
            "login_running": q_snap["login_current"] is not None,
            "login_waiting_count": q_snap["login_waiting_count"],
        }
        return JSONResponse(envelope(True, "ok", info))

    async def list_catalog(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        items = [runtime.build_game_view(gid) for gid in runtime.catalog.list_ids()]
        return JSONResponse(envelope(True, "ok", items))

    async def list_games(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        items = [
            runtime.build_game_view(rec.game_id)
            for rec in runtime.instance_store.list_all()
            if rec.installed and runtime.catalog.get(rec.game_id) is not None
        ]
        return JSONResponse(envelope(True, "ok", items))

    async def get_game(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        game_id = request.path_params["game_id"]
        if runtime.catalog.get(game_id) is None:
            return JSONResponse(envelope(False, f"不支持的游戏项目: {game_id}", code="GAME_NOT_SUPPORTED"), status_code=404)
        return JSONResponse(envelope(True, "ok", runtime.build_game_view(game_id)))

    async def install_game(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        game_id = request.path_params["game_id"]
        reinstall = request.url.path.endswith("/reinstall")
        try:
            body = await _read_json_body(request)
            job = runtime.installer.start_install(
                game_id,
                install_mode=str(body.get("install_mode", "git")),
                repo_url=str(body.get("repo_url", "")),
                branch=str(body.get("branch", "")),
                local_source_path=str(body.get("local_source_path", "")),
                port=int(body["port"]) if body.get("port") else None,
                auto_start=bool(body.get("auto_start", False)),
                auto_restart=bool(body.get("auto_restart", False)),
                auto_wake=bool(body.get("auto_wake", True)),
                browser_mode=str(body.get("browser_mode", "cdp")),
                transport_mode=str(body["transport_mode"]) if body.get("transport_mode") else None,
                skip_deps=bool(body.get("skip_deps", False)),
                reinstall=reinstall,
            )
            return JSONResponse(envelope(True, f"已创建 {job.action} 任务", job.to_dict()), status_code=202)
        except (InstallerError, ValueError) as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    async def check_game_update(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        game_id = request.path_params["game_id"]
        try:
            data = await runtime.installer.check_game_update(game_id)
            return JSONResponse(envelope(True, str(data.get("message") or "ok"), data))
        except InstallerError as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    async def update_game(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        game_id = request.path_params["game_id"]
        try:
            body = await _read_json_body(request)
            job = runtime.installer.start_update(game_id, skip_deps=bool(body.get("skip_deps", False)))
            return JSONResponse(envelope(True, "已创建更新任务", job.to_dict()), status_code=202)
        except (InstallerError, ValueError) as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    async def uninstall_game(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        game_id = request.path_params["game_id"]
        keep_data = request.query_params.get("keep_data", "true").lower() not in ("0", "false", "no")
        try:
            job = runtime.installer.start_uninstall(game_id, keep_data=keep_data)
            return JSONResponse(envelope(True, "已创建卸载任务", job.to_dict()), status_code=202)
        except InstallerError as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    async def start_game(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        game_id = request.path_params["game_id"]
        try:
            st = await runtime.process_manager.start(game_id)
            return JSONResponse(envelope(True, f"{game_id} 已启动", st))
        except ProcessManagerError as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    async def stop_game(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        game_id = request.path_params["game_id"]
        st = await runtime.process_manager.stop(game_id)
        return JSONResponse(envelope(True, f"{game_id} 已停止", st))

    async def restart_game(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        game_id = request.path_params["game_id"]
        try:
            st = await runtime.process_manager.restart(game_id)
            return JSONResponse(envelope(True, f"{game_id} 已重启", st))
        except ProcessManagerError as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    async def game_config(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        game_id = request.path_params["game_id"]
        inst = runtime.instance_store.get(game_id)
        if inst is None:
            return JSONResponse(envelope(False, f"游戏 {game_id} 未安装"), status_code=404)
        if request.method == "GET":
            return JSONResponse(envelope(True, "ok", inst.to_dict(mask_secret=True)))
        try:
            body = await _read_json_body(request)
            prev_transport_mode = inst.transport_mode
            editable = {
                "port",
                "branch",
                "repo_url",
                "auto_start",
                "auto_restart",
                "auto_wake",
                "browser_mode",
                "transport_mode",
                "extra_env",
            }
            for key, val in body.items():
                if key in editable and val is not None:
                    if key == "port":
                        new_port = int(val)
                        cur_settings = runtime.settings_store.get()
                        reserved_ports = {
                            runtime.config.port,
                            cur_settings.browser_cdp_port,
                            cur_settings.login_browser_cdp_port,
                            cur_settings.native_sidecar_port,
                        }
                        runtime.instance_store.validate_port(
                            new_port,
                            exclude_game_id=game_id,
                            reserved_ports=reserved_ports,
                        )
                        inst.port = new_port
                    elif key == "transport_mode":
                        inst.transport_mode = validate_transport_mode(str(val))
                    elif key == "extra_env" and isinstance(val, dict):
                        inst.extra_env = {str(k): str(v) for k, v in val.items() if str(k).strip()}
                    else:
                        setattr(inst, key, val)
            inst.updated_at = utc_now_iso()
            saved = runtime.instance_store.upsert(inst)
            transport_changed = saved.transport_mode != prev_transport_mode
            msg = "已保存实例配置（重启该游戏后生效）"
            if transport_changed and runtime.process_manager.is_running(game_id):
                snap = runtime.queue_manager.get_snapshot(history_limit=0)
                active_on_game = (
                    (snap.get("current") or {}).get("game_id") == game_id
                    or (snap.get("login_current") or {}).get("game_id") == game_id
                )
                if active_on_game:
                    msg = "已保存实例配置（当前有任务执行中，任务结束后重启该游戏生效）"
                else:
                    try:
                        await runtime.process_manager.restart(game_id)
                        msg = "已保存实例配置并自动重启游戏后端使新传输模式生效"
                    except Exception as restart_err:
                        logger.warning(
                            "Failed to auto-restart %s after transport_mode change: %s",
                            game_id,
                            restart_err,
                        )
                        msg = "已保存实例配置（自动重启失败，请手动重启该游戏使新传输模式生效）"
            return JSONResponse(envelope(True, msg, saved.to_dict(mask_secret=True)))
        except ValueError as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    async def list_jobs(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        game_id = request.query_params.get("game_id", "")
        try:
            limit = _parse_int_query(request, "limit", 50, min_val=1, max_val=500)
        except ValueError as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)
        items = runtime.installer.list_jobs(game_id=game_id, limit=limit)
        if not game_id or game_id == "cloudgame-manager":
            items = sorted(
                [*items, *runtime.self_updater.list_jobs(limit=limit)],
                key=lambda j: j.get("started_at", ""),
                reverse=True,
            )[:limit]
        return JSONResponse(envelope(True, "ok", items))

    async def get_job(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        job_id = request.path_params["job_id"]
        job = runtime.installer.get_job(job_id) or runtime.self_updater.get_job(job_id)
        if job is None:
            return JSONResponse(envelope(False, f"任务不存在: {job_id}"), status_code=404)
        return JSONResponse(envelope(True, "ok", job.to_dict()))

    async def job_logs(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        job_id = request.path_params["job_id"]
        try:
            limit = _parse_int_query(request, "limit", 500, min_val=1, max_val=5000)
        except ValueError as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)
        entries = runtime.log_manager.recent(runtime.installer.job_channel(job_id), limit=limit)
        return JSONResponse(envelope(True, "ok", entries))

    async def job_logs_stream(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        job_id = request.path_params["job_id"]
        channel = runtime.installer.job_channel(job_id)
        return _make_log_sse_response(request, runtime.log_manager, channel)

    async def manager_settings(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        if request.method == "GET":
            return JSONResponse(envelope(True, "ok", runtime.settings_store.get().to_dict()))
        try:
            body = await _read_json_body(request)
            cur_settings = runtime.settings_store.get()
            next_task_cdp = (
                int(body["browser_cdp_port"])
                if body.get("browser_cdp_port") is not None
                else cur_settings.browser_cdp_port
            )
            next_login_cdp = (
                int(body["login_browser_cdp_port"])
                if body.get("login_browser_cdp_port") is not None
                else cur_settings.login_browser_cdp_port
            )
            next_native_port = (
                int(body["native_sidecar_port"])
                if body.get("native_sidecar_port") is not None
                else cur_settings.native_sidecar_port
            )
            if next_task_cdp == next_login_cdp:
                raise ValueError(f"任务浏览器 CDP 端口 ({next_task_cdp}) 不能与登录浏览器 CDP 端口相同")
            if next_native_port in (next_task_cdp, next_login_cdp):
                raise ValueError(f"原生协议侧车端口 ({next_native_port}) 不能与共享浏览器 CDP 端口相同")
            if body.get("browser_cdp_port") is not None:
                runtime.instance_store.validate_port(
                    next_task_cdp,
                    reserved_ports={runtime.config.port, next_login_cdp, next_native_port},
                )
                body["browser_cdp_port"] = next_task_cdp
            if body.get("login_browser_cdp_port") is not None:
                runtime.instance_store.validate_port(
                    next_login_cdp,
                    reserved_ports={runtime.config.port, next_task_cdp, next_native_port},
                )
                body["login_browser_cdp_port"] = next_login_cdp
            if body.get("native_sidecar_port") is not None:
                runtime.instance_store.validate_port(
                    next_native_port,
                    reserved_ports={runtime.config.port, next_task_cdp, next_login_cdp},
                )
                body["native_sidecar_port"] = next_native_port
            if body.get("native_sidecar_idle_timeout_minutes") is not None:
                idle_min = int(body["native_sidecar_idle_timeout_minutes"])
                if idle_min < 0:
                    raise ValueError("原生侧车空闲超时分钟数不能小于 0")
                body["native_sidecar_idle_timeout_minutes"] = idle_min
            if body.get("game_idle_timeout_minutes") is not None:
                game_idle_min = int(body["game_idle_timeout_minutes"])
                if game_idle_min < 0:
                    raise ValueError("游戏后端空闲自动停止分钟数不能小于 0")
                body["game_idle_timeout_minutes"] = game_idle_min
            if body.get("log_retention_days") is not None:
                retention_days = int(body["log_retention_days"])
                if retention_days < 0:
                    raise ValueError("日志保留天数不能小于 0")
                body["log_retention_days"] = retention_days
            if "self_update_check_time" in body and body["self_update_check_time"] is not None:
                body["self_update_check_time"] = validate_hhmm(str(body["self_update_check_time"]))
            updated = runtime.settings_store.update(body)
            return JSONResponse(envelope(True, "已保存全局设置", updated.to_dict()))
        except ValueError as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    # ── Self-Update & Restart endpoints ──

    async def update_status(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        return JSONResponse(envelope(True, "ok", runtime.self_updater.get_status()))

    async def update_check(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        try:
            st = await runtime.self_updater.check_for_updates()
            msg = "发现新版本" if st.get("update_available") else "当前已是最新版本"
            return JSONResponse(envelope(True, msg, st))
        except SelfUpdateError as err:
            return JSONResponse(envelope(False, str(err), code="UPDATE_CHECK_FAILED"), status_code=400)

    async def update_apply(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        try:
            body = await _read_json_body(request)
            job = runtime.self_updater.start_update(
                restart=bool(body.get("restart", True)),
                force=bool(body.get("force", False)),
                update_webui=bool(body.get("update_webui", True)),
            )
            return JSONResponse(envelope(True, "已启动 CloudGameManager 自更新任务", job.to_dict()), status_code=202)
        except SelfUpdateBusyError as err:
            return JSONResponse(envelope(False, str(err), code="QUEUE_BUSY"), status_code=409)
        except (SelfUpdateError, ValueError) as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    async def update_rollback(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        try:
            body = await _read_json_body(request)
            st = await runtime.self_updater.rollback(
                restart=bool(body.get("restart", True)),
                force=bool(body.get("force", False)),
            )
            return JSONResponse(envelope(True, "已触发回滚，服务即将重启" if body.get("restart", True) else "已回滚", st))
        except SelfUpdateBusyError as err:
            return JSONResponse(envelope(False, str(err), code="QUEUE_BUSY"), status_code=409)
        except (SelfUpdateError, ValueError) as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    async def manager_restart(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        try:
            body = await _read_json_body(request)
        except ValueError as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)
        force = bool(body.get("force", False))
        if not force:
            busy, reason = runtime.is_busy_for_maintenance()
            if busy:
                return JSONResponse(envelope(False, reason, code="QUEUE_BUSY"), status_code=409)
        runtime.self_updater._schedule_restart(delay_sec=0.5)
        return JSONResponse(envelope(True, "CloudGameManager 正在优雅重启", {"restarting": True}))

    # ── BrowserHub endpoints ──

    async def browser_status(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        return JSONResponse(envelope(True, "ok", await runtime.browser_hub.get_status()))

    async def browser_start(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        try:
            body = await _read_json_body(request)
            pool = str(body.get("pool", "task") or "task")
            st = await runtime.browser_hub.start(
                game_id=str(body.get("game_id", "shared-login" if pool == "login" else "shared")),
                account_tag=str(body.get("account_tag", "default")),
                pool=pool,
            )
            return JSONResponse(envelope(True, f"共享浏览器 [{pool}] 已启动", st))
        except BrowserBusyError as err:
            return JSONResponse(envelope(False, str(err), code="BROWSER_BUSY"), status_code=409)
        except (BrowserHubError, ValueError) as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    async def browser_stop(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        try:
            body = await _read_json_body(request)
            pool = str(body.get("pool", "task") or "task")
            st = await runtime.browser_hub.stop(force=bool(body.get("force", False)), pool=pool)
            return JSONResponse(envelope(True, f"共享浏览器 [{pool}] 已停止", st))
        except BrowserBusyError as err:
            return JSONResponse(envelope(False, str(err), code="BROWSER_BUSY"), status_code=409)
        except (BrowserHubError, ValueError) as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    async def browser_restart(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        try:
            body = await _read_json_body(request)
            pool = str(body.get("pool", "task") or "task")
            st = await runtime.browser_hub.restart(
                game_id=str(body.get("game_id", "")),
                account_tag=str(body.get("account_tag", "")),
                force=bool(body.get("force", False)),
                pool=pool,
            )
            return JSONResponse(envelope(True, f"共享浏览器 [{pool}] 已重启", st))
        except BrowserBusyError as err:
            return JSONResponse(envelope(False, str(err), code="BROWSER_BUSY"), status_code=409)
        except (BrowserHubError, ValueError) as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    async def browser_screenshot(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        fmt = request.query_params.get("format", "jpeg")
        pool = request.query_params.get("pool", "task")
        try:
            quality = _parse_int_query(request, "quality", 75, min_val=10, max_val=100)
        except ValueError as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)
        try:
            img_bytes, media = await runtime.browser_hub.capture_screenshot(fmt=fmt, quality=quality, pool=pool)
            return Response(content=img_bytes, media_type=media, headers={"Cache-Control": "no-store"})
        except BrowserHubError as err:
            return JSONResponse(envelope(False, str(err)), status_code=404)

    async def browser_profiles(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        return JSONResponse(envelope(True, "ok", runtime.browser_hub.list_profiles()))

    async def delete_browser_profile(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        game_id = unquote(request.path_params["game_id"])
        account_tag = unquote(request.path_params["account_tag"])
        try:
            deleted = await runtime.browser_hub.delete_profile(game_id, account_tag)
            if not deleted:
                return JSONResponse(envelope(False, "Profile 不存在"), status_code=404)
            return JSONResponse(envelope(True, f"已删除 Profile: {game_id}/{account_tag}"))
        except BrowserBusyError as err:
            return JSONResponse(envelope(False, str(err)), status_code=409)

    # ── NativeStreamHub (cgm-webrtc sidecar) endpoints ──

    async def native_status(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        return JSONResponse(envelope(True, "ok", await runtime.native_hub.status()))

    async def native_start(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        try:
            st = await runtime.native_hub.ensure_running()
            return JSONResponse(envelope(True, "原生协议侧车 (cgm-webrtc) 已启动", st))
        except NativeHubBusyError as err:
            return JSONResponse(envelope(False, str(err), code="NATIVE_BUSY"), status_code=409)
        except (NativeHubError, ValueError) as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    async def native_stop(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        try:
            body = await _read_json_body(request)
            st = await runtime.native_hub.stop(force=bool(body.get("force", False)))
            return JSONResponse(envelope(True, "原生协议侧车 (cgm-webrtc) 已停止", st))
        except NativeHubBusyError as err:
            return JSONResponse(envelope(False, str(err), code="NATIVE_BUSY"), status_code=409)
        except (NativeHubError, ValueError) as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    async def native_restart(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        try:
            body = await _read_json_body(request)
            st = await runtime.native_hub.restart(force=bool(body.get("force", False)))
            return JSONResponse(envelope(True, "原生协议侧车 (cgm-webrtc) 已重启", st))
        except NativeHubBusyError as err:
            return JSONResponse(envelope(False, str(err), code="NATIVE_BUSY"), status_code=409)
        except (NativeHubError, ValueError) as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    # ── Queue endpoints ──

    async def queue_snapshot(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        try:
            limit = _parse_int_query(request, "history_limit", 30, min_val=0, max_val=500)
        except ValueError as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)
        return JSONResponse(envelope(True, "ok", runtime.queue_manager.get_snapshot(history_limit=limit)))

    async def queue_submit(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        try:
            body = await _read_json_body(request)
            game_id = str(body.get("game_id", "")).strip()
            if not game_id:
                raise ValueError("game_id is required")
            raw_timeout = body.get("timeout_sec")
            if raw_timeout is None:
                raw_timeout = body.get("timeout_seconds")
            res = runtime.queue_manager.submit_task(
                game_id=game_id,
                kind=str(body.get("kind", "run_tasks")),
                account_tag=str(body.get("account_tag", "default")),
                payload=body.get("payload") if isinstance(body.get("payload"), dict) else {},
                source=str(body.get("source", "api")),
                requester=body.get("requester") if isinstance(body.get("requester"), dict) else {},
                priority=int(body["priority"]) if body.get("priority") is not None else None,
                timeout_sec=int(raw_timeout) if raw_timeout is not None else None,
            )
            return JSONResponse(envelope(True, "任务已入队", res), status_code=202)
        except (QueueError, ValueError) as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    async def queue_get_task(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        task_id = request.path_params["task_id"]
        task = runtime.queue_manager.get_task(task_id)
        if task is None:
            return JSONResponse(envelope(False, f"任务不存在: {task_id}"), status_code=404)
        return JSONResponse(envelope(True, "ok", task))

    async def queue_cancel_task(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        task_id = request.path_params["task_id"]
        try:
            body = await _read_json_body(request)
        except Exception:
            body = {}
        try:
            res = await runtime.queue_manager.cancel_task(task_id, reason=str(body.get("reason", "cancelled via API")))
            return JSONResponse(envelope(True, "任务已取消/中止", res))
        except QueueError as err:
            return JSONResponse(envelope(False, str(err)), status_code=404)

    async def queue_complete_session(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        task_id = request.path_params["task_id"]
        try:
            body = await _read_json_body(request)
        except Exception:
            body = {}
        ok = await runtime.queue_manager.complete_login_session(task_id, result=body or None)
        if not ok:
            return JSONResponse(envelope(False, "未找到对应的活跃登录会话"), status_code=404)
        return JSONResponse(envelope(True, "登录会话已完成并释放共享浏览器"))

    async def queue_stop_current(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        try:
            body = await _read_json_body(request)
        except Exception:
            body = {}
        pool = str(body.get("pool") or request.query_params.get("pool") or "task")
        try:
            res = await runtime.queue_manager.stop_current(pool=pool)
            return JSONResponse(envelope(True, res.get("message", "已请求停止当前任务"), res))
        except QueueError as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    async def queue_clear(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        try:
            body = await _read_json_body(request)
        except Exception:
            body = {}
        pool = str(body.get("pool") or request.query_params.get("pool") or "task")
        try:
            cleared = runtime.queue_manager.clear_waiting(pool=pool)
            return JSONResponse(envelope(True, f"已清空 {cleared} 个等待任务 (pool={pool})", {"cleared": cleared, "pool": pool}))
        except QueueError as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)

    async def queue_events_stream(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()

        async def event_gen():
            q = runtime.queue_manager.subscribe_events()
            try:
                snap = runtime.queue_manager.get_snapshot(history_limit=15)
                yield f"data: {json.dumps({'event': 'snapshot', 'snapshot': snap}, ensure_ascii=False)}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        evt = await asyncio.wait_for(q.get(), timeout=15.0)
                        yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                runtime.queue_manager.unsubscribe_events(q)

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ── Log Center endpoints ──

    async def log_channels(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        return JSONResponse(envelope(True, "ok", runtime.log_manager.list_channels()))

    async def log_files(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        return JSONResponse(envelope(True, "ok", runtime.log_manager.list_log_files()))

    async def log_cleanup(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        try:
            body = await _read_json_body(request)
        except ValueError as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)
        raw_days = body.get("retention_days")
        if raw_days is not None:
            try:
                days = int(raw_days)
                if days < 0:
                    raise ValueError("retention_days 不能小于 0")
            except (TypeError, ValueError) as err:
                return JSONResponse(envelope(False, str(err)), status_code=400)
        else:
            days = runtime.settings_store.get().log_retention_days
        res = await asyncio.to_thread(runtime.log_manager.cleanup_expired_logs, days)
        freed_mb = res["freed_bytes"] / (1024.0 * 1024.0)
        msg = (
            f"已清理 {res['deleted_files']} 个过期日志文件（释放 {freed_mb:.2f} MB，保留 {res['retention_days']} 天）"
            if res["enabled"]
            else "日志过期清理已关闭（保留天数为 0）"
        )
        return JSONResponse(envelope(True, msg, res))

    async def log_file_download(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        rel_path = unquote(request.path_params["file_path"])
        resolved = runtime.log_manager.resolve_log_file(rel_path)
        if resolved is None:
            return JSONResponse(envelope(False, "日志文件不存在或路径非法"), status_code=404)
        return FileResponse(resolved, filename=resolved.name, media_type="text/plain; charset=utf-8")

    async def log_recent(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        channel = unquote(request.path_params["channel"])
        try:
            limit = _parse_int_query(request, "limit", 200, min_val=1, max_val=5000)
        except ValueError as err:
            return JSONResponse(envelope(False, str(err)), status_code=400)
        level = request.query_params.get("level", "")
        keyword = request.query_params.get("keyword", "")
        entries = runtime.log_manager.recent(channel, limit=limit, level=level, keyword=keyword)
        return JSONResponse(envelope(True, "ok", entries))

    async def log_stream(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        channel = unquote(request.path_params["channel"])
        return _make_log_sse_response(request, runtime.log_manager, channel)

    # ── Gateway discovery & transparent forwarding ──

    async def gateway_games(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        games = []
        for gid in runtime.catalog.list_ids():
            view = runtime.build_game_view(gid)
            games.append(
                {
                    "game_id": gid,
                    "name": view["spec"]["name"],
                    "game_name": view["spec"]["game_name"],
                    "installed": view["installed"],
                    "running": view["process"]["running"],
                    "healthy": view["process"]["healthy"],
                    "state": view["process"]["state"],
                    "proxy_prefix": view["gateway_prefix"],
                    "webui_proxy_url": view["webui_proxy_url"],
                    "capabilities": view["spec"]["capabilities"],
                }
            )
        return JSONResponse(
            envelope(
                True,
                "ok",
                {
                    "manager_version": __version__,
                    "queue_endpoint": "/api/queue/tasks",
                    "games": games,
                },
            )
        )

    async def proxy_game_api(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        game_id = request.path_params["game_id"]
        subpath = request.path_params.get("subpath", "")
        return await runtime.proxy.forward_api(request, game_id, subpath)

    async def proxy_game_ws(websocket: WebSocket) -> None:
        if not is_authorized(websocket):
            await websocket.close(code=1008)
            return
        game_id = websocket.path_params["game_id"]
        subpath = websocket.path_params.get("subpath", "")
        await runtime.proxy.forward_ws(websocket, game_id, subpath)

    async def proxy_game_ui_redirect(request: Request) -> Response:
        game_id = request.path_params["game_id"]
        qs = request.url.query
        target = f"/ui/{game_id}/" + (f"?{qs}" if qs else "")
        return RedirectResponse(url=target, status_code=307)

    async def proxy_game_ui(request: Request) -> Response:
        if not is_authorized(request):
            return unauthorized()
        game_id = request.path_params["game_id"]
        subpath = request.path_params.get("subpath", "")
        expected = runtime.config.access_token.strip()
        tok = _extract_token(request) or (expected if expected else "")
        resp = await runtime.proxy.forward_ui(request, game_id, subpath, manager_token=tok)
        if expected:
            digest = _ui_cookie_digest(expected)
            resp.set_cookie(
                "cgm_ui_auth",
                digest,
                path=f"/ui/{game_id}/",
                httponly=True,
                samesite="lax",
            )
            resp.set_cookie(
                "cgm_proxy_auth",
                digest,
                path=f"/api/games/{game_id}/",
                httponly=True,
                samesite="lax",
            )
        return resp

    # ── SPA Static hosting ──

    async def spa_serve(request: Request) -> Response:
        rel = request.path_params.get("path", "").lstrip("/")
        if rel:
            candidate = (STATIC_DIR / rel).resolve()
            if STATIC_DIR.resolve() in candidate.parents and candidate.is_file():
                return FileResponse(candidate)
        index = STATIC_DIR / "index.html"
        if index.is_file():
            return HTMLResponse(index.read_text(encoding="utf-8"))
        return HTMLResponse(
            "<h1>CloudGameManager</h1><p>Frontend assets not built yet. Run <code>cd web && npm install && npm run build</code>.</p>",
            status_code=200,
        )

    routes = [
        Route("/api/health", health, methods=["GET"]),
        Route("/openapi.json", openapi, methods=["GET"]),
        Route("/api/docs", api_docs, methods=["GET"]),
        Route("/api/auth", auth_check, methods=["POST"]),
        Route("/api/manager/system-info", system_info, methods=["GET"]),
        Route("/api/manager/catalog", list_catalog, methods=["GET"]),
        Route("/api/manager/games", list_games, methods=["GET"]),
        Route("/api/manager/games/{game_id}", get_game, methods=["GET"]),
        Route("/api/manager/games/{game_id}", uninstall_game, methods=["DELETE"]),
        Route("/api/manager/games/{game_id}/install", install_game, methods=["POST"]),
        Route("/api/manager/games/{game_id}/reinstall", install_game, methods=["POST"]),
        Route("/api/manager/games/{game_id}/check-update", check_game_update, methods=["GET", "POST"]),
        Route("/api/manager/games/{game_id}/update", update_game, methods=["POST"]),
        Route("/api/manager/games/{game_id}/start", start_game, methods=["POST"]),
        Route("/api/manager/games/{game_id}/stop", stop_game, methods=["POST"]),
        Route("/api/manager/games/{game_id}/restart", restart_game, methods=["POST"]),
        Route("/api/manager/games/{game_id}/config", game_config, methods=["GET", "PUT"]),
        Route("/api/manager/jobs", list_jobs, methods=["GET"]),
        Route("/api/manager/jobs/{job_id}", get_job, methods=["GET"]),
        Route("/api/manager/jobs/{job_id}/logs", job_logs, methods=["GET"]),
        Route("/api/manager/jobs/{job_id}/logs/stream", job_logs_stream, methods=["GET"]),
        Route("/api/manager/settings", manager_settings, methods=["GET", "PUT"]),
        Route("/api/manager/update/status", update_status, methods=["GET"]),
        Route("/api/manager/update/check", update_check, methods=["POST"]),
        Route("/api/manager/update/apply", update_apply, methods=["POST"]),
        Route("/api/manager/update/rollback", update_rollback, methods=["POST"]),
        Route("/api/manager/restart", manager_restart, methods=["POST"]),
        Route("/api/browser/status", browser_status, methods=["GET"]),
        Route("/api/browser/start", browser_start, methods=["POST"]),
        Route("/api/browser/stop", browser_stop, methods=["POST"]),
        Route("/api/browser/restart", browser_restart, methods=["POST"]),
        Route("/api/browser/screenshot", browser_screenshot, methods=["GET"]),
        Route("/api/browser/profiles", browser_profiles, methods=["GET"]),
        Route("/api/browser/profiles/{game_id}/{account_tag}", delete_browser_profile, methods=["DELETE"]),
        Route("/api/native/status", native_status, methods=["GET"]),
        Route("/api/native/start", native_start, methods=["POST"]),
        Route("/api/native/stop", native_stop, methods=["POST"]),
        Route("/api/native/restart", native_restart, methods=["POST"]),
        Route("/api/queue", queue_snapshot, methods=["GET"]),
        Route("/api/queue/tasks", queue_submit, methods=["POST"]),
        Route("/api/queue/tasks/{task_id}", queue_get_task, methods=["GET"]),
        Route("/api/queue/tasks/{task_id}/cancel", queue_cancel_task, methods=["POST"]),
        Route("/api/queue/tasks/{task_id}/complete", queue_complete_session, methods=["POST"]),
        Route("/api/queue/stop-current", queue_stop_current, methods=["POST"]),
        Route("/api/queue/clear", queue_clear, methods=["POST"]),
        Route("/api/queue/events/stream", queue_events_stream, methods=["GET"]),
        Route("/api/logs/channels", log_channels, methods=["GET"]),
        Route("/api/logs/files", log_files, methods=["GET"]),
        Route("/api/logs/cleanup", log_cleanup, methods=["POST"]),
        Route("/api/logs/files/{file_path:path}", log_file_download, methods=["GET"]),
        Route("/api/logs/{channel}/stream", log_stream, methods=["GET"]),
        Route("/api/logs/{channel}", log_recent, methods=["GET"]),
        Route("/api/gateway/games", gateway_games, methods=["GET"]),
        Route(
            "/api/games/{game_id}/{subpath:path}",
            proxy_game_api,
            methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        ),
        WebSocketRoute("/api/games/{game_id}/{subpath:path}", proxy_game_ws),
        Route("/ui/{game_id}", proxy_game_ui_redirect, methods=["GET", "HEAD"]),
        Route("/ui/{game_id}/{subpath:path}", proxy_game_ui, methods=["GET", "HEAD"]),
        WebSocketRoute("/ui/{game_id}/{subpath:path}", proxy_game_ws),
        Route("/", spa_serve, methods=["GET"]),
        Route("/{path:path}", spa_serve, methods=["GET"]),
    ]

    return Starlette(routes=routes, lifespan=lifespan)


def _make_log_sse_response(request: Request, log_manager: LogManager, channel: str) -> StreamingResponse:
    async def event_gen():
        q = log_manager.subscribe(channel)
        try:
            for entry in log_manager.recent(channel, limit=120):
                yield f"data: {json.dumps(entry, ensure_ascii=False)}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    entry = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield f"data: {json.dumps(entry, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            log_manager.unsubscribe(channel, q)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
