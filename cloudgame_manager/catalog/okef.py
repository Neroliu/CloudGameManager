"""OK-EF (Arknights: Endfield / 明日方舟：终末地) headless cloud gaming adapter."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any

import httpx

from cloudgame_manager.catalog.base import GameAdapter, GameSpec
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
                    "安装 ok-script==2.0.22 (无 Windows 依赖)",
                    [
                        uv_bin,
                        "pip",
                        "install",
                        "--python",
                        str(venv_python),
                        "--no-deps",
                        *index_args,
                        "ok-script==2.0.22",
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
                    "安装 ok-script==2.0.22 (无 Windows 依赖)",
                    [
                        str(venv_python),
                        "-m",
                        "pip",
                        "install",
                        "--no-cache-dir",
                        "--no-deps",
                        *index_args,
                        "ok-script==2.0.22",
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
                "OKEF_HOST": "127.0.0.1",
                "OKEF_PORT": str(instance.port),
                "OKEF_ACCESS_TOKEN": instance.internal_token,
                "OKEF_HEADLESS": "true" if settings.browser_headless else "false",
                "OKEF_MUTE_AUDIO": "true" if settings.browser_mute_audio else "false",
                "OKEF_PROFILE_ROOT": str(browser_profiles_dir / self.spec.id),
                "CGM_GAME_ID": self.spec.id,
            }
        )
        if settings.browser_path:
            env["OKEF_BROWSER_PATH"] = settings.browser_path
        if instance.browser_mode == "cdp" and browser_cdp_url:
            env["OKEF_CDP_URL"] = browser_cdp_url
            env["CGM_BROWSER_CDP_URL"] = browser_cdp_url
            # When using shared CDP browser, avoid launching an isolated worker that kills browser processes
            env.setdefault("OKEF_ISOLATE_TASK_WORKER", "false")
        else:
            env.pop("OKEF_CDP_URL", None)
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
