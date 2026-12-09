"""March7thAssistant (崩坏：星穹铁道 / Honkai: Star Rail) headless cloud gaming adapter."""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from typing import Any

import httpx

from cloudgame_manager.catalog.base import GameAdapter, GameSpec
from cloudgame_manager.models import GameInstanceRecord, ManagerSettings, QueuedTask


def _detect_driver_path() -> str:
    for candidate in (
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
        if settings.browser_path:
            env["M7A_BROWSER_PATH"] = settings.browser_path
            env["MARCH7TH_BROWSER_PATH"] = settings.browser_path
        driver_path = _detect_driver_path()
        if driver_path:
            env["M7A_DRIVER_PATH"] = driver_path
            env["MARCH7TH_DRIVER_PATH"] = driver_path

        if instance.browser_mode == "cdp" and browser_cdp_url:
            env["M7A_CDP_URL"] = browser_cdp_url
            env["CGM_BROWSER_CDP_URL"] = browser_cdp_url
        else:
            env.pop("M7A_CDP_URL", None)
            env.pop("CGM_BROWSER_CDP_URL", None)

        if settings.http_proxy:
            env["HTTP_PROXY"] = settings.http_proxy
            env["http_proxy"] = settings.http_proxy
        if settings.https_proxy:
            env["HTTPS_PROXY"] = settings.https_proxy
            env["https_proxy"] = settings.https_proxy

        for k, v in (instance.extra_env or {}).items():
            if k:
                env[str(k)] = str(v)
        return env

    async def execute_queued_task(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        instance: GameInstanceRecord,
        task: QueuedTask,
        stop_event: asyncio.Event,
    ) -> dict[str, Any]:
        headers = self.auth_headers(instance)
        payload = dict(task.payload or {})
        account_tag = task.account_tag or payload.get("account_tag") or "default"

        if task.kind == "single_task":
            task_name = payload.get("task") or (payload.get("tasks") or ["main"])[0]
            body: dict[str, Any] = {
                "task": task_name,
                "account_tag": account_tag,
                "exit_browser_after": bool(payload.get("exit_browser_after", True)),
                "notify": bool(payload.get("notify", True)),
            }
            start_resp = await client.post(f"{base_url}/api/task/single", json=body, headers=headers, timeout=30.0)
        elif task.kind == "custom":
            method = str(payload.get("method", "POST")).upper()
            path = "/" + str(payload.get("path", "/api/task/run")).lstrip("/")
            req_body = payload.get("body")
            resp = await client.request(method, f"{base_url}{path}", json=req_body, headers=headers, timeout=60.0)
            data = (
                resp.json()
                if resp.headers.get("content-type", "").startswith("application/json")
                else {"text": resp.text}
            )
            if resp.status_code >= 400:
                raise RuntimeError(
                    data.get("message", f"HTTP {resp.status_code}") if isinstance(data, dict) else str(data)
                )
            return data
        else:
            workflow_name = str(payload.get("workflow_name") or "").strip()
            body = {
                "account_tag": account_tag,
                "exit_browser_after": bool(payload.get("exit_browser_after", True)),
                "notify": bool(payload.get("notify", True)),
            }
            if workflow_name:
                body["workflow_name"] = workflow_name
                if payload.get("workflow_step_path"):
                    body["workflow_step_path"] = str(payload["workflow_step_path"])
            else:
                body["tasks"] = payload.get("tasks") or ["main"]
            start_resp = await client.post(f"{base_url}/api/task/run", json=body, headers=headers, timeout=30.0)

        start_json = start_resp.json()
        if start_resp.status_code >= 400 or not start_json.get("success", False):
            raise RuntimeError(start_json.get("message") or f"启动任务失败 (HTTP {start_resp.status_code})")

        poll_interval = float(payload.get("poll_interval", 2.0))
        last_status: dict[str, Any] = start_json.get("data") or {}
        while True:
            if stop_event.is_set():
                await self.abort_running_task(client=client, base_url=base_url, instance=instance)
                return {"aborted": True, "status": last_status}
            await asyncio.sleep(poll_interval)
            if stop_event.is_set():
                await self.abort_running_task(client=client, base_url=base_url, instance=instance)
                return {"aborted": True, "status": last_status}

            st_resp = await client.get(f"{base_url}/api/task/status", headers=headers, timeout=15.0)
            st_json = st_resp.json()
            data = st_json.get("data") if isinstance(st_json, dict) else {}
            if isinstance(data, dict):
                last_status = data
                if not data.get("running", False):
                    err_msg = data.get("last_error") or data.get("error")
                    exit_code = data.get("last_exit_code")
                    if exit_code not in (None, 0) or err_msg:
                        raise RuntimeError(str(err_msg or f"任务执行失败 (exit_code={exit_code})"))
                    return data

    async def abort_running_task(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        instance: GameInstanceRecord,
    ) -> None:
        headers = self.auth_headers(instance)
        try:
            await client.post(f"{base_url}/api/task/stop", json={}, headers=headers, timeout=10.0)
        except Exception:
            pass
