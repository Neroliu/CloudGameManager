"""BetterGI (better-genshin-impact / 原神) headless cloud gaming adapter."""

from __future__ import annotations

import asyncio
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from cloudgame_manager.catalog.base import (
    GameAdapter,
    GameSpec,
    apply_proxy_and_extra_env,
    resolve_effective_browser_path,
)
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


def _has_dotnet10_sdk(dotnet_bin: str) -> bool:
    """Return True iff `dotnet --list-sdks` reports at least one .NET 10.x SDK."""
    try:
        proc = subprocess.run(
            [dotnet_bin, "--list-sdks"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            return False
        for line in proc.stdout.splitlines():
            ver = line.strip().split(" ", 1)[0]
            if ver.startswith("10."):
                return True
        return False
    except Exception:
        return False


def _build_release_download_script(url: str, dest_dir: Path) -> str:
    """Inline Python snippet downloading, verifying, and atomically swapping the BGI Headless archive."""
    return (
        "import os, shutil, tarfile, tempfile, urllib.request\n"
        f"url = {url!r}\n"
        f"dest = {str(dest_dir)!r}\n"
        "parent = os.path.dirname(os.path.abspath(dest))\n"
        "os.makedirs(parent, exist_ok=True)\n"
        "tmp = tempfile.NamedTemporaryFile(suffix='.tar.gz', delete=False)\n"
        "tmp_path = tmp.name\n"
        "tmp.close()\n"
        "staging = tempfile.mkdtemp(prefix='.bgi-bin-staging-', dir=parent)\n"
        "backup = dest + '.bak.' + str(os.getpid())\n"
        "swapped = False\n"
        "try:\n"
        "    print(f'Downloading BetterGI Headless release: {url}', flush=True)\n"
        "    req = urllib.request.Request(url, headers={'User-Agent': 'CloudGameManager'})\n"
        "    with urllib.request.urlopen(req, timeout=300) as r, open(tmp_path, 'wb') as f:\n"
        "        shutil.copyfileobj(r, f)\n"
        "    print('Extracting BetterGI Headless archive...', flush=True)\n"
        "    with tarfile.open(tmp_path, 'r:gz') as tf:\n"
        "        if hasattr(tarfile, 'data_filter'):\n"
        "            tf.extractall(staging, filter='data')\n"
        "        else:\n"
        "            tf.extractall(staging)\n"
        "    exe = os.path.join(staging, 'BetterGI.Headless')\n"
        "    dll = os.path.join(staging, 'BetterGI.Headless.dll')\n"
        "    if not os.path.isfile(exe) and not os.path.isfile(dll):\n"
        "        raise RuntimeError('BetterGI release archive missing BetterGI.Headless executable')\n"
        "    if os.path.isfile(exe):\n"
        "        os.chmod(exe, 0o755)\n"
        "    if os.path.exists(dest):\n"
        "        os.replace(dest, backup)\n"
        "    try:\n"
        "        os.replace(staging, dest)\n"
        "        swapped = True\n"
        "    except Exception:\n"
        "        if os.path.exists(backup) and not os.path.exists(dest):\n"
        "            os.replace(backup, dest)\n"
        "        raise\n"
        "    if os.path.exists(backup):\n"
        "        shutil.rmtree(backup, ignore_errors=True)\n"
        "    print(f'BetterGI Headless ready at {dest}', flush=True)\n"
        "finally:\n"
        "    if os.path.exists(tmp_path):\n"
        "        os.unlink(tmp_path)\n"
        "    if not swapped and os.path.exists(staging):\n"
        "        shutil.rmtree(staging, ignore_errors=True)\n"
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
        sync_submodules=False,
        runtime_type="dotnet",
        preferred_viewport=(1920, 1080),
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

        # 双模策略 1：本机/容器已安装 .NET 10 SDK 且存在无头工程源码时，直接从源码发布
        if dotnet_bin and csproj.is_file() and _has_dotnet10_sdk(dotnet_bin):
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

        # 双模策略 2：无 .NET 10 SDK 时（如轻量 CloudGameManager Docker 镜像），下载自包含 Linux Release 包
        arch = _detect_linux_arch()
        override_url = os.environ.get("BGI_RELEASE_ARCHIVE_URL", "").strip()
        if not override_url and arch != "x64":
            raise RuntimeError(
                f"BetterGI 预构建 Linux Release 仅支持 linux-x64，当前架构为 linux-{arch}；"
                "请安装 .NET 10 SDK 从源码构建，或通过 BGI_RELEASE_ARCHIVE_URL 指定自定义构建包。"
            )
        raw_url = override_url or DEFAULT_RELEASE_ARCHIVE_TEMPLATE.format(arch=arch)
        effective_url = _apply_mirror(raw_url, git_mirror_prefix)
        return [
            (
                f"下载并解压 BetterGI.Headless 预构建自包含运行时 (linux-{arch})",
                [sys.executable, "-c", _build_release_download_script(effective_url, bin_dir)],
            )
        ]

    def requires_repo_dir(
        self,
        *,
        instance: GameInstanceRecord,
        game_dir: Path,
        repo_dir: Path,
    ) -> bool:
        bin_dir = game_dir / "bin"
        if (bin_dir / "BetterGI.Headless").is_file() or (bin_dir / "BetterGI.Headless.dll").is_file():
            return False
        return True

    def resolve_launch_cwd(
        self,
        *,
        instance: GameInstanceRecord,
        game_dir: Path,
        repo_dir: Path,
    ) -> Path:
        bin_dir = game_dir / "bin"
        if (bin_dir / "BetterGI.Headless").is_file() or (bin_dir / "BetterGI.Headless.dll").is_file():
            return bin_dir
        return repo_dir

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

        # 仅当 bin 目录为真正自包含发布（存在 libhostfxr.so 或仅存在单文件二进制）时直接运行 apphost；
        # framework-dependent 发布（同时有 dll 但无 libhostfxr.so）优先通过 `dotnet <dll>` 启动，避免缺少 DOTNET_ROOT 崩溃。
        is_self_contained = (
            native_exe.is_file()
            and os.access(native_exe, os.X_OK)
            and ((bin_dir / "libhostfxr.so").is_file() or not dll_path.is_file())
        )
        if is_self_contained:
            return [str(native_exe), *common_args]

        dotnet_bin = shutil.which("dotnet") or "dotnet"
        if dll_path.is_file():
            return [dotnet_bin, str(dll_path), *common_args]

        if native_exe.is_file() and os.access(native_exe, os.X_OK):
            return [str(native_exe), *common_args]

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
        browser_login_cdp_url: str = "",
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
        dotnet_bin = shutil.which("dotnet")
        if dotnet_bin and not env.get("DOTNET_ROOT"):
            try:
                env["DOTNET_ROOT"] = str(Path(dotnet_bin).resolve().parent)
            except OSError:
                pass

        browser_path = resolve_effective_browser_path(settings)
        if browser_path:
            env["BGI_BROWSER_PATH"] = browser_path

        if instance.browser_mode == "cdp" and browser_cdp_url:
            env["BGI_CDP_URL"] = browser_cdp_url
            env["CGM_BROWSER_CDP_URL"] = browser_cdp_url
            env["BGI_LOGIN_CDP_URL"] = browser_login_cdp_url or ""
            env["CGM_LOGIN_BROWSER_CDP_URL"] = browser_login_cdp_url or ""
        else:
            env["BGI_CDP_URL"] = ""
            env["CGM_BROWSER_CDP_URL"] = ""
            env["BGI_LOGIN_CDP_URL"] = ""
            env["CGM_LOGIN_BROWSER_CDP_URL"] = ""

        return apply_proxy_and_extra_env(
            env,
            settings=settings,
            instance=instance,
            protected_keys={"BGI_ACCESS_TOKEN"},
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
            task_name = payload.get("task") or (payload.get("tasks") or ["one_dragon"])[0]
            body: dict[str, Any] = {
                "task": task_name,
                "account_tag": account_tag,
                "exit_browser_after": bool(payload.get("exit_browser_after", True)),
                "notify": bool(payload.get("notify", False)),
            }
            if payload.get("one_dragon_config"):
                body["one_dragon_config"] = str(payload["one_dragon_config"])
            if payload.get("parameters"):
                body["parameters"] = payload["parameters"]
            start_path = "/api/task/single"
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
            start_path = "/api/task/run"

        return await self._dispatch_and_poll_http_task(
            client=client,
            base_url=base_url,
            instance=instance,
            payload=payload,
            stop_event=stop_event,
            start_path=start_path,
            start_body=body,
            error_prefix="BetterGI 任务执行失败",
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
