"""BetterGI (better-genshin-impact / 原神) headless cloud gaming adapter."""

from __future__ import annotations

import asyncio
import os
import platform
import shutil
import sys
from pathlib import Path
from typing import Any

import httpx

from cloudgame_manager.catalog.base import GameAdapter, GameSpec
from cloudgame_manager.models import GameInstanceRecord, ManagerSettings, QueuedTask

DEFAULT_RELEASE_ARCHIVE_TEMPLATE = (
    "https://github.com/Neroliu/better-genshin-impact/releases/download/headless-latest/bgi-headless-linux-{arch}.tar.gz"
)


def _detect_linux_arch() -> str:
    machine = (platform.machine() or "").lower()
    if machine in ("aarch64", "arm64"):
        return "arm64"
    return "x64"


def _apply_mirror(url: str, mirror_prefix: str) -> str:
    prefix = (mirror_prefix or "").strip()
    if not prefix or not url.startswith("https://github.com/"):
        return url
    if not prefix.endswith("/"):
        prefix += "/"
    return prefix + url


def _build_release_download_script(url: str, dest_dir: Path) -> str:
    """Inline Python snippet downloading & extracting the self-contained BGI Headless archive."""
    return (
        "import os, shutil, tarfile, tempfile, urllib.request\n"
        f"url = {url!r}\n"
        f"dest = {str(dest_dir)!r}\n"
        "os.makedirs(dest, exist_ok=True)\n"
        "tmp = tempfile.NamedTemporaryFile(suffix='.tar.gz', delete=False)\n"
        "tmp_path = tmp.name\n"
        "tmp.close()\n"
        "try:\n"
        "    print(f'Downloading BetterGI Headless release: {url}', flush=True)\n"
        "    req = urllib.request.Request(url, headers={'User-Agent': 'CloudGameManager'})\n"
        "    with urllib.request.urlopen(req, timeout=300) as r, open(tmp_path, 'wb') as f:\n"
        "        shutil.copyfileobj(r, f)\n"
        "    print('Extracting BetterGI Headless archive...', flush=True)\n"
        "    with tarfile.open(tmp_path, 'r:gz') as tf:\n"
        "        if hasattr(tarfile, 'data_filter'):\n"
        "            tf.extractall(dest, filter='data')\n"
        "        else:\n"
        "            tf.extractall(dest)\n"
        "    exe = os.path.join(dest, 'BetterGI.Headless')\n"
        "    if os.path.isfile(exe):\n"
        "        os.chmod(exe, 0o755)\n"
        "    print(f'BetterGI Headless ready at {dest}', flush=True)\n"
        "finally:\n"
        "    if os.path.exists(tmp_path):\n"
        "        os.unlink(tmp_path)\n"
    )


