"""OK-EF (Arknights: Endfield / 明日方舟：终末地) headless cloud gaming adapter."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from cloudgame_manager.catalog.base import (
    GameAdapter,
    GameSpec,
    apply_proxy_and_extra_env,
    apply_transport_env,
    resolve_effective_browser_path,
)
from cloudgame_manager.models import GameInstanceRecord, ManagerSettings, QueuedTask

DEFAULT_DEVICES_JSON = {
    "preferred": "browser",
    "pc_full_path": "",
    "capture": "browser",
    "selected_exe": "",
    "selected_hwnd": 0,
    "interaction": "BrowserInteraction",
}


class OkefAdapter(GameAdapter):
    """Adapter for Neroliu/ok-end-field Headless Cloud Gaming Server."""

    spec = GameSpec(
        id="okef",
        name="OK-EF Headless",
        game_name="明日方舟：终末地 (Arknights: Endfield)",
        description="终末地无头云游戏自动化服务（支持共享 Chromium CDP、云·终末地扫码/手机号验证码登录、日常/单任务与 LLM 识图）",
        default_repo_url="https://github.com/Neroliu/ok-end-field.git",
        default_branch="master",
        default_port=15076,
        health_path="/api/health",
        supports_cdp=True,
        supports_webui_proxy=True,
        tags=["明日方舟：终末地", "云·终末地", "Playwright", "扫码登录", "CDP共享浏览器"],
        capabilities=[
            "tasks",
            "single_task",
            "login_session",
            "qrcode_login",
            "screenshot",
            "logs_stream",
            "config",
            "webui_proxy",
            "shared_browser_cdp",
        ],
        submodule_paths=["assets/nav-grid-data"],
        sync_submodules=True,
        preferred_viewport=(1920, 1080),
        docs_url="https://github.com/Neroliu/ok-end-field",
    )

    def build_install_commands(
        self,
        *,
        repo_dir: Path,
        venv_python: Path,
        use_uv: bool,
        pypi_index_url: str = "",
    ) -> list[tuple[str, list[str]]]:
        req_file = repo_dir / "plugins" / "headless_cloud" / "requirements.txt"
        index_args: list[str] = []
        if pypi_index_url.strip():
            if use_uv:
                index_args = ["--index-url", pypi_index_url.strip()]
            else:
                index_args = ["-i", pypi_index_url.strip()]

        if use_uv:
            uv_bin = shutil.which("uv") or "uv"
            steps: list[tuple[str, list[str]]] = [
                (
                    "安装 OK-EF 无头依赖",
                    [uv_bin, "pip", "install", "--python", str(venv_python), *index_args, "-r", str(req_file)],
                ),
                (
                    "安装 ok-script==3.0.18 (无 Windows 依赖)",
                    [
                        uv_bin,
                        "pip",
                        "install",
                        "--python",
                        str(venv_python),
                        "--no-deps",
                        *index_args,
                        "ok-script==3.0.18",
                    ],
                ),
            ]
        else:
            steps = [
                (
                    "安装 OK-EF 无头依赖",
                    [str(venv_python), "-m", "pip", "install", "--no-cache-dir", *index_args, "-r", str(req_file)],
                ),
                (
                    "安装 ok-script==3.0.18 (无 Windows 依赖)",
                    [
                        str(venv_python),
                        "-m",
                        "pip",
                        "install",
                        "--no-cache-dir",
                        "--no-deps",
                        *index_args,
                        "ok-script==3.0.18",
                    ],
                ),
            ]
        return steps

    def post_install(
        self,
        *,
        instance: GameInstanceRecord,
        game_dir: Path,
        repo_dir: Path,
        browser_profiles_dir: Path,
    ) -> None:
        configs_dir = game_dir / "configs"
        logs_dir = game_dir / "logs"
        configs_dir.mkdir(parents=True, exist_ok=True)
        logs_dir.mkdir(parents=True, exist_ok=True)
        (browser_profiles_dir / self.spec.id).mkdir(parents=True, exist_ok=True)

        # Initialize preferred browser device without overwriting existing user config
        devices_cfg = configs_dir / "devices.json"
        if not devices_cfg.is_file():
            devices_cfg.write_text(
                json.dumps(DEFAULT_DEVICES_JSON, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

        # Keep backward-compatible symlink for older builds without OKEF_PROFILE_ROOT
        cache_dir = repo_dir / "cache"
        target_profile_root = browser_profiles_dir / self.spec.id
        legacy_link = cache_dir / "playwright_headless"
        if not legacy_link.exists() and not legacy_link.is_symlink():
            try:
                cache_dir.mkdir(parents=True, exist_ok=True)
                os.symlink(target_profile_root, legacy_link, target_is_directory=True)
            except OSError:
                pass

    def build_launch_command(
        self,
        *,
        instance: GameInstanceRecord,
        game_dir: Path,
        repo_dir: Path,
        venv_python: Path,
    ) -> list[str]:
        return [
            str(venv_python),
            str(repo_dir / "main_headless.py"),
            "--serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(instance.port),
            "--configs-dir",
            str(game_dir / "configs"),
            "--settings-path",
            str(game_dir / "configs" / "headless_cloud.json"),
            "--logs-dir",
            str(game_dir / "logs"),
            "--no-scheduler",
        ]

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
        env = dict(os.environ)
        env.update(
            {
                "PYTHONUNBUFFERED": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "OKEF_HOST": "127.0.0.1",
                "OKEF_PORT": str(instance.port),
                "OKEF_ACCESS_TOKEN": instance.internal_token,
                "OKEF_HEADLESS": "true" if settings.browser_headless else "false",
                "OKEF_MUTE_AUDIO": "true" if settings.browser_mute_audio else "false",
                "OKEF_PROFILE_ROOT": str(browser_profiles_dir / self.spec.id),
                "CGM_GAME_ID": self.spec.id,
            }
        )
        browser_path = resolve_effective_browser_path(settings)
        if browser_path:
            env["OKEF_BROWSER_PATH"] = browser_path
        if instance.browser_mode == "cdp" and browser_cdp_url:
            env["OKEF_CDP_URL"] = browser_cdp_url
            env["CGM_BROWSER_CDP_URL"] = browser_cdp_url
            env["OKEF_LOGIN_CDP_URL"] = browser_login_cdp_url or ""
            env["CGM_LOGIN_BROWSER_CDP_URL"] = browser_login_cdp_url or ""
            # When using shared CDP browser, avoid launching an isolated worker that kills browser processes
            env["OKEF_ISOLATE_TASK_WORKER"] = "false"
        else:
            env["OKEF_CDP_URL"] = ""
            env["CGM_BROWSER_CDP_URL"] = ""
            env["OKEF_LOGIN_CDP_URL"] = ""
            env["CGM_LOGIN_BROWSER_CDP_URL"] = ""

        apply_transport_env(
            env,
            instance=instance,
            prefix="OKEF",
            transport_mode=transport_mode,
            native_sidecar_url=native_sidecar_url,
            native_sidecar_token=native_sidecar_token,
        )
        # In Native mode no shared CDP Chromium is touched by task execution, so running each
        # task in an isolated worker subprocess lets the OS reclaim 100% of OpenVINO/OCR/YOLO RAM.
        if env.get("CGM_TRANSPORT_MODE") == "native":
            env["OKEF_ISOLATE_TASK_WORKER"] = "true"

        return apply_proxy_and_extra_env(
            env,
            settings=settings,
            instance=instance,
            protected_keys={"OKEF_ACCESS_TOKEN", "OKEF_TRANSPORT_MODE"},
        )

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
        payload = dict(task.payload or {})
        account_tag = task.account_tag or payload.get("account_tag") or "default"

        if task.kind == "custom":
            return await self._execute_custom_http_task(
                client=client,
                base_url=base_url,
                instance=instance,
                payload=payload,
            )

        if task.kind == "single_task":
            task_name = payload.get("task") or (payload.get("tasks") or ["DailyTask"])[0]
            body: dict[str, Any] = {
                "task": task_name,
                "account_tag": account_tag,
                "exit_browser_after": bool(payload.get("exit_browser_after", True)),
                "notify": bool(payload.get("notify", False)),
            }
            if "isolate_worker" in payload:
                body["isolate_worker"] = payload["isolate_worker"]
            elif instance.browser_mode == "cdp":
                body["isolate_worker"] = False
            start_path = "/api/task/single"
        else:
            tasks = payload.get("tasks") or ["DailyTask"]
            body = {
                "tasks": tasks,
                "account_tag": account_tag,
                "exit_browser_after": bool(payload.get("exit_browser_after", True)),
                "notify": bool(payload.get("notify", False)),
            }
            if "isolate_worker" in payload:
                body["isolate_worker"] = payload["isolate_worker"]
            elif instance.browser_mode == "cdp":
                body["isolate_worker"] = False
            start_path = "/api/task/run"

        return await self._dispatch_and_poll_http_task(
            client=client,
            base_url=base_url,
            instance=instance,
            payload=payload,
            stop_event=stop_event,
            start_path=start_path,
            start_body=body,
            on_status=on_status,
        )

    async def abort_running_task(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        instance: GameInstanceRecord,
    ) -> bool:
        return await self._abort_http_task(client=client, base_url=base_url, instance=instance)
