"""Asynchronous game installer / updater / uninstaller with isolated venvs and SSE job logs."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from cloudgame_manager.catalog import GameCatalog
from cloudgame_manager.config import ManagerConfig, sanitize_account_tag
from cloudgame_manager.logging_setup import LogManager
from cloudgame_manager.models import GameInstanceRecord, JobRecord, utc_now_iso, validate_transport_mode
from cloudgame_manager.storage import InstanceStore, SettingsStore

logger = logging.getLogger("cloudgame_manager.installer")


class InstallerError(RuntimeError):
    """Error during game install / update / uninstall."""


def resolve_venv_python(venv_dir: Path) -> Path:
    if sys.platform == "win32":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def apply_git_mirror(repo_url: str, mirror_prefix: str) -> str:
    prefix = mirror_prefix.strip()
    if not prefix or not repo_url.startswith("https://github.com/"):
        return repo_url
    if not prefix.endswith("/"):
        prefix += "/"
    return prefix + repo_url


def _git_mirror_config_args(mirror_prefix: str) -> list[str]:
    prefix = (mirror_prefix or "").strip()
    if not prefix:
        return []
    if not prefix.endswith("/"):
        prefix += "/"
    return ["-c", f"url.{prefix}https://github.com/.insteadOf=https://github.com/"]


def _dir_uses_git_lfs(target_dir: Path) -> bool:
    gitattributes = target_dir / ".gitattributes"
    if not gitattributes.is_file():
        return False
    try:
        return "filter=lfs" in gitattributes.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False


class GameInstaller:
    """Manages background install/update/reinstall/uninstall jobs with per-game locking."""

    def __init__(
        self,
        config: ManagerConfig,
        catalog: GameCatalog,
        settings_store: SettingsStore,
        instance_store: InstanceStore,
        log_manager: LogManager,
        *,
        stop_game_callback: Callable[[str], Awaitable[Any]] | None = None,
        is_running_callback: Callable[[str], bool] | None = None,
        start_game_callback: Callable[[str], Awaitable[Any]] | None = None,
    ):
        self.config = config
        self.catalog = catalog
        self.settings_store = settings_store
        self.instance_store = instance_store
        self.log_manager = log_manager
        self._stop_game_callback = stop_game_callback
        self._is_running_callback = is_running_callback
        self._start_game_callback = start_game_callback

        self._game_locks: dict[str, asyncio.Lock] = {}
        self._jobs: dict[str, JobRecord] = {}
        self._job_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_job_by_game: dict[str, str] = {}
        self._max_completed_jobs: int = 50

    def _lock_for(self, game_id: str) -> asyncio.Lock:
        lock = self._game_locks.get(game_id)
        if lock is None:
            lock = asyncio.Lock()
            self._game_locks[game_id] = lock
        return lock

    def get_job(self, job_id: str) -> JobRecord | None:
        return self._jobs.get(job_id)

    def get_active_job_for_game(self, game_id: str) -> JobRecord | None:
        jid = self._active_job_by_game.get(game_id)
        if not jid:
            return None
        job = self._jobs.get(jid)
        if job and job.status in ("pending", "running"):
            return job
        return None

    def list_jobs(self, *, game_id: str = "", limit: int = 50) -> list[dict[str, Any]]:
        items = list(self._jobs.values())
        if game_id:
            items = [j for j in items if j.game_id == game_id]
        items.sort(key=lambda j: j.started_at, reverse=True)
        return [j.to_dict() for j in items[:limit]]

    def job_channel(self, job_id: str) -> str:
        return f"job:{job_id}"

    def _finalize_job_resources(self, job: JobRecord) -> None:
        """Close completed job's RotatingFileHandler FD, drop finished Task ref, and bound job history."""
        if self._active_job_by_game.get(job.game_id) == job.job_id:
            self._active_job_by_game.pop(job.game_id, None)
        self._job_tasks.pop(job.job_id, None)
        self.log_manager.close_channel(self.job_channel(job.job_id), drop_buffer=False)
        self._prune_completed_jobs()

    def _prune_completed_jobs(self) -> None:
        completed = [
            (jid, rec)
            for jid, rec in self._jobs.items()
            if rec.status not in ("pending", "running")
        ]
        excess = len(completed) - self._max_completed_jobs
        if excess <= 0:
            return
        completed.sort(key=lambda pair: (pair[1].finished_at or pair[1].started_at or ""))
        for old_jid, _ in completed[:excess]:
            self._jobs.pop(old_jid, None)
            self._job_tasks.pop(old_jid, None)
            self.log_manager.close_channel(self.job_channel(old_jid), drop_buffer=True)

    def _emit_job_log(self, job: JobRecord, message: str, *, level: str = "INFO") -> None:
        log_path = Path(job.log_file) if job.log_file else (self.config.job_logs_dir / f"{job.job_id}.log")
        self.log_manager.write_channel_line(
            self.job_channel(job.job_id),
            message,
            level=level,
            logger_name=f"installer.{job.game_id}",
            file_path=log_path,
        )

    def _build_cmd_env(self) -> dict[str, str]:
        env = dict(os.environ)
        settings = self.settings_store.get()
        if settings.http_proxy:
            env["HTTP_PROXY"] = settings.http_proxy
            env["http_proxy"] = settings.http_proxy
        if settings.https_proxy:
            env["HTTPS_PROXY"] = settings.https_proxy
            env["https_proxy"] = settings.https_proxy
        env["PYTHONUNBUFFERED"] = "1"
        return env

    async def _run_command(
        self,
        job: JobRecord,
        cmd: list[str],
        *,
        cwd: Path | None = None,
    ) -> tuple[int, str]:
        self._emit_job_log(job, f"$ {' '.join(cmd)}")
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd) if cwd else None,
            env=self._build_cmd_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            limit=1024 * 1024,
        )
        tail_lines: list[str] = []
        assert proc.stdout is not None
        while True:
            try:
                raw = await proc.stdout.readline()
            except ValueError as err:
                self._emit_job_log(job, f"[truncated oversized output line: {err}]", level="WARNING")
                continue
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if line:
                self._emit_job_log(job, line)
                tail_lines.append(line)
                if len(tail_lines) > 30:
                    tail_lines.pop(0)
        rc = await proc.wait()
        return rc, "\n".join(tail_lines)

    async def _sync_origin_remote(self, job: JobRecord, git_bin: str, repo_dir: Path, effective_url: str) -> None:
        if not effective_url:
            return
        rc, tail = await self._run_command(
            job,
            [git_bin, "-C", str(repo_dir), "remote", "set-url", "origin", effective_url],
        )
        if rc != 0:
            self._emit_job_log(job, f"更新 origin 远程地址失败（继续使用现有 remote）: {tail}", level="WARNING")

    async def _sync_git_lfs(
        self,
        job: JobRecord,
        git_bin: str,
        repo_dir: Path,
        *,
        mirror_prefix: str = "",
        submodule_paths: list[str] | None = None,
    ) -> None:
        candidate_dirs: list[Path] = [repo_dir]
        for sub in submodule_paths or []:
            cleaned = sub.strip()
            if cleaned:
                sub_dir = repo_dir / cleaned
                if sub_dir not in candidate_dirs:
                    candidate_dirs.append(sub_dir)

        lfs_dirs = [d for d in candidate_dirs if d.is_dir() and _dir_uses_git_lfs(d)]
        if not lfs_dirs:
            return
        if not shutil.which("git-lfs"):
            raise InstallerError("检测到仓库依赖 Git LFS 大文件，但系统未安装 git-lfs，请先安装 git-lfs")

        mirror_args = _git_mirror_config_args(mirror_prefix)
        for lfs_dir in lfs_dirs:
            self._emit_job_log(job, f"拉取 Git LFS 资源 ({lfs_dir.name})...")
            rc, tail = await self._run_command(
                job,
                [git_bin, "-C", str(lfs_dir), *mirror_args, "lfs", "pull"],
            )
            if rc != 0:
                raise InstallerError(f"git lfs pull 失败 ({lfs_dir.name}): {tail}")

    async def _sync_submodules(
        self,
        job: JobRecord,
        git_bin: str,
        repo_dir: Path,
        *,
        mirror_prefix: str = "",
        submodule_paths: list[str] | None = None,
    ) -> None:
        if not (repo_dir / ".gitmodules").is_file():
            return
        targets = [p.strip() for p in (submodule_paths or []) if p and p.strip()]
        path_args = ["--", *targets] if targets else []
        self._emit_job_log(
            job,
            f"检测到 .gitmodules，开始同步 Git 子模块 ({', '.join(targets) if targets else '全部'})...",
        )
        rc, tail = await self._run_command(
            job, [git_bin, "-C", str(repo_dir), "submodule", "sync", "--recursive", *path_args]
        )
        if rc != 0:
            raise InstallerError(f"git submodule sync 失败: {tail}")

        mirror_args = _git_mirror_config_args(mirror_prefix)

        rc, tail = await self._run_command(
            job,
            [
                git_bin,
                "-C",
                str(repo_dir),
                *mirror_args,
                "submodule",
                "update",
                "--init",
                "--recursive",
                "--depth",
                "1",
                *path_args,
            ],
        )
        if rc != 0:
            self._emit_job_log(job, "浅克隆子模块失败，回退完整深度拉取子模块...")
            rc, tail = await self._run_command(
                job,
                [
                    git_bin,
                    "-C",
                    str(repo_dir),
                    *mirror_args,
                    "submodule",
                    "update",
                    "--init",
                    "--recursive",
                    *path_args,
                ],
            )
            if rc != 0:
                raise InstallerError(f"git submodule update 失败: {tail}")

    async def _read_git_sha(self, repo_dir: Path, *, ref: str = "HEAD") -> str:
        git_bin = shutil.which("git")
        if not git_bin or not (repo_dir / ".git").exists():
            return ""
        try:
            proc = await asyncio.create_subprocess_exec(
                git_bin,
                "-C",
                str(repo_dir),
                "rev-parse",
                "--short",
                ref,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await proc.communicate()
            return out.decode("utf-8", errors="replace").strip() if proc.returncode == 0 else ""
        except Exception:
            return ""

    async def _fetch_and_reset_branch(
        self,
        job: JobRecord,
        git_bin: str,
        repo_dir: Path,
        branch: str,
        effective_url: str,
    ) -> tuple[str, str]:
        """Fetch an explicit branch refspec safely on shallow/single-branch clones and reset HEAD to FETCH_HEAD."""
        target_branch = (branch or "main").strip()
        old_sha = await self._read_git_sha(repo_dir)
        await self._sync_origin_remote(job, git_bin, repo_dir, effective_url)

        refspec = f"+refs/heads/{target_branch}:refs/remotes/origin/{target_branch}"
        rc, tail = await self._run_command(
            job,
            [git_bin, "-C", str(repo_dir), "fetch", "--no-tags", "--depth", "1", "origin", refspec],
        )
        if rc != 0:
            raise InstallerError(f"git fetch 失败: {tail}")

        fetched_sha = await self._read_git_sha(repo_dir, ref="FETCH_HEAD")
        if not fetched_sha:
            raise InstallerError(f"git fetch 后无法解析 FETCH_HEAD ({target_branch})")

        rc, tail = await self._run_command(
            job,
            [git_bin, "-C", str(repo_dir), "checkout", "-B", target_branch, "FETCH_HEAD", "--force"],
        )
        if rc != 0:
            raise InstallerError(f"git checkout 失败: {tail}")

        rc, tail = await self._run_command(
            job,
            [git_bin, "-C", str(repo_dir), "reset", "--hard", "FETCH_HEAD"],
        )
        if rc != 0:
            raise InstallerError(f"git reset 失败: {tail}")

        new_sha = await self._read_git_sha(repo_dir)
        if not new_sha or new_sha != fetched_sha:
            raise InstallerError(
                f"更新后 HEAD ({new_sha or 'unknown'}) 与远程 FETCH_HEAD ({fetched_sha}) 不一致，请检查仓库状态或执行重装"
            )

        if old_sha and old_sha != new_sha:
            self._emit_job_log(job, f"仓库代码已更新 ({target_branch}): {old_sha} -> {new_sha}")
        else:
            self._emit_job_log(job, f"仓库代码已是最新 ({target_branch}): {new_sha}")
        return old_sha, new_sha

    def start_install(
        self,
        game_id: str,
        *,
        install_mode: str = "git",
        repo_url: str = "",
        branch: str = "",
        local_source_path: str = "",
        port: int | None = None,
        auto_start: bool = False,
        auto_restart: bool = False,
        auto_wake: bool = True,
        browser_mode: str = "cdp",
        transport_mode: str = "browser",
        skip_deps: bool = False,
        reinstall: bool = False,
    ) -> JobRecord:
        adapter = self.catalog.get(game_id)
        if adapter is None:
            raise InstallerError(f"不支持的游戏项目: {game_id}")
        active = self.get_active_job_for_game(game_id)
        if active is not None:
            raise InstallerError(f"游戏 {game_id} 正在执行 {active.action} 任务 ({active.job_id})，请稍候")

        try:
            normalized_transport_mode = validate_transport_mode(transport_mode)
        except ValueError as err:
            raise InstallerError(str(err)) from err

        if port is not None:
            cur_settings = self.settings_store.get()
            reserved_ports = {
                self.config.port,
                cur_settings.browser_cdp_port,
                cur_settings.login_browser_cdp_port,
                cur_settings.native_sidecar_port,
            }
            try:
                self.instance_store.validate_port(port, exclude_game_id=game_id, reserved_ports=reserved_ports)
            except ValueError as err:
                raise InstallerError(str(err)) from err

        action = "reinstall" if reinstall else "install"
        job_id = uuid.uuid4().hex[:12]
        log_file = str(self.config.job_logs_dir / f"{job_id}.log")
        job = JobRecord(job_id=job_id, game_id=game_id, action=action, status="pending", stage="queued", log_file=log_file)
        self._jobs[job_id] = job
        self._active_job_by_game[game_id] = job_id

        task = asyncio.create_task(
            self._run_install_job(
                job,
                install_mode=install_mode,
                repo_url=repo_url or adapter.spec.default_repo_url,
                branch=branch or adapter.spec.default_branch,
                local_source_path=local_source_path,
                port=port,
                auto_start=auto_start,
                auto_restart=auto_restart,
                auto_wake=auto_wake,
                browser_mode=browser_mode,
                transport_mode=normalized_transport_mode,
                skip_deps=skip_deps,
                reinstall=reinstall,
            ),
            name=f"InstallJob-{game_id}-{job_id}",
        )
        self._job_tasks[job_id] = task
        return job

    def start_update(self, game_id: str, *, skip_deps: bool = False) -> JobRecord:
        adapter = self.catalog.get(game_id)
        if adapter is None:
            raise InstallerError(f"不支持的游戏项目: {game_id}")
        existing = self.instance_store.get(game_id)
        if existing is None or not existing.installed:
            raise InstallerError(f"游戏 {game_id} 尚未安装，无法更新")
        active = self.get_active_job_for_game(game_id)
        if active is not None:
            raise InstallerError(f"游戏 {game_id} 正在执行 {active.action} 任务 ({active.job_id})，请稍候")

        job_id = uuid.uuid4().hex[:12]
        log_file = str(self.config.job_logs_dir / f"{job_id}.log")
        job = JobRecord(job_id=job_id, game_id=game_id, action="update", status="pending", stage="queued", log_file=log_file)
        self._jobs[job_id] = job
        self._active_job_by_game[game_id] = job_id

        task = asyncio.create_task(
            self._run_update_job(job, existing, skip_deps=skip_deps),
            name=f"UpdateJob-{game_id}-{job_id}",
        )
        self._job_tasks[job_id] = task
        return job

    def start_uninstall(self, game_id: str, *, keep_data: bool = True) -> JobRecord:
        existing = self.instance_store.get(game_id)
        if existing is None:
            raise InstallerError(f"游戏 {game_id} 未安装")
        active = self.get_active_job_for_game(game_id)
        if active is not None:
            raise InstallerError(f"游戏 {game_id} 正在执行 {active.action} 任务 ({active.job_id})，请稍候")

        job_id = uuid.uuid4().hex[:12]
        log_file = str(self.config.job_logs_dir / f"{job_id}.log")
        job = JobRecord(
            job_id=job_id, game_id=game_id, action="uninstall", status="pending", stage="queued", log_file=log_file
        )
        self._jobs[job_id] = job
        self._active_job_by_game[game_id] = job_id

        task = asyncio.create_task(
            self._run_uninstall_job(job, existing, keep_data=keep_data),
            name=f"UninstallJob-{game_id}-{job_id}",
        )
        self._job_tasks[job_id] = task
        return job

    async def wait_for_job(self, job_id: str) -> JobRecord:
        task = self._job_tasks.get(job_id)
        if task is not None:
            await task
        job = self._jobs.get(job_id)
        if job is None:
            raise InstallerError(f"任务不存在: {job_id}")
        return job

    async def _run_install_job(
        self,
        job: JobRecord,
        *,
        install_mode: str,
        repo_url: str,
        branch: str,
        local_source_path: str,
        port: int | None,
        auto_start: bool,
        auto_restart: bool,
        auto_wake: bool,
        browser_mode: str,
        transport_mode: str = "browser",
        skip_deps: bool,
        reinstall: bool,
    ) -> None:
        adapter = self.catalog.get(job.game_id)
        assert adapter is not None
        lock = self._lock_for(job.game_id)
        async with lock:
            job.status = "running"
            try:
                if self._stop_game_callback is not None:
                    job.stage = "停止运行中的旧进程"
                    job.progress = 5
                    await self._stop_game_callback(job.game_id)

                game_dir = self.config.game_dir(job.game_id)
                game_dir.mkdir(parents=True, exist_ok=True)
                venv_dir = game_dir / "venv"

                if reinstall and venv_dir.exists():
                    self._emit_job_log(job, f"重装模式：清理旧虚拟环境 {venv_dir}")
                    shutil.rmtree(venv_dir, ignore_errors=True)
                bin_dir = game_dir / "bin"
                if reinstall and adapter.spec.runtime_type != "python" and bin_dir.exists():
                    self._emit_job_log(job, f"重装模式：清理旧运行时目录 {bin_dir}")
                    shutil.rmtree(bin_dir, ignore_errors=True)

                # Step 1: Prepare source code
                if install_mode == "local":
                    job.stage = "校验本地源码目录"
                    job.progress = 15
                    src_path = Path(local_source_path).expanduser().resolve()
                    if not src_path.is_dir():
                        raise InstallerError(f"本地源码目录不存在: {src_path}")
                    repo_dir = src_path
                    self._emit_job_log(job, f"使用本地源码目录: {repo_dir}")
                else:
                    job.stage = "克隆项目仓库"
                    job.progress = 15
                    repo_dir = game_dir / "repo"
                    git_bin = shutil.which("git")
                    if not git_bin:
                        raise InstallerError("未找到 git 命令，请先安装 git")
                    mirror_prefix = self.settings_store.get().git_mirror_prefix
                    effective_url = apply_git_mirror(repo_url, mirror_prefix)
                    if reinstall and repo_dir.exists():
                        self._emit_job_log(job, f"重装模式：清理旧仓库目录 {repo_dir}")
                        shutil.rmtree(repo_dir, ignore_errors=True)
                    if (repo_dir / ".git").exists():
                        self._emit_job_log(job, f"仓库已存在，同步远程地址并拉取最新代码 ({branch})...")
                        await self._fetch_and_reset_branch(job, git_bin, repo_dir, branch, effective_url)
                    else:
                        if repo_dir.exists():
                            shutil.rmtree(repo_dir, ignore_errors=True)
                        rc, tail = await self._run_command(
                            job,
                            [git_bin, "clone", "--depth", "1", "--branch", branch, effective_url, str(repo_dir)],
                        )
                        if rc != 0:
                            raise InstallerError(f"git clone 失败: {tail}")

                    synced_submodules: list[str] = []
                    if (repo_dir / ".gitmodules").is_file() and (
                        adapter.spec.sync_submodules or bool(adapter.spec.submodule_paths)
                    ):
                        job.stage = "同步 Git 子模块"
                        job.progress = 25
                        await self._sync_submodules(
                            job,
                            git_bin,
                            repo_dir,
                            mirror_prefix=mirror_prefix,
                            submodule_paths=adapter.spec.submodule_paths,
                        )
                        synced_submodules = list(adapter.spec.submodule_paths)

                    await self._sync_git_lfs(
                        job,
                        git_bin,
                        repo_dir,
                        mirror_prefix=mirror_prefix,
                        submodule_paths=synced_submodules,
                    )

                commit_sha = await self._read_git_sha(repo_dir)

                # Step 2: Create isolated virtual environment (Python backends only)
                use_uv = shutil.which("uv") is not None
                venv_python = resolve_venv_python(venv_dir)
                if adapter.spec.runtime_type == "python":
                    job.stage = "创建独立 Python 虚拟环境"
                    job.progress = 35
                    if not venv_python.is_file():
                        if use_uv:
                            rc, tail = await self._run_command(
                                job, [shutil.which("uv") or "uv", "venv", str(venv_dir), "--python", sys.executable]
                            )
                        else:
                            rc, tail = await self._run_command(job, [sys.executable, "-m", "venv", str(venv_dir)])
                        if rc != 0 or not venv_python.is_file():
                            raise InstallerError(f"创建虚拟环境失败: {tail}")
                    else:
                        self._emit_job_log(job, f"复用已存在的虚拟环境: {venv_dir}")
                else:
                    job.stage = f"准备 {adapter.spec.runtime_type} 原生运行环境"
                    job.progress = 35
                    self._emit_job_log(job, f"非 Python 运行时 ({adapter.spec.runtime_type})，跳过 Python 虚拟环境创建")

                # Step 3: Install dependencies / build or fetch runtime binary
                if not skip_deps:
                    mgr_settings = self.settings_store.get()
                    steps = adapter.build_runtime_install_commands(
                        game_dir=game_dir,
                        repo_dir=repo_dir,
                        venv_python=venv_python,
                        use_uv=use_uv,
                        pypi_index_url=mgr_settings.pypi_index_url,
                        git_mirror_prefix=mgr_settings.git_mirror_prefix,
                    )
                    total = max(1, len(steps))
                    for idx, (label, cmd) in enumerate(steps):
                        job.stage = label
                        job.progress = 45 + int((idx / total) * 40)
                        rc, tail = await self._run_command(job, cmd, cwd=repo_dir)
                        if rc != 0:
                            raise InstallerError(f"{label} 失败 (exit={rc}): {tail}")
                else:
                    self._emit_job_log(job, "已跳过依赖安装步骤 (skip_deps=true)")

                # Step 4: Persist record & run post-install hook
                job.stage = "初始化配置与持久化状态"
                job.progress = 90
                existing = self.instance_store.get(job.game_id)
                cur_settings = self.settings_store.get()
                reserved_ports = {
                    self.config.port,
                    cur_settings.browser_cdp_port,
                    cur_settings.login_browser_cdp_port,
                    cur_settings.native_sidecar_port,
                }
                assigned_port = (
                    port
                    or (existing.port if existing and existing.port else None)
                    or self.instance_store.allocate_port(adapter.spec.default_port, reserved_ports=reserved_ports)
                )
                internal_token = (
                    existing.internal_token
                    if existing and existing.internal_token
                    else secrets.token_urlsafe(24)
                )
                self.log_manager.register_secret(internal_token)

                now = utc_now_iso()
                record = GameInstanceRecord(
                    game_id=job.game_id,
                    installed=True,
                    install_mode=install_mode,
                    repo_url=repo_url,
                    branch=branch,
                    commit_sha=commit_sha,
                    local_source_path=str(repo_dir) if install_mode == "local" else "",
                    port=assigned_port,
                    internal_token=internal_token,
                    auto_start=auto_start if existing is None else existing.auto_start,
                    auto_restart=auto_restart if existing is None else existing.auto_restart,
                    auto_wake=auto_wake if existing is None else existing.auto_wake,
                    browser_mode=browser_mode or (existing.browser_mode if existing else "cdp"),
                    transport_mode=validate_transport_mode(
                        transport_mode or (existing.transport_mode if existing else "browser")
                    ),
                    extra_env=dict(existing.extra_env) if existing else {},
                    installed_at=existing.installed_at if existing else now,
                    updated_at=now,
                )
                adapter.post_install(
                    instance=record,
                    game_dir=game_dir,
                    repo_dir=repo_dir,
                    browser_profiles_dir=self.config.browser_profiles_dir,
                )
                self.instance_store.upsert(record)

                job.stage = "安装完成"
                job.progress = 100
                job.status = "succeeded"
                job.finished_at = utc_now_iso()
                self._emit_job_log(job, f"游戏 {job.game_id} 安装完成 (port={assigned_port}, commit={commit_sha or 'n/a'})")
                logger.info("Install job %s for %s succeeded", job.job_id, job.game_id)
            except Exception as err:
                job.status = "failed"
                job.error = str(err)
                job.finished_at = utc_now_iso()
                self._emit_job_log(job, f"安装失败: {err}", level="ERROR")
                logger.exception("Install job %s for %s failed", job.job_id, job.game_id)
            finally:
                self._finalize_job_resources(job)

    async def _run_update_job(
        self,
        job: JobRecord,
        existing: GameInstanceRecord,
        *,
        skip_deps: bool,
    ) -> None:
        adapter = self.catalog.get(job.game_id)
        assert adapter is not None
        lock = self._lock_for(job.game_id)
        async with lock:
            job.status = "running"
            try:
                was_running = (
                    bool(self._is_running_callback(job.game_id))
                    if self._is_running_callback is not None
                    else False
                )
                if self._stop_game_callback is not None:
                    job.stage = "停止运行中的进程"
                    job.progress = 10
                    await self._stop_game_callback(job.game_id)

                game_dir = self.config.game_dir(job.game_id)
                venv_dir = game_dir / "venv"
                venv_python = resolve_venv_python(venv_dir)
                old_sha = existing.commit_sha

                if existing.install_mode == "local":
                    repo_dir = Path(existing.local_source_path).resolve()
                    self._emit_job_log(job, f"本地源码模式，跳过 git pull ({repo_dir})")
                else:
                    repo_dir = game_dir / "repo"
                    git_bin = shutil.which("git")
                    if not git_bin:
                        raise InstallerError("未找到 git 命令")
                    if not (repo_dir / ".git").exists():
                        raise InstallerError(f"仓库目录缺少 .git ({repo_dir})，请执行重装")
                    job.stage = "拉取最新代码"
                    job.progress = 25
                    mirror_prefix = self.settings_store.get().git_mirror_prefix
                    target_branch = (existing.branch or adapter.spec.default_branch or "main").strip()
                    effective_url = apply_git_mirror(
                        existing.repo_url or adapter.spec.default_repo_url,
                        mirror_prefix,
                    )
                    old_sha, _new_sha = await self._fetch_and_reset_branch(
                        job, git_bin, repo_dir, target_branch, effective_url
                    )

                    synced_submodules: list[str] = []
                    if (repo_dir / ".gitmodules").is_file() and (
                        adapter.spec.sync_submodules or bool(adapter.spec.submodule_paths)
                    ):
                        job.stage = "同步 Git 子模块"
                        job.progress = 35
                        await self._sync_submodules(
                            job,
                            git_bin,
                            repo_dir,
                            mirror_prefix=mirror_prefix,
                            submodule_paths=adapter.spec.submodule_paths,
                        )
                        synced_submodules = list(adapter.spec.submodule_paths)

                    await self._sync_git_lfs(
                        job,
                        git_bin,
                        repo_dir,
                        mirror_prefix=mirror_prefix,
                        submodule_paths=synced_submodules,
                    )

                if not skip_deps:
                    use_uv = shutil.which("uv") is not None
                    mgr_settings = self.settings_store.get()
                    bin_dir = game_dir / "bin"
                    bin_backup = game_dir / "bin.prev"
                    backed_up_bin = False
                    if adapter.spec.runtime_type != "python" and bin_dir.exists():
                        if bin_backup.exists():
                            shutil.rmtree(bin_backup, ignore_errors=True)
                        self._emit_job_log(job, f"更新非 Python 运行时：暂存旧目录 {bin_dir} 以便原子替换")
                        os.replace(bin_dir, bin_backup)
                        backed_up_bin = True

                    try:
                        steps = adapter.build_runtime_install_commands(
                            game_dir=game_dir,
                            repo_dir=repo_dir,
                            venv_python=venv_python,
                            use_uv=use_uv,
                            pypi_index_url=mgr_settings.pypi_index_url,
                            git_mirror_prefix=mgr_settings.git_mirror_prefix,
                        )
                        total = max(1, len(steps))
                        for idx, (label, cmd) in enumerate(steps):
                            job.stage = label
                            job.progress = 45 + int((idx / total) * 45)
                            rc, tail = await self._run_command(job, cmd, cwd=repo_dir)
                            if rc != 0:
                                raise InstallerError(f"{label} 失败: {tail}")
                    except Exception:
                        if backed_up_bin and bin_backup.exists():
                            if bin_dir.exists():
                                shutil.rmtree(bin_dir, ignore_errors=True)
                            os.replace(bin_backup, bin_dir)
                        raise
                    else:
                        if backed_up_bin and bin_backup.exists():
                            shutil.rmtree(bin_backup, ignore_errors=True)

                existing.commit_sha = await self._read_git_sha(repo_dir)
                existing.updated_at = utc_now_iso()
                adapter.post_install(
                    instance=existing,
                    game_dir=game_dir,
                    repo_dir=repo_dir,
                    browser_profiles_dir=self.config.browser_profiles_dir,
                )
                self.instance_store.upsert(existing)

                if was_running and self._start_game_callback is not None:
                    job.stage = "重启已更新的游戏进程"
                    job.progress = 95
                    self._emit_job_log(job, f"更新前 {job.game_id} 正在运行，正在使用新代码重启进程...")
                    try:
                        await self._start_game_callback(job.game_id)
                        self._emit_job_log(job, f"游戏 {job.game_id} 已使用新代码重启并就绪")
                    except Exception as restart_err:
                        self._emit_job_log(
                            job,
                            f"代码更新已完成，但自动重启 {job.game_id} 失败（请检查进程日志后手动启动）: {restart_err}",
                            level="WARNING",
                        )
                        logger.warning("Post-update restart failed for %s: %s", job.game_id, restart_err)

                job.stage = "更新完成"
                job.progress = 100
                job.status = "succeeded"
                job.finished_at = utc_now_iso()
                sha_note = (
                    f"{old_sha} -> {existing.commit_sha or 'n/a'}"
                    if old_sha and existing.commit_sha and old_sha != existing.commit_sha
                    else (existing.commit_sha or "n/a")
                )
                self._emit_job_log(job, f"游戏 {job.game_id} 更新完成 (commit={sha_note})")
            except Exception as err:
                job.status = "failed"
                job.error = str(err)
                job.finished_at = utc_now_iso()
                self._emit_job_log(job, f"更新失败: {err}", level="ERROR")
                logger.exception("Update job %s for %s failed", job.job_id, job.game_id)
            finally:
                self._finalize_job_resources(job)

    async def _run_uninstall_job(
        self,
        job: JobRecord,
        existing: GameInstanceRecord,
        *,
        keep_data: bool,
    ) -> None:
        lock = self._lock_for(job.game_id)
        async with lock:
            job.status = "running"
            try:
                if self._stop_game_callback is not None:
                    job.stage = "停止进程"
                    job.progress = 20
                    await self._stop_game_callback(job.game_id)

                game_dir = self.config.game_dir(job.game_id)
                job.stage = "清理虚拟环境与源码"
                job.progress = 60
                venv_dir = game_dir / "venv"
                if venv_dir.exists():
                    shutil.rmtree(venv_dir, ignore_errors=True)
                bin_dir = game_dir / "bin"
                if bin_dir.exists():
                    shutil.rmtree(bin_dir, ignore_errors=True)
                if existing.install_mode != "local":
                    repo_dir = game_dir / "repo"
                    if repo_dir.exists():
                        shutil.rmtree(repo_dir, ignore_errors=True)

                if not keep_data:
                    job.stage = "清理配置、日志与浏览器登录态"
                    job.progress = 85
                    if game_dir.exists():
                        shutil.rmtree(game_dir, ignore_errors=True)
                    prof = self.config.browser_profiles_dir / sanitize_account_tag(job.game_id)
                    if prof.exists():
                        shutil.rmtree(prof, ignore_errors=True)
                else:
                    self._emit_job_log(job, "已保留 configs、logs 与浏览器登录态 Profile")

                self.instance_store.delete(job.game_id)
                job.stage = "卸载完成"
                job.progress = 100
                job.status = "succeeded"
                job.finished_at = utc_now_iso()
                self._emit_job_log(job, f"游戏 {job.game_id} 卸载完成")
            except Exception as err:
                job.status = "failed"
                job.error = str(err)
                job.finished_at = utc_now_iso()
                self._emit_job_log(job, f"卸载失败: {err}", level="ERROR")
            finally:
                self._finalize_job_resources(job)