class BgiAdapter(GameAdapter):
    """Dual-mode adapter for Neroliu/better-genshin-impact (.NET 10 Headless Cloud Gaming Server)."""

    spec = GameSpec(
        id="bgi",
        name="BetterGI Headless",
        game_name="原神 (Genshin Impact)",
        description="更好的原神无头云游戏自动化服务（原生 .NET 10 + 共享 Chromium CDP 1080P、米游社扫码登录、一条龙/体力计划/秘境/首领/地脉/Pulonia 任务计划与 Web 控制台）",
        default_repo_url="https://github.com/Neroliu/better-genshin-impact.git",
        default_branch="refactor/20260930",
        default_port=15078,
        health_path="/api/health",
        supports_cdp=True,
        supports_webui_proxy=True,
        tags=["原神", "米哈游云原神", ".NET 10", "扫码登录", "CDP共享浏览器"],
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
            "mcp",
        ],
        runtime_type="dotnet",
        docs_url="https://github.com/Neroliu/better-genshin-impact",
    )

    def build_install_commands(
        self,
        *,
        repo_dir: Path,
        venv_python: Path,
        use_uv: bool,
        pypi_index_url: str = "",
    ) -> list[tuple[str, list[str]]]:
        return self.build_runtime_install_commands(
            game_dir=repo_dir.parent,
            repo_dir=repo_dir,
            venv_python=venv_python,
            use_uv=use_uv,
            pypi_index_url=pypi_index_url,
        )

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
        bin_dir = game_dir / "bin"
        csproj = repo_dir / "BetterGenshinImpact.Headless" / "BetterGenshinImpact.Headless.csproj"
        dotnet_bin = shutil.which("dotnet")

        # 双模策略 1：本机/容器已安装 dotnet SDK 且存在无头工程源码时，直接从源码发布
        if dotnet_bin and csproj.is_file():
            return [
                (
                    "编译发布 BetterGI.Headless (.NET 10 源码构建)",
                    [
                        dotnet_bin,
                        "publish",
                        str(csproj),
                        "-c",
                        "Release",
                        "-o",
                        str(bin_dir),
                    ],
                )
            ]

        # 双模策略 2：无 dotnet SDK 时（如轻量 CloudGameManager Docker 镜像），下载自包含 Linux Release 包
        arch = _detect_linux_arch()
        raw_url = os.environ.get("BGI_RELEASE_ARCHIVE_URL", "").strip() or DEFAULT_RELEASE_ARCHIVE_TEMPLATE.format(
            arch=arch
        )
        effective_url = _apply_mirror(raw_url, git_mirror_prefix)
        return [
            (
                f"下载并解压 BetterGI.Headless 预构建自包含运行时 (linux-{arch})",
                [sys.executable, "-c", _build_release_download_script(effective_url, bin_dir)],
            )
        ]

    def post_install(
        self,
        *,
        instance: GameInstanceRecord,
        game_dir: Path,
        repo_dir: Path,
        browser_profiles_dir: Path,
    ) -> None:
        (game_dir / "bin").mkdir(parents=True, exist_ok=True)
        (game_dir / "userdata").mkdir(parents=True, exist_ok=True)
        (game_dir / "logs").mkdir(parents=True, exist_ok=True)
        (browser_profiles_dir / self.spec.id).mkdir(parents=True, exist_ok=True)

    def build_launch_command(
        self,
        *,
        instance: GameInstanceRecord,
        game_dir: Path,
        repo_dir: Path,
        venv_python: Path,
    ) -> list[str]:
        bin_dir = game_dir / "bin"
        native_exe = bin_dir / "BetterGI.Headless"
        dll_path = bin_dir / "BetterGI.Headless.dll"
        common_args = [
            "--serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(instance.port),
            "--data-dir",
            str(game_dir / "userdata"),
            "--logs-dir",
            str(game_dir / "logs"),
            "--no-scheduler",
        ]

        # 优先运行自包含二进制；若为 framework-dependent 发布则通过 dotnet 运行 dll
        if native_exe.is_file() and os.access(native_exe, os.X_OK):
            return [str(native_exe), *common_args]

        dotnet_bin = shutil.which("dotnet") or "dotnet"
        if dll_path.is_file():
            return [dotnet_bin, str(dll_path), *common_args]

        # 本地开发回退：尝试直接指向源码 Debug/Release 产物
        for cfg in ("Release", "Debug"):
            cand = repo_dir / "BetterGenshinImpact.Headless" / "bin" / cfg / "net10.0" / "BetterGI.Headless.dll"
            if cand.is_file():
                return [dotnet_bin, str(cand), *common_args]

        return [str(native_exe), *common_args]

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
                "BGI_HOST": "127.0.0.1",
                "BGI_PORT": str(instance.port),
                "BGI_ACCESS_TOKEN": instance.internal_token,
                "BGI_DATA_DIR": str(game_dir / "userdata"),
                "BGI_LOGS_DIR": str(game_dir / "logs"),
                "BGI_PROFILE_ROOT": str(browser_profiles_dir / self.spec.id),
                "BGI_HEADLESS": "true" if settings.browser_headless else "false",
                "BGI_MUTE_AUDIO": "true" if settings.browser_mute_audio else "false",
                "BGI_NO_SCHEDULER": "true",
                "DOTNET_EnableDiagnostics": "0",
                "CGM_GAME_ID": self.spec.id,
            }
        )
        if settings.browser_path:
            env["BGI_BROWSER_PATH"] = settings.browser_path

        if instance.browser_mode == "cdp" and browser_cdp_url:
            env["BGI_CDP_URL"] = browser_cdp_url
            env["CGM_BROWSER_CDP_URL"] = browser_cdp_url
        else:
            env.pop("BGI_CDP_URL", None)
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
            task_name = payload.get("task") or (payload.get("tasks") or ["one_dragon"])[0]
            body: dict[str, Any] = {
                "task": task_name,
                "account_tag": account_tag,
                "exit_browser_after": bool(payload.get("exit_browser_after", True)),
                "notify": bool(payload.get("notify", False)),
            }
            if payload.get("parameters"):
                body["parameters"] = payload["parameters"]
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
            body = {
                "account_tag": account_tag,
                "exit_browser_after": bool(payload.get("exit_browser_after", True)),
                "notify": bool(payload.get("notify", False)),
            }
            if payload.get("plan_id"):
                body["plan_id"] = str(payload["plan_id"])
            else:
                body["tasks"] = payload.get("tasks") or ["one_dragon"]
            if payload.get("one_dragon_config"):
                body["one_dragon_config"] = str(payload["one_dragon_config"])
            if payload.get("parameters"):
                body["parameters"] = payload["parameters"]
            start_resp = await client.post(f"{base_url}/api/task/run", json=body, headers=headers, timeout=30.0)

        start_json = start_resp.json()
        if start_resp.status_code >= 400 or not start_json.get("success", False):
            raise RuntimeError(start_json.get("message") or f"启动 BetterGI 任务失败 (HTTP {start_resp.status_code})")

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
                        raise RuntimeError(str(err_msg or f"BetterGI 任务执行失败 (exit_code={exit_code})"))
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
