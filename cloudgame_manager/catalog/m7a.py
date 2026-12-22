"""March7thAssistant (崩坏：星穹铁道 / Honkai: Star Rail) headless cloud gaming adapter."""

from __future__ import annotations

import asyncio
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


def _detect_driver_path() -> str:
    for candidate in (
        os.environ.get("M7A_DRIVER_PATH", ""),
        os.environ.get("MARCH7TH_DRIVER_PATH", ""),
        "/usr/bin/chromedriver",
        "/usr/local/bin/chromedriver",
        "/usr/lib/chromium/chromedriver",
        "/usr/lib/chromium-browser/chromedriver",
    ):
        c = (candidate or "").strip()
        if c and Path(c).is_file():
            return c
    return shutil.which("chromedriver") or ""


class M7aAdapter(GameAdapter):
    """Adapter for Neroliu/March7thAssistant Headless Cloud Gaming Server."""

    spec = GameSpec(
        id="m7a",
        name="March7th Assistant",
        game_name="崩坏：星穹铁道 (Honkai: Star Rail)",
        description="三月七小助手无头云游戏服务（支持共享 Chromium CDP、米游社扫码登录、日常/清体力/货币战争/差分宇宙等全套任务与 Web 控制台）",
        default_repo_url="https://github.com/Neroliu/March7thAssistant.git",
        default_branch="main",
        default_port=15075,
        health_path="/api/health",
        supports_cdp=True,
        supports_webui_proxy=True,
        tags=["崩坏：星穹铁道", "米哈游云游戏", "Selenium+CDP", "扫码登录", "CDP共享浏览器"],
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
        sync_submodules=False,
        preferred_viewport=(1920, 1080),
        docs_url="https://github.com/Neroliu/March7thAssistant",
    )

    def build_install_commands(
        self,
        *,
        repo_dir: Path,
        venv_python: Path,
        use_uv: bool,
        pypi_index_url: str = "",
    ) -> list[tuple[str, list[str]]]:
        req_file = repo_dir / "plugins" / "headless_server" / "requirements.txt"
        index_args: list[str] = []
        if pypi_index_url.strip():
            if use_uv:
                index_args = ["--index-url", pypi_index_url.strip()]
            else:
                index_args = ["-i", pypi_index_url.strip()]

        if use_uv:
            uv_bin = shutil.which("uv") or "uv"
            install_step = (
                "安装 March7thAssistant 无头服务端依赖",
                [uv_bin, "pip", "install", "--python", str(venv_python), *index_args, "-r", str(req_file)],
            )
        else:
            install_step = (
                "安装 March7thAssistant 无头服务端依赖",
                [str(venv_python), "-m", "pip", "install", "--no-cache-dir", *index_args, "-r", str(req_file)],
            )

        return [
            install_step,
            (
                "编译多语言资源 (i18n)",
                [str(venv_python), "-m", "tools.i18n", "compile"],
            ),
        ]

    def post_install(
        self,
        *,
        instance: GameInstanceRecord,
        game_dir: Path,
        repo_dir: Path,
        browser_profiles_dir: Path,
    ) -> None:
        userdata_dir = game_dir / "userdata"
        configs_dir = game_dir / "configs"
        logs_dir = game_dir / "logs"
        userdata_dir.mkdir(parents=True, exist_ok=True)
        configs_dir.mkdir(parents=True, exist_ok=True)
        logs_dir.mkdir(parents=True, exist_ok=True)
        (browser_profiles_dir / self.spec.id).mkdir(parents=True, exist_ok=True)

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
            "--data-dir",
            str(game_dir / "userdata"),
            "--configs-dir",
            str(game_dir / "configs"),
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
                "M7A_HOST": "127.0.0.1",
                "M7A_PORT": str(instance.port),
                "M7A_ACCESS_TOKEN": instance.internal_token,
                "M7A_DATA_DIR": str(game_dir / "userdata"),
                "M7A_HEADLESS": "true" if settings.browser_headless else "false",
                "M7A_MUTE_AUDIO": "true" if settings.browser_mute_audio else "false",
                "M7A_PROFILE_ROOT": str(browser_profiles_dir / self.spec.id),
                "MARCH7TH_CLOUD_GAME_ENABLE": "true",
                "MARCH7TH_BROWSER_HEADLESS_ENABLE": "true" if settings.browser_headless else "false",
                "MARCH7TH_BROWSER_HEADLESS_RESTART_ON_NOT_LOGGED_IN": "false",
                "MARCH7TH_BROWSER_TYPE": "chromium",
                "MARCH7TH_AFTER_FINISH": "None",
                "MARCH7TH_DOCKER_STARTED": "true",
                "CGM_GAME_ID": self.spec.id,
            }
        )
        browser_path = resolve_effective_browser_path(settings)
        if browser_path:
            env["M7A_BROWSER_PATH"] = browser_path
            env["MARCH7TH_BROWSER_PATH"] = browser_path
        driver_path = _detect_driver_path()
        if driver_path:
            env["M7A_DRIVER_PATH"] = driver_path
            env["MARCH7TH_DRIVER_PATH"] = driver_path

        if instance.browser_mode == "cdp" and browser_cdp_url:
            env["M7A_CDP_URL"] = browser_cdp_url
            env["CGM_BROWSER_CDP_URL"] = browser_cdp_url
            env["M7A_LOGIN_CDP_URL"] = browser_login_cdp_url or ""
            env["CGM_LOGIN_BROWSER_CDP_URL"] = browser_login_cdp_url or ""
        else:
            env["M7A_CDP_URL"] = ""
            env["CGM_BROWSER_CDP_URL"] = ""
            env["M7A_LOGIN_CDP_URL"] = ""
            env["CGM_LOGIN_BROWSER_CDP_URL"] = ""

        apply_transport_env(
            env,
            instance=instance,
            prefix="M7A",
            transport_mode=transport_mode,
            native_sidecar_url=native_sidecar_url,
            native_sidecar_token=native_sidecar_token,
        )

        return apply_proxy_and_extra_env(
            env,
            settings=settings,
            instance=instance,
            protected_keys={"M7A_ACCESS_TOKEN", "M7A_TRANSPORT_MODE"},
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
            task_name = payload.get("task") or (payload.get("tasks") or ["main"])[0]
            body: dict[str, Any] = {
                "task": task_name,
                "account_tag": account_tag,
                "exit_browser_after": bool(payload.get("exit_browser_after", True)),
                "notify": bool(payload.get("notify", False)),
            }
            start_path = "/api/task/single"
        else:
            workflow_name = str(payload.get("workflow_name") or "").strip()
            body = {
                "account_tag": account_tag,
                "exit_browser_after": bool(payload.get("exit_browser_after", True)),
                "notify": bool(payload.get("notify", False)),
            }
            if workflow_name:
                body["workflow_name"] = workflow_name
                if payload.get("workflow_step_path"):
                    body["workflow_step_path"] = str(payload["workflow_step_path"])
            else:
                body["tasks"] = payload.get("tasks") or ["main"]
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
