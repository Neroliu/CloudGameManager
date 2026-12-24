"""ZenlessZoneZero-OneDragon (绝区零 / Zenless Zone Zero) native cloud gaming adapter."""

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
)
from cloudgame_manager.models import GameInstanceRecord, ManagerSettings, QueuedTask


class ZzzAdapter(GameAdapter):
    """Adapter for Neroliu/ZenlessZoneZero-OneDragon Native WebRTC Headless Cloud Server."""

    spec = GameSpec(
        id="zzz",
        name="ZZZ OneDragon",
        game_name="绝区零 (Zenless Zone Zero)",
        description="绝区零一条龙无头云游戏服务（纯 HTTP 米游社扫码登录 + 原生 hoyo_rtc WebRTC 推流，无需浏览器，内置中文一条龙任务配置与 Web 控制台）",
        default_repo_url="https://github.com/Neroliu/ZenlessZoneZero-OneDragon.git",
        default_branch="main",
        default_port=15078,
        health_path="/api/health",
        supports_cdp=False,
        supports_webui_proxy=True,
        tags=["绝区零", "米哈游云游戏", "原生WebRTC", "扫码登录", "一条龙"],
        capabilities=[
            "tasks",
            "single_task",
            "login_session",
            "qrcode_login",
            "screenshot",
            "logs_stream",
            "config",
            "webui_proxy",
            "native_webrtc",
        ],
        sync_submodules=False,
        preferred_viewport=(1920, 1080),
        default_transport_mode="native",
        docs_url="https://github.com/Neroliu/ZenlessZoneZero-OneDragon",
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
                "安装 ZZZ OneDragon 无头云游戏依赖",
                [uv_bin, "pip", "install", "--python", str(venv_python), *index_args, "-r", str(req_file)],
            )
        else:
            install_step = (
                "安装 ZZZ OneDragon 无头云游戏依赖",
                [str(venv_python), "-m", "pip", "install", "--no-cache-dir", *index_args, "-r", str(req_file)],
            )

        return [install_step]

    def post_install(
        self,
        *,
        instance: GameInstanceRecord,
        game_dir: Path,
        repo_dir: Path,
        browser_profiles_dir: Path,
    ) -> None:
        (game_dir / "userdata").mkdir(parents=True, exist_ok=True)
        (game_dir / "configs").mkdir(parents=True, exist_ok=True)
        (game_dir / "logs").mkdir(parents=True, exist_ok=True)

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
                "ZZZ_HOST": "127.0.0.1",
                "ZZZ_PORT": str(instance.port),
                "ZZZ_ACCESS_TOKEN": instance.internal_token,
                "ZZZ_DATA_DIR": str(game_dir / "userdata"),
                "CGM_GAME_ID": self.spec.id,
            }
        )

        # Cloud ZZZ only supports native WebRTC transport (no public WebPC version).
        apply_transport_env(
            env,
            instance=instance,
            prefix="ZZZ",
            transport_mode="native",
            native_sidecar_url=native_sidecar_url,
            native_sidecar_token=native_sidecar_token,
        )
        env["ZZZ_NATIVE_SIDECAR_URL"] = native_sidecar_url or ""
        env["ZZZ_NATIVE_SIDECAR_TOKEN"] = native_sidecar_token or ""

        return apply_proxy_and_extra_env(
            env,
            settings=settings,
            instance=instance,
            protected_keys={"ZZZ_ACCESS_TOKEN", "ZZZ_TRANSPORT_MODE", "ZZZ_NATIVE_SIDECAR_URL", "ZZZ_NATIVE_SIDECAR_TOKEN"},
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

        raw_q_timeout = payload.get("max_queue_time")
        eff_q_timeout = int(raw_q_timeout) if raw_q_timeout is not None else int(task.timeout_sec or 0)

        if task.kind == "single_task":
            task_name = payload.get("task") or (payload.get("tasks") or ["one_dragon"])[0]
            body: dict[str, Any] = {
                "task": task_name,
                "account_tag": account_tag,
                "exit_browser_after": bool(payload.get("exit_browser_after", True)),
                "notify": bool(payload.get("notify", False)),
            }
            if eff_q_timeout > 0:
                body["max_queue_time"] = eff_q_timeout
            if "use_paid_time" in payload and payload.get("use_paid_time") is not None:
                body["use_paid_time"] = bool(payload["use_paid_time"])
            start_path = "/api/task/single"
        else:
            body = {
                "tasks": payload.get("tasks") or ["one_dragon"],
                "account_tag": account_tag,
                "exit_browser_after": bool(payload.get("exit_browser_after", True)),
                "notify": bool(payload.get("notify", False)),
            }
            if eff_q_timeout > 0:
                body["max_queue_time"] = eff_q_timeout
            if "use_paid_time" in payload and payload.get("use_paid_time") is not None:
                body["use_paid_time"] = bool(payload["use_paid_time"])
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
