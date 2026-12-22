"""Persistent self-update engine & daily update checker for CloudGameManager (Docker overlay + host git)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import platform
import re
import shutil
import sys
import tarfile
import tempfile
import uuid
import zlib
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Callable

import httpx

from cloudgame_manager import __version__
from cloudgame_manager.config import ManagerConfig, validate_hhmm
from cloudgame_manager.installer import apply_git_mirror
from cloudgame_manager.logging_setup import LogManager
from cloudgame_manager.models import JobRecord, utc_now_iso
from cloudgame_manager.storage import SettingsStore, _read_json, _write_json_atomic

logger = logging.getLogger("cloudgame_manager.self_updater")

EXIT_RESTART = 42
DEFAULT_SELF_UPDATE_REPO_URL = "https://github.com/Neroliu/CloudGameManager.git"
DEFAULT_SELF_UPDATE_WEBUI_URL = (
    "https://github.com/Neroliu/CloudGameManager/releases/download/webui-latest/cloudgame-manager-webui.tar.gz"
)
_GITHUB_REPO_RE = re.compile(r"github\.com[:/](?P<owner>[^/]+)/(?P<repo>[^/.]+?)(?:\.git)?/?$", re.IGNORECASE)


class SelfUpdateError(RuntimeError):
    """Base error raised during CloudGameManager self-update operations."""


class SelfUpdateBusyError(SelfUpdateError):
    """Raised when an active queue task or game install job blocks self-update/restart."""


def _same_sha(a: str, b: str) -> bool:
    left = (a or "").strip().lower()
    right = (b or "").strip().lower()
    if not left or not right:
        return False
    return left == right or left.startswith(right) or right.startswith(left)


def _sha256_file(path: Path) -> str:
    if not path.is_file():
        return ""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_next_check_at(check_time: str, *, now: datetime | None = None) -> datetime:
    """Compute the next local datetime matching HH:MM."""
    norm = validate_hhmm(check_time)
    hour, minute = (int(p) for p in norm.split(":"))
    ref = now or datetime.now().astimezone()
    candidate = ref.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= ref:
        candidate = candidate + timedelta(days=1)
    return candidate


def read_build_info(app_root: Path) -> dict[str, Any]:
    """Read optional BUILD_INFO.json baked into Docker image during build."""
    path = app_root / "cloudgame_manager" / "BUILD_INFO.json"
    raw = _read_json(path, {})
    return raw if isinstance(raw, dict) else {}


def safe_extract_tar_gz(archive_path: Path, dest_dir: Path) -> None:
    """Safely validate & atomically extract a WebUI tar.gz archive, rejecting traversal/links."""
    dest_dir = dest_dir.resolve()
    parent = dest_dir.parent
    parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".webui-staging-", dir=str(parent)))
    backup = parent / f"{dest_dir.name}.bak.{os.getpid()}"
    swapped = False
    try:
        with tarfile.open(archive_path, "r:gz") as tf:
            members = tf.getmembers()
            if not members:
                raise SelfUpdateError("WebUI 压缩包为空")
            staging_root = staging.resolve()
            for member in members:
                raw_name = member.name.replace("\\", "/")
                if raw_name.startswith("/") or re.match(r"^[A-Za-z]:", raw_name):
                    raise SelfUpdateError(f"WebUI 压缩包包含非法绝对路径: {member.name}")
                parts = PurePosixPath(raw_name).parts
                if ".." in parts:
                    raise SelfUpdateError(f"WebUI 压缩包包含非法路径穿越: {member.name}")
                if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                    raise SelfUpdateError(f"WebUI 压缩包包含不允许的链接/特殊文件: {member.name}")
                target = (staging_root / raw_name).resolve()
                if target != staging_root and staging_root not in target.parents:
                    raise SelfUpdateError(f"WebUI 压缩包路径越界: {member.name}")

            if hasattr(tarfile, "data_filter"):
                tf.extractall(staging_root, members=members, filter="data")
            else:
                tf.extractall(staging_root, members=members)

        # Support archives whose root is either static/* or direct index.html + assets/*
        payload_dir = staging
        if not (payload_dir / "index.html").is_file() and (payload_dir / "static" / "index.html").is_file():
            payload_dir = payload_dir / "static"
        if not (payload_dir / "index.html").is_file():
            raise SelfUpdateError("WebUI 压缩包缺少 index.html")

        if payload_dir != staging:
            promoted = Path(tempfile.mkdtemp(prefix=".webui-promoted-", dir=str(parent)))
            shutil.rmtree(promoted)
            os.replace(payload_dir, promoted)
            shutil.rmtree(staging, ignore_errors=True)
            staging = promoted

        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        if dest_dir.exists():
            os.replace(dest_dir, backup)
        try:
            os.replace(staging, dest_dir)
            swapped = True
        except Exception:
            if backup.exists() and not dest_dir.exists():
                os.replace(backup, dest_dir)
            raise
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
    finally:
        if not swapped and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def safe_extract_sidecar_tar_gz(archive_path: Path, dest_binary: Path) -> None:
    """Safely validate & atomically extract the cgm-webrtc binary from a tar.gz archive."""
    dest_binary = Path(dest_binary).resolve()
    parent = dest_binary.parent
    parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".cgm-webrtc-staging-", dir=str(parent))
    os.close(tmp_fd)
    staged_path = Path(tmp_name)
    replaced = False
    try:
        with tarfile.open(archive_path, "r:gz") as tf:
            members = tf.getmembers()
            if not members:
                raise SelfUpdateError("原生侧车压缩包为空")
            target_member: tarfile.TarInfo | None = None
            for member in members:
                raw_name = member.name.replace("\\", "/")
                if raw_name.startswith("/") or re.match(r"^[A-Za-z]:", raw_name):
                    raise SelfUpdateError(f"原生侧车压缩包包含非法绝对路径: {member.name}")
                parts = PurePosixPath(raw_name).parts
                if ".." in parts:
                    raise SelfUpdateError(f"原生侧车压缩包包含非法路径穿越: {member.name}")
                if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                    raise SelfUpdateError(f"原生侧车压缩包包含不允许的链接/特殊文件: {member.name}")
                if member.isfile() and parts in (("cgm-webrtc",), ("bin", "cgm-webrtc")):
                    if target_member is None or parts == ("cgm-webrtc",):
                        target_member = member

            if target_member is None:
                raise SelfUpdateError("原生侧车压缩包缺少 cgm-webrtc 可执行文件")

            src = tf.extractfile(target_member)
            if src is None:
                raise SelfUpdateError("无法读取原生侧车压缩包中的 cgm-webrtc 文件")

            total_bytes = 0
            header = bytearray()
            with src, staged_path.open("wb") as dst:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    if len(header) < 4:
                        header.extend(chunk[: 4 - len(header)])
                    dst.write(chunk)
                    total_bytes += len(chunk)

        if total_bytes == 0:
            raise SelfUpdateError("原生侧车可执行文件为空")
        if sys.platform.startswith("linux") and bytes(header) != b"\x7fELF":
            raise SelfUpdateError("原生侧车可执行文件不是有效的 Linux ELF 二进制")

        os.chmod(staged_path, 0o755)
        os.replace(staged_path, dest_binary)
        replaced = True
    finally:
        if not replaced and staged_path.exists():
            try:
                staged_path.unlink()
            except OSError:
                pass


class SelfUpdater:
    """Manages CloudGameManager self-update checks, persistent overlay/host updates, rollback, and daily schedule."""

    def __init__(
        self,
        config: ManagerConfig,
        settings_store: SettingsStore,
        log_manager: LogManager,
        *,
        is_busy_callback: Callable[[], tuple[bool, str]] | None = None,
        request_restart_callback: Callable[[], Any] | None = None,
        app_root: Path | None = None,
    ):
        self.config = config
        self.settings_store = settings_store
        self.log_manager = log_manager
        self._is_busy_callback = is_busy_callback
        self._request_restart_callback = request_restart_callback
        self.app_root = (app_root or Path(__file__).resolve().parent.parent).resolve()

        self._lock = asyncio.Lock()
        self._jobs: dict[str, JobRecord] = {}
        self._job_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_job_id: str = ""
        self._max_completed_jobs: int = 50
        self._scheduler_task: asyncio.Task[None] | None = None
        self._stopping = False
        self._state: dict[str, Any] = self._load_state()
        self._last_auto_check_date: str = str(self._state.get("last_auto_check_date") or "").strip()

    @property
    def builtin_app_root(self) -> Path:
        raw = os.environ.get("CGM_BUILTIN_APP_DIR", "").strip()
        if raw:
            return Path(raw).resolve()
        return self.app_root

    @property
    def running_from_overlay(self) -> bool:
        if os.environ.get("CGM_RUNNING_FROM_OVERLAY", "").strip() == "1":
            return True
        try:
            return self.app_root.resolve() == self.config.self_update_repo_dir.resolve()
        except OSError:
            return False

    @property
    def is_overlay_mode(self) -> bool:
        """True in Docker containers or when running outside a local git checkout."""
        if self.config.running_in_docker or self.running_from_overlay:
            return True
        return not (self.app_root / ".git").exists()

    def _load_state(self) -> dict[str, Any]:
        raw = _read_json(self.config.self_update_state_file, {})
        return raw if isinstance(raw, dict) else {}

    def _save_state(self) -> None:
        _write_json_atomic(self.config.self_update_state_file, self._state)

    def _read_active_marker(self) -> dict[str, Any]:
        raw = _read_json(self.config.self_update_active_file, {})
        return raw if isinstance(raw, dict) else {}

    def _write_active_marker(self, data: dict[str, Any]) -> None:
        self.config.self_update_dir.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(self.config.self_update_active_file, data)

    def _detect_git_sha_sync(self, repo_dir: Path) -> str:
        git_bin = shutil.which("git")
        if not git_bin or not (repo_dir / ".git").exists():
            return ""
        try:
            import subprocess

            proc = subprocess.run(
                [git_bin, "-C", str(repo_dir), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return proc.stdout.strip() if proc.returncode == 0 else ""
        except Exception:
            return ""

    def detect_current_sha(self) -> str:
        sha = self._detect_git_sha_sync(self.app_root)
        if sha:
            return sha
        marker = self._read_active_marker()
        if self.running_from_overlay and marker.get("commit_sha"):
            return str(marker["commit_sha"]).strip()
        build_info = read_build_info(self.builtin_app_root)
        if build_info.get("commit_sha"):
            return str(build_info["commit_sha"]).strip()
        return ""

    def get_job(self, job_id: str) -> JobRecord | None:
        return self._jobs.get(job_id)

    def get_active_job(self) -> JobRecord | None:
        if not self._active_job_id:
            return None
        job = self._jobs.get(self._active_job_id)
        if job and job.status in ("pending", "running"):
            return job
        return None

    def list_jobs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        items = sorted(self._jobs.values(), key=lambda j: j.started_at, reverse=True)
        return [j.to_dict() for j in items[:limit]]

    def job_channel(self, job_id: str) -> str:
        return f"job:{job_id}"

    def _finalize_job_resources(self, job: JobRecord) -> None:
        """Close completed job's RotatingFileHandler FD, drop finished Task ref, and bound job history."""
        if self._active_job_id == job.job_id:
            self._active_job_id = ""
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
            logger_name="self_updater",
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
        job: JobRecord | None,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        if job is not None:
            self._emit_job_log(job, f"$ {' '.join(cmd)}")
        env = self._build_cmd_env()
        if extra_env:
            env.update(extra_env)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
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
                if job is not None:
                    self._emit_job_log(job, f"[truncated oversized output line: {err}]", level="WARNING")
                continue
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if line:
                if job is not None:
                    self._emit_job_log(job, line)
                tail_lines.append(line)
                if len(tail_lines) > 40:
                    tail_lines.pop(0)
        rc = await proc.wait()
        return rc, "\n".join(tail_lines)

    def _check_not_busy(self, *, force: bool) -> None:
        if force or self._is_busy_callback is None:
            return
        busy, reason = self._is_busy_callback()
        if busy:
            raise SelfUpdateBusyError(reason or "当前有任务正在执行，请等待完成或传入 force=true")

    def get_status(self) -> dict[str, Any]:
        settings = self.settings_store.get()
        current_sha = self.detect_current_sha()
        remote_sha = str(self._state.get("remote_sha") or "").strip()
        marker = self._read_active_marker()
        overlay_enabled = bool(marker.get("enabled", False))
        previous_sha = str(marker.get("previous_sha") or self._state.get("previous_sha") or "").strip()
        update_available = bool(remote_sha and (not current_sha or not _same_sha(current_sha, remote_sha)))

        next_check_at = ""
        if settings.self_update_auto_check:
            try:
                next_check_at = compute_next_check_at(settings.self_update_check_time).isoformat(timespec="seconds")
            except ValueError:
                next_check_at = ""

        rollback_available = (
            (self.running_from_overlay or overlay_enabled)
            if self.is_overlay_mode
            else bool(previous_sha and not _same_sha(previous_sha, current_sha))
        )
        active_job = self.get_active_job()
        return {
            "current_version": __version__,
            "current_sha": current_sha,
            "remote_sha": remote_sha,
            "update_available": update_available,
            "commits": list(self._state.get("commits") or []),
            "mode": "docker_overlay" if self.is_overlay_mode else "host_git",
            "running_from_overlay": self.running_from_overlay,
            "overlay_enabled": overlay_enabled,
            "overlay_dir": str(self.config.self_update_repo_dir),
            "previous_sha": previous_sha,
            "rollback_available": rollback_available,
            "rollback_reason": str(marker.get("rollback_reason") or ""),
            "last_checked_at": str(self._state.get("last_checked_at") or ""),
            "last_updated_at": str(marker.get("updated_at") or self._state.get("last_updated_at") or ""),
            "last_error": str(self._state.get("last_error") or ""),
            "repo_url": settings.self_update_repo_url or DEFAULT_SELF_UPDATE_REPO_URL,
            "branch": settings.self_update_branch or "main",
            "webui_url": settings.self_update_webui_url or DEFAULT_SELF_UPDATE_WEBUI_URL,
            "sidecar_url": self._resolve_sidecar_url(),
            "auto_check": bool(settings.self_update_auto_check),
            "check_time": settings.self_update_check_time,
            "auto_apply": bool(settings.self_update_auto_apply),
            "next_check_at": next_check_at,
            "active_job": active_job.to_dict() if active_job else None,
        }

    async def _fetch_github_commits_preview(
        self,
        repo_url: str,
        current_sha: str,
        remote_sha: str,
        branch: str,
    ) -> list[dict[str, str]]:
        m = _GITHUB_REPO_RE.search(repo_url or "")
        if not m or not remote_sha:
            return []
        owner, repo = m.group("owner"), m.group("repo")
        settings = self.settings_store.get()
        proxy = settings.https_proxy or settings.http_proxy or None
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "CloudGameManager"}
        try:
            async with httpx.AsyncClient(timeout=8.0, proxy=proxy) as client:
                if current_sha and not _same_sha(current_sha, remote_sha):
                    url = f"https://api.github.com/repos/{owner}/{repo}/compare/{current_sha}...{remote_sha}"
                    resp = await client.get(url, headers=headers)
                    if resp.status_code == 200:
                        commits = resp.json().get("commits") or []
                        out = []
                        for item in commits[-10:]:
                            commit = item.get("commit") or {}
                            msg = str(commit.get("message") or "").splitlines()[0]
                            out.append(
                                {
                                    "sha": str(item.get("sha") or "")[:12],
                                    "message": msg,
                                    "date": str((commit.get("committer") or {}).get("date") or ""),
                                }
                            )
                        return list(reversed(out))
                url = f"https://api.github.com/repos/{owner}/{repo}/commits?sha={branch}&per_page=5"
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200:
                    commits = resp.json() if isinstance(resp.json(), list) else []
                    return [
                        {
                            "sha": str(item.get("sha") or "")[:12],
                            "message": str((item.get("commit") or {}).get("message") or "").splitlines()[0],
                            "date": str(((item.get("commit") or {}).get("committer") or {}).get("date") or ""),
                        }
                        for item in commits
                    ]
        except Exception as err:
            logger.debug("GitHub commits preview skipped: %s", err)
        return []

    async def check_for_updates(self) -> dict[str, Any]:
        """Non-destructive remote SHA check via git ls-remote (+ optional GitHub commit preview)."""
        git_bin = shutil.which("git")
        if not git_bin:
            raise SelfUpdateError("未找到 git 命令，无法检查更新")

        settings = self.settings_store.get()
        repo_url = (settings.self_update_repo_url or DEFAULT_SELF_UPDATE_REPO_URL).strip()
        branch = (settings.self_update_branch or "main").strip()
        effective_url = apply_git_mirror(repo_url, settings.git_mirror_prefix)

        rc, out = await self._run_command(None, [git_bin, "ls-remote", effective_url, f"refs/heads/{branch}"])
        if rc != 0:
            self._state["last_checked_at"] = utc_now_iso()
            self._state["last_error"] = f"git ls-remote 失败: {out}"
            self._save_state()
            raise SelfUpdateError(self._state["last_error"])

        remote_sha = ""
        for line in out.splitlines():
            parts = line.strip().split()
            if parts:
                remote_sha = parts[0].strip()
                break
        if not remote_sha:
            self._state["last_checked_at"] = utc_now_iso()
            self._state["last_error"] = f"远程分支 {branch} 未找到"
            self._save_state()
            raise SelfUpdateError(self._state["last_error"])

        current_sha = self.detect_current_sha()
        commits: list[dict[str, str]] = []
        if not current_sha or not _same_sha(current_sha, remote_sha):
            commits = await self._fetch_github_commits_preview(repo_url, current_sha, remote_sha, branch)

        self._state["remote_sha"] = remote_sha
        self._state["commits"] = commits
        self._state["last_checked_at"] = utc_now_iso()
        self._state["last_error"] = ""
        self._save_state()
        logger.info(
            "Self-update check complete: current=%s remote=%s update_available=%s",
            current_sha[:12] or "unknown",
            remote_sha[:12],
            bool(not current_sha or not _same_sha(current_sha, remote_sha)),
        )
        return self.get_status()

    def start_update(
        self,
        *,
        restart: bool = True,
        force: bool = False,
        update_webui: bool = True,
    ) -> JobRecord:
        active = self.get_active_job()
        if active is not None:
            raise SelfUpdateError(f"正在执行自更新任务 ({active.job_id})，请稍候")
        self._check_not_busy(force=force)

        job_id = uuid.uuid4().hex[:12]
        log_file = str(self.config.job_logs_dir / f"{job_id}.log")
        job = JobRecord(
            job_id=job_id,
            game_id="cloudgame-manager",
            action="self_update",
            status="pending",
            stage="queued",
            log_file=log_file,
        )
        self._jobs[job_id] = job
        self._active_job_id = job_id

        task = asyncio.create_task(
            self._run_update_job(job, restart=restart, force=force, update_webui=update_webui),
            name=f"SelfUpdateJob-{job_id}",
        )
        self._job_tasks[job_id] = task
        return job

    async def wait_for_job(self, job_id: str) -> JobRecord:
        task = self._job_tasks.get(job_id)
        if task is not None:
            await task
        job = self._jobs.get(job_id)
        if job is None:
            raise SelfUpdateError(f"任务不存在: {job_id}")
        return job

    async def _download_and_extract_webui(self, job: JobRecord, target_static_dir: Path) -> bool:
        settings = self.settings_store.get()
        raw_url = (settings.self_update_webui_url or DEFAULT_SELF_UPDATE_WEBUI_URL).strip()
        effective_url = apply_git_mirror(raw_url, settings.git_mirror_prefix)
        proxy = settings.https_proxy or settings.http_proxy or None
        self._emit_job_log(job, f"下载预构建 WebUI 资源包: {effective_url}")

        target_static_dir = target_static_dir.resolve()
        parent = target_static_dir.parent
        parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".webui-download-", suffix=".tar.gz", dir=str(parent))
        os.close(tmp_fd)
        tmp_path = Path(tmp_name)

        max_attempts = 4
        try:
            retry_delay_base = max(0.0, float(os.environ.get("CGM_WEBUI_DOWNLOAD_RETRY_DELAY", "1.5") or "1.5"))
        except ValueError:
            retry_delay_base = 1.5

        def _reset_tmp() -> None:
            tmp_path.write_bytes(b"")

        async def _download_with_resume(*, force_fresh: bool = False) -> None:
            if force_fresh:
                _reset_tmp()
            expected_total: int | None = None
            last_error = "unknown download error"
            async with httpx.AsyncClient(timeout=120.0, follow_redirects=True, proxy=proxy) as client:
                for attempt in range(1, max_attempts + 1):
                    downloaded = tmp_path.stat().st_size if tmp_path.exists() else 0
                    headers = {"User-Agent": "CloudGameManager", "Accept-Encoding": "identity"}
                    if force_fresh:
                        headers["Cache-Control"] = "no-cache"
                    requested_range = downloaded > 0
                    if requested_range:
                        headers["Range"] = f"bytes={downloaded}-"

                    try:
                        async with client.stream("GET", effective_url, headers=headers) as resp:
                            status = resp.status_code
                            cr_header = (resp.headers.get("content-range") or "").strip()
                            cl_header = (resp.headers.get("content-length") or "").strip()

                            if status == 416:
                                m_416 = re.match(r"^bytes\s+\*/(\d+)$", cr_header, re.IGNORECASE)
                                if m_416 and expected_total is None:
                                    expected_total = int(m_416.group(1))
                                if expected_total is not None and downloaded == expected_total and downloaded > 0:
                                    return
                                _reset_tmp()
                                expected_total = None
                                last_error = f"HTTP 416 Range Not Satisfiable (Content-Range={cr_header!r})"
                                if attempt < max_attempts:
                                    self._emit_job_log(
                                        job,
                                        f"WebUI 下载第 {attempt}/{max_attempts} 次收到 HTTP 416，重置并重试...",
                                        level="WARNING",
                                    )
                                    await asyncio.sleep(min(retry_delay_base * attempt, 6.0))
                                    continue
                                raise SelfUpdateError(f"下载 WebUI 资源包失败: {last_error}")

                            if status in (408, 429, 500, 502, 503, 504):
                                last_error = f"HTTP {status}"
                                if attempt < max_attempts:
                                    self._emit_job_log(
                                        job,
                                        f"WebUI 下载第 {attempt}/{max_attempts} 次失败 ({last_error})，准备重试...",
                                        level="WARNING",
                                    )
                                    await asyncio.sleep(min(retry_delay_base * attempt, 6.0))
                                    continue
                                raise SelfUpdateError(f"下载 WebUI 资源包失败 ({last_error})")

                            if status >= 400:
                                raise SelfUpdateError(f"下载 WebUI 资源包失败 (HTTP {status})")

                            if status == 206:
                                m_206 = re.match(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", cr_header, re.IGNORECASE)
                                if not m_206 or int(m_206.group(1)) != downloaded:
                                    _reset_tmp()
                                    expected_total = None
                                    raise OSError(f"无效的 206 Content-Range 响应头: {cr_header!r}")
                                total_str = m_206.group(3)
                                if total_str.isdigit():
                                    total_val = int(total_str)
                                    if expected_total is not None and total_val != expected_total:
                                        _reset_tmp()
                                        expected_total = None
                                        raise OSError(f"远端文件大小变化: {expected_total} -> {total_val}")
                                    expected_total = total_val
                                elif expected_total is None and cl_header.isdigit():
                                    expected_total = downloaded + int(cl_header)
                                open_mode = "ab"
                            elif status == 200:
                                downloaded = 0
                                expected_total = int(cl_header) if cl_header.isdigit() else None
                                open_mode = "wb"
                            else:
                                raise SelfUpdateError(f"下载 WebUI 资源包收到异常状态码 (HTTP {status})")

                            with tmp_path.open(open_mode) as f:
                                async for chunk in resp.aiter_bytes():
                                    f.write(chunk)
                    except SelfUpdateError:
                        raise
                    except (httpx.HTTPError, OSError) as err:
                        downloaded = tmp_path.stat().st_size if tmp_path.exists() else 0
                        last_error = f"{type(err).__name__}: {err} (received {downloaded} bytes)"
                        if attempt < max_attempts:
                            self._emit_job_log(
                                job,
                                f"WebUI 下载第 {attempt}/{max_attempts} 次中断 ({last_error})，断点续传中...",
                                level="WARNING",
                            )
                            await asyncio.sleep(min(retry_delay_base * attempt, 6.0))
                            continue
                        raise SelfUpdateError(f"下载 WebUI 资源包失败: {last_error}") from err

                    downloaded = tmp_path.stat().st_size if tmp_path.exists() else 0
                    if expected_total is not None:
                        if expected_total == 0:
                            last_error = "empty response (Content-Length: 0)"
                        elif downloaded == expected_total:
                            return
                        elif downloaded > expected_total:
                            last_error = f"received {downloaded} bytes, expected {expected_total} bytes"
                            _reset_tmp()
                            expected_total = None
                        else:
                            last_error = f"truncated stream: received {downloaded} / {expected_total} bytes"
                        if attempt < max_attempts:
                            self._emit_job_log(
                                job,
                                f"WebUI 下载第 {attempt}/{max_attempts} 次不完整 ({last_error})，续传重试...",
                                level="WARNING",
                            )
                            await asyncio.sleep(min(retry_delay_base * attempt, 6.0))
                            continue
                        raise SelfUpdateError(f"下载 WebUI 资源包不完整: {last_error}")

                    if downloaded > 0:
                        return
                    last_error = "empty response (0 bytes)"
                    if attempt < max_attempts:
                        await asyncio.sleep(min(retry_delay_base * attempt, 6.0))
                        continue
                    raise SelfUpdateError(f"下载 WebUI 资源包失败: {last_error}")

        try:
            for extract_attempt in (1, 2):
                await _download_with_resume(force_fresh=(extract_attempt > 1))
                try:
                    safe_extract_tar_gz(tmp_path, target_static_dir)
                    break
                except (EOFError, tarfile.TarError, zlib.error) as err:
                    if extract_attempt == 1:
                        self._emit_job_log(
                            job,
                            f"WebUI 压缩包解压失败 ({type(err).__name__}: {err})，正在重新完整下载...",
                            level="WARNING",
                        )
                        _reset_tmp()
                        continue
                    raise
            self._emit_job_log(job, f"预构建 WebUI 已安全解压至 {target_static_dir}")
            return True
        except Exception as err:
            self._emit_job_log(job, f"下载/解压预构建 WebUI 失败: {err}", level="WARNING")
            return False
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def _copy_builtin_static_fallback(self, job: JobRecord, target_static_dir: Path) -> None:
        builtin_static = self.builtin_app_root / "cloudgame_manager" / "static"
        if not (builtin_static / "index.html").is_file():
            self._emit_job_log(job, f"未找到内置静态目录回退源: {builtin_static}", level="WARNING")
            return
        if target_static_dir.resolve() == builtin_static.resolve():
            return
        if target_static_dir.exists():
            shutil.rmtree(target_static_dir, ignore_errors=True)
        shutil.copytree(builtin_static, target_static_dir)
        self._emit_job_log(job, f"已回退复制内置 WebUI 静态文件 ({builtin_static} -> {target_static_dir})")

    def _resolve_sidecar_url(self) -> str:
        """Resolve prebuilt cgm-webrtc tar.gz download URL with optional git mirror prefix."""
        settings = self.settings_store.get()
        explicit = (settings.self_update_sidecar_url or "").strip()
        if explicit:
            return apply_git_mirror(explicit, settings.git_mirror_prefix)

        if not sys.platform.startswith("linux"):
            return ""

        machine = platform.machine().strip().lower()
        arch_map = {
            "x86_64": "amd64",
            "amd64": "amd64",
            "aarch64": "arm64",
            "arm64": "arm64",
        }
        arch = arch_map.get(machine, "")
        if not arch:
            return ""

        repo_url = (settings.self_update_repo_url or DEFAULT_SELF_UPDATE_REPO_URL).strip()
        m = _GITHUB_REPO_RE.search(repo_url)
        if not m:
            return ""
        owner, repo = m.group("owner"), m.group("repo")
        raw_url = (
            f"https://github.com/{owner}/{repo}/releases/download/"
            f"sidecar-latest/cgm-webrtc-linux-{arch}.tar.gz"
        )
        return apply_git_mirror(raw_url, settings.git_mirror_prefix)

    async def _download_and_extract_sidecar(
        self,
        job: JobRecord,
        effective_url: str,
        dest_binary: Path,
    ) -> bool:
        settings = self.settings_store.get()
        proxy = settings.https_proxy or settings.http_proxy or None
        headers = {"User-Agent": "CloudGameManager", "Accept-Encoding": "identity"}
        self._emit_job_log(job, f"下载预构建 cgm-webrtc 原生侧车: {effective_url}")

        dest_binary = dest_binary.resolve()
        parent = dest_binary.parent
        parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".cgm-webrtc-download-", suffix=".tar.gz", dir=str(parent))
        os.close(tmp_fd)
        tmp_path = Path(tmp_name)

        try:
            retry_delay = max(0.0, float(os.environ.get("CGM_SIDECAR_DOWNLOAD_RETRY_DELAY", "1.0") or "1.0"))
        except ValueError:
            retry_delay = 1.0

        sha256_url = f"{effective_url}.sha256" if "?" not in effective_url else ""

        try:
            async with httpx.AsyncClient(timeout=120.0, follow_redirects=True, proxy=proxy) as client:
                expected_sha256 = ""
                if sha256_url:
                    try:
                        sha_resp = await client.get(sha256_url, headers=headers)
                        if sha_resp.status_code == 200:
                            tokens = sha_resp.text.strip().split()
                            candidate = tokens[0] if tokens else ""
                            if not re.fullmatch(r"[0-9a-fA-F]{64}", candidate):
                                raise SelfUpdateError("原生侧车 .sha256 校验文件格式无效")
                            expected_sha256 = candidate.lower()
                            self._emit_job_log(
                                job, f"已获取 cgm-webrtc SHA256 校验值: {expected_sha256[:16]}..."
                            )
                        else:
                            self._emit_job_log(
                                job,
                                f"未找到可选校验文件 .sha256 (HTTP {sha_resp.status_code})，跳过校验",
                            )
                    except SelfUpdateError:
                        raise
                    except httpx.HTTPError as err:
                        self._emit_job_log(
                            job,
                            f"获取可选 .sha256 校验文件失败 ({err})，继续尝试下载压缩包",
                            level="WARNING",
                        )

                for attempt in (1, 2):
                    try:
                        async with client.stream("GET", effective_url, headers=headers) as resp:
                            status = resp.status_code
                            if status in (408, 429, 500, 502, 503, 504):
                                if attempt == 1:
                                    self._emit_job_log(
                                        job,
                                        f"预构建侧车下载第 1/2 次失败 (HTTP {status})，重试中...",
                                        level="WARNING",
                                    )
                                    await asyncio.sleep(retry_delay)
                                    continue
                                raise SelfUpdateError(f"下载预构建侧车失败 (HTTP {status})")
                            if status != 200:
                                raise SelfUpdateError(f"下载预构建侧车失败 (HTTP {status})")

                            cl_header = (resp.headers.get("content-length") or "").strip()
                            expected_len = int(cl_header) if cl_header.isdigit() else None
                            downloaded = 0
                            with tmp_path.open("wb") as f:
                                async for chunk in resp.aiter_bytes():
                                    f.write(chunk)
                                    downloaded += len(chunk)

                            if downloaded == 0:
                                raise EOFError("empty response (0 bytes)")
                            if expected_len is not None and downloaded != expected_len:
                                raise EOFError(f"truncated stream: {downloaded}/{expected_len} bytes")

                        if expected_sha256:
                            actual_sha256 = _sha256_file(tmp_path).lower()
                            if actual_sha256 != expected_sha256:
                                raise SelfUpdateError(
                                    f"cgm-webrtc SHA256 校验不匹配 "
                                    f"(expected={expected_sha256[:16]}..., actual={actual_sha256[:16]}...)"
                                )

                        safe_extract_sidecar_tar_gz(tmp_path, dest_binary)
                        self._emit_job_log(job, f"预构建 cgm-webrtc 原生侧车已原子更新至 {dest_binary}")
                        return True
                    except (httpx.HTTPError, OSError, EOFError, tarfile.TarError, zlib.error) as err:
                        if attempt == 1:
                            self._emit_job_log(
                                job,
                                f"预构建侧车下载/解压第 1/2 次失败 ({type(err).__name__}: {err})，重试中...",
                                level="WARNING",
                            )
                            await asyncio.sleep(retry_delay)
                            continue
                        self._emit_job_log(
                            job,
                            f"预构建侧车下载/解压失败: {type(err).__name__}: {err}",
                            level="WARNING",
                        )
                        return False
        except Exception as err:
            self._emit_job_log(job, f"下载/安装预构建 cgm-webrtc 失败: {err}", level="WARNING")
            return False
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        return False

    async def _sync_native_sidecar(
        self,
        job: JobRecord,
        repo_dir: Path,
        prev_sha: str,
        new_sha: str,
    ) -> bool:
        """Hot-update native_webrtc/bin/cgm-webrtc via prebuilt release tarball or local Go build fallback."""
        native_dir = repo_dir / "native_webrtc"
        dest_binary = native_dir / "bin" / "cgm-webrtc"

        need_sync = not dest_binary.is_file()
        if not need_sync:
            if not prev_sha or not new_sha:
                need_sync = True
            elif not _same_sha(prev_sha, new_sha):
                git_bin = shutil.which("git")
                if git_bin and (repo_dir / ".git").exists():
                    rc_diff, diff_out = await self._run_command(
                        job,
                        [
                            git_bin,
                            "-C",
                            str(repo_dir),
                            "diff",
                            "--name-only",
                            f"{prev_sha}..{new_sha}",
                            "--",
                            "native_webrtc/",
                        ],
                    )
                    if rc_diff != 0 or diff_out.strip():
                        need_sync = True
                else:
                    need_sync = True

        if not need_sync:
            self._emit_job_log(job, "native_webrtc/ 未变更且侧车二进制已存在，跳过 cgm-webrtc 更新")
            return True

        # Step A: Try prebuilt release tarball
        effective_url = self._resolve_sidecar_url()
        if effective_url:
            if await self._download_and_extract_sidecar(job, effective_url, dest_binary):
                return True
        else:
            self._emit_job_log(
                job,
                f"未配置或当前架构 ({sys.platform}/{platform.machine()}) 无预构建 cgm-webrtc 下载地址，尝试本机编译回退",
                level="WARNING",
            )

        # Step B: Fallback to local Go build when toolchain and source exist
        go_bin = shutil.which("go")
        if go_bin and (native_dir / "go.mod").is_file():
            self._emit_job_log(job, "尝试使用本机 Go 工具链编译 cgm-webrtc 原生侧车...")
            bin_dir = native_dir / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            staging_bin = bin_dir / ".cgm-webrtc.staging"
            build_pkg = "./cmd/cgm-webrtc" if (native_dir / "cmd" / "cgm-webrtc").is_dir() else "."
            try:
                rc_build, tail_build = await self._run_command(
                    job,
                    [go_bin, "build", "-o", "bin/.cgm-webrtc.staging", build_pkg],
                    cwd=native_dir,
                    extra_env={"CGO_ENABLED": "1"},
                )
                if rc_build == 0 and staging_bin.is_file():
                    os.chmod(staging_bin, 0o755)
                    os.replace(staging_bin, dest_binary)
                    self._emit_job_log(job, f"本机编译 cgm-webrtc 原生侧车成功并已原子替换至 {dest_binary}")
                    return True
                self._emit_job_log(
                    job,
                    f"本机编译 cgm-webrtc 失败 (exit={rc_build}): {tail_build}",
                    level="WARNING",
                )
            except Exception as err:
                self._emit_job_log(job, f"本机编译 cgm-webrtc 异常: {err}", level="WARNING")
            finally:
                if staging_bin.exists():
                    try:
                        staging_bin.unlink()
                    except OSError:
                        pass

        # Step C: Graceful warning — never abort self-update
        self._emit_job_log(
            job,
            "[WARNING] 未能更新 cgm-webrtc 原生侧车（预构建下载与本机编译均不可用），将继续使用现有/内置 /usr/local/bin/cgm-webrtc",
            level="WARNING",
        )
        return False

    async def _install_requirements_if_changed(
        self,
        job: JobRecord,
        req_file: Path,
        *,
        hash_file: Path,
        target_dir: Path | None,
    ) -> None:
        if not req_file.is_file():
            return
        new_hash = _sha256_file(req_file)
        old_hash = hash_file.read_text(encoding="utf-8").strip() if hash_file.is_file() else ""
        if target_dir is not None and not target_dir.is_dir():
            old_hash = ""
        if new_hash and new_hash == old_hash:
            self._emit_job_log(job, "requirements.txt 未变更，跳过 Python 依赖安装")
            return

        settings = self.settings_store.get()
        use_uv = shutil.which("uv") is not None
        index_args: list[str] = []
        if settings.pypi_index_url.strip():
            index_args = (
                ["--index-url", settings.pypi_index_url.strip()]
                if use_uv
                else ["-i", settings.pypi_index_url.strip()]
            )

        if target_dir is not None:
            target_dir.mkdir(parents=True, exist_ok=True)
            if use_uv:
                uv_bin = shutil.which("uv") or "uv"
                cmd = [
                    uv_bin,
                    "pip",
                    "install",
                    "--target",
                    str(target_dir),
                    "--upgrade",
                    *index_args,
                    "-r",
                    str(req_file),
                ]
            else:
                cmd = [
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "--no-cache-dir",
                    "--upgrade",
                    "--target",
                    str(target_dir),
                    *index_args,
                    "-r",
                    str(req_file),
                ]
        else:
            if use_uv:
                uv_bin = shutil.which("uv") or "uv"
                cmd = [
                    uv_bin,
                    "pip",
                    "install",
                    "--python",
                    sys.executable,
                    *index_args,
                    "-r",
                    str(req_file),
                ]
            else:
                cmd = [
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "--no-cache-dir",
                    *index_args,
                    "-r",
                    str(req_file),
                ]

        rc, tail = await self._run_command(job, cmd, cwd=req_file.parent)
        if rc != 0:
            raise SelfUpdateError(f"安装 Python 依赖失败 (exit={rc}): {tail}")
        hash_file.parent.mkdir(parents=True, exist_ok=True)
        hash_file.write_text(new_hash, encoding="utf-8")

    async def _run_docker_overlay_update(
        self,
        job: JobRecord,
        git_bin: str,
        *,
        update_webui: bool,
    ) -> tuple[str, str]:
        settings = self.settings_store.get()
        repo_url = (settings.self_update_repo_url or DEFAULT_SELF_UPDATE_REPO_URL).strip()
        branch = (settings.self_update_branch or "main").strip()
        effective_url = apply_git_mirror(repo_url, settings.git_mirror_prefix)
        repo_dir = self.config.self_update_repo_dir
        site_dir = self.config.self_update_site_packages_dir
        self.config.self_update_dir.mkdir(parents=True, exist_ok=True)

        previous_sha = self.detect_current_sha()

        job.stage = "拉取最新 CloudGameManager 代码"
        job.progress = 20
        if (repo_dir / ".git").exists():
            old_repo_sha = self._detect_git_sha_sync(repo_dir)
            await self._run_command(job, [git_bin, "-C", str(repo_dir), "remote", "set-url", "origin", effective_url])
            refspec = f"+refs/heads/{branch}:refs/remotes/origin/{branch}"
            rc, tail = await self._run_command(
                job, [git_bin, "-C", str(repo_dir), "fetch", "--no-tags", "--depth", "1", "origin", refspec]
            )
            if rc != 0:
                raise SelfUpdateError(f"git fetch 失败: {tail}")
            rc, tail = await self._run_command(
                job, [git_bin, "-C", str(repo_dir), "checkout", "-B", branch, "FETCH_HEAD", "--force"]
            )
            if rc != 0:
                raise SelfUpdateError(f"git checkout 失败: {tail}")
            rc, tail = await self._run_command(
                job, [git_bin, "-C", str(repo_dir), "reset", "--hard", "FETCH_HEAD"]
            )
            if rc != 0:
                raise SelfUpdateError(f"git reset 失败: {tail}")
            synced_sha = self._detect_git_sha_sync(repo_dir)
            if old_repo_sha and synced_sha and old_repo_sha != synced_sha:
                self._emit_job_log(job, f"overlay 代码已更新 ({branch}): {old_repo_sha[:12]} -> {synced_sha[:12]}")
            else:
                self._emit_job_log(job, f"overlay 代码已是最新 ({branch}): {(synced_sha or 'n/a')[:12]}")
        else:
            if repo_dir.exists():
                shutil.rmtree(repo_dir, ignore_errors=True)
            rc, tail = await self._run_command(
                job,
                [git_bin, "clone", "--depth", "1", "--branch", branch, effective_url, str(repo_dir)],
            )
            if rc != 0:
                raise SelfUpdateError(f"git clone 失败: {tail}")

        new_sha = self._detect_git_sha_sync(repo_dir)

        job.stage = "同步持久化 Python 依赖"
        job.progress = 50
        await self._install_requirements_if_changed(
            job,
            repo_dir / "requirements.txt",
            hash_file=self.config.self_update_dir / "requirements.sha256",
            target_dir=site_dir,
        )

        target_static = repo_dir / "cloudgame_manager" / "static"
        if update_webui:
            job.stage = "更新 WebUI 静态资源"
            job.progress = 75
            npm_bin = shutil.which("npm")
            built = False
            if npm_bin and not self.config.running_in_docker and (repo_dir / "web" / "package.json").is_file():
                web_dir = repo_dir / "web"
                rc_ci, _ = await self._run_command(job, [npm_bin, "ci"], cwd=web_dir)
                if rc_ci == 0:
                    rc_build, _ = await self._run_command(job, [npm_bin, "run", "build"], cwd=web_dir)
                    built = rc_build == 0
            if not built:
                downloaded = await self._download_and_extract_webui(job, target_static)
                if not downloaded and not (target_static / "index.html").is_file():
                    self._copy_builtin_static_fallback(job, target_static)
        elif not (target_static / "index.html").is_file():
            self._copy_builtin_static_fallback(job, target_static)

        job.stage = "同步原生协议侧车 (cgm-webrtc)"
        job.progress = 85
        await self._sync_native_sidecar(job, repo_dir, previous_sha, new_sha)

        job.stage = "写入自更新激活标记"
        job.progress = 90
        self._write_active_marker(
            {
                "enabled": True,
                "commit_sha": new_sha,
                "previous_sha": previous_sha,
                "updated_at": utc_now_iso(),
                "repo_dir": str(repo_dir),
                "site_packages": str(site_dir),
                "rollback_reason": "",
            }
        )
        return previous_sha, new_sha

    async def _run_host_git_update(
        self,
        job: JobRecord,
        git_bin: str,
        *,
        force: bool,
        update_webui: bool,
    ) -> tuple[str, str]:
        settings = self.settings_store.get()
        branch = (settings.self_update_branch or "main").strip()
        repo_dir = self.app_root
        previous_sha = self.detect_current_sha()

        job.stage = "检查本地工作区状态"
        job.progress = 15
        rc, status_out = await self._run_command(job, [git_bin, "-C", str(repo_dir), "status", "--porcelain"])
        if rc != 0:
            raise SelfUpdateError(f"git status 失败: {status_out}")
        if status_out.strip() and not force:
            raise SelfUpdateError("本地仓库存在未提交修改，拒绝更新（如需强制覆盖请传入 force=true）")

        job.stage = "拉取远程更新"
        job.progress = 35
        refspec = f"+refs/heads/{branch}:refs/remotes/origin/{branch}"
        rc, tail = await self._run_command(job, [git_bin, "-C", str(repo_dir), "fetch", "--no-tags", "origin", refspec])
        if rc != 0:
            raise SelfUpdateError(f"git fetch 失败: {tail}")

        if force:
            rc, tail = await self._run_command(job, [git_bin, "-C", str(repo_dir), "reset", "--hard", "FETCH_HEAD"])
        else:
            rc, tail = await self._run_command(job, [git_bin, "-C", str(repo_dir), "merge", "--ff-only", "FETCH_HEAD"])
        if rc != 0:
            raise SelfUpdateError(f"更新代码失败: {tail}")

        new_sha = self._detect_git_sha_sync(repo_dir)

        job.stage = "同步 Python 依赖"
        job.progress = 60
        await self._install_requirements_if_changed(
            job,
            repo_dir / "requirements.txt",
            hash_file=self.config.manager_dir / "self_update_host_req.sha256",
            target_dir=None,
        )

        if update_webui:
            job.stage = "更新 WebUI 前端资源"
            job.progress = 80
            target_static = repo_dir / "cloudgame_manager" / "static"
            web_changed = not (target_static / "index.html").is_file()
            if previous_sha and new_sha and not _same_sha(previous_sha, new_sha):
                rc_diff, diff_out = await self._run_command(
                    job, [git_bin, "-C", str(repo_dir), "diff", "--name-only", f"{previous_sha}..{new_sha}", "--", "web/"]
                )
                if rc_diff == 0 and diff_out.strip():
                    web_changed = True
            if web_changed:
                npm_bin = shutil.which("npm")
                web_dir = repo_dir / "web"
                built = False
                if npm_bin and (web_dir / "package.json").is_file():
                    if not (web_dir / "node_modules").is_dir():
                        await self._run_command(job, [npm_bin, "ci"], cwd=web_dir)
                    rc_b, tail_b = await self._run_command(job, [npm_bin, "run", "build"], cwd=web_dir)
                    if rc_b == 0:
                        built = True
                    else:
                        self._emit_job_log(job, f"npm run build 失败，尝试下载预构建包: {tail_b}", level="WARNING")
                if not built:
                    await self._download_and_extract_webui(job, target_static)
            else:
                self._emit_job_log(job, "web/ 目录未变更，跳过前端重新构建")

        job.stage = "同步原生协议侧车 (cgm-webrtc)"
        job.progress = 90
        await self._sync_native_sidecar(job, repo_dir, previous_sha, new_sha)

        return previous_sha, new_sha

    async def _run_update_job(
        self,
        job: JobRecord,
        *,
        restart: bool,
        force: bool,
        update_webui: bool,
    ) -> None:
        async with self._lock:
            job.status = "running"
            try:
                git_bin = shutil.which("git")
                if not git_bin:
                    raise SelfUpdateError("未找到 git 命令，无法执行自更新")

                if self.is_overlay_mode:
                    previous_sha, new_sha = await self._run_docker_overlay_update(
                        job, git_bin, update_webui=update_webui
                    )
                else:
                    previous_sha, new_sha = await self._run_host_git_update(
                        job, git_bin, force=force, update_webui=update_webui
                    )

                now_iso = utc_now_iso()
                self._state["remote_sha"] = new_sha or self._state.get("remote_sha", "")
                self._state["previous_sha"] = previous_sha
                self._state["last_updated_at"] = now_iso
                self._state["last_error"] = ""
                self._state["commits"] = []
                self._save_state()

                job.stage = "自更新完成" + ("，准备优雅重启" if restart else "")
                job.progress = 100
                job.status = "succeeded"
                job.finished_at = now_iso
                self._emit_job_log(
                    job,
                    f"CloudGameManager 自更新完成 (commit={new_sha[:12] if new_sha else 'n/a'}, restart={restart})",
                )
                logger.info("Self-update job %s succeeded (commit=%s, restart=%s)", job.job_id, new_sha[:12], restart)

                if restart and self._request_restart_callback is not None:
                    self._schedule_restart(delay_sec=1.2)
            except Exception as err:
                job.status = "failed"
                job.error = str(err)
                job.finished_at = utc_now_iso()
                self._state["last_error"] = str(err)
                self._save_state()
                self._emit_job_log(job, f"自更新失败: {err}", level="ERROR")
                logger.exception("Self-update job %s failed", job.job_id)
            finally:
                self._finalize_job_resources(job)

    def _schedule_restart(self, *, delay_sec: float = 0.8) -> None:
        if self._request_restart_callback is None:
            return

        async def _delayed() -> None:
            await asyncio.sleep(delay_sec)
            res = self._request_restart_callback()
            if asyncio.iscoroutine(res):
                await res

        asyncio.create_task(_delayed(), name="SelfUpdateRestartTrigger")

    async def rollback(self, *, restart: bool = True, force: bool = False) -> dict[str, Any]:
        """Rollback Docker overlay to built-in image, or host git repo to previous_sha."""
        if self.get_active_job() is not None:
            raise SelfUpdateError("正在执行自更新任务，无法回滚")
        self._check_not_busy(force=force)

        async with self._lock:
            if self.is_overlay_mode:
                marker = self._read_active_marker()
                if not marker.get("enabled") and not self.running_from_overlay:
                    raise SelfUpdateError("当前已在内置镜像版本运行，无需回滚")
                marker["enabled"] = False
                marker["rollback_reason"] = "manual rollback via API"
                marker["rolled_back_at"] = utc_now_iso()
                self._write_active_marker(marker)
                logger.warning("Docker self-update overlay disabled; will boot built-in image on restart")
            else:
                previous_sha = str(self._state.get("previous_sha") or "").strip()
                if not previous_sha:
                    raise SelfUpdateError("没有可回滚的历史版本记录 (previous_sha)")
                git_bin = shutil.which("git")
                if not git_bin:
                    raise SelfUpdateError("未找到 git 命令")
                if not force:
                    rc, st = await self._run_command(None, [git_bin, "-C", str(self.app_root), "status", "--porcelain"])
                    if rc != 0 or st.strip():
                        raise SelfUpdateError("本地仓库存在未提交修改，拒绝回滚（如需强制请传 force=true）")
                    rc, tail = await self._run_command(None, [git_bin, "-C", str(self.app_root), "checkout", previous_sha])
                else:
                    rc, tail = await self._run_command(
                        None, [git_bin, "-C", str(self.app_root), "reset", "--hard", previous_sha]
                    )
                if rc != 0:
                    raise SelfUpdateError(f"回滚到 {previous_sha} 失败: {tail}")
                logger.warning("Host git repository rolled back to %s", previous_sha)

        if restart and self._request_restart_callback is not None:
            self._schedule_restart(delay_sec=0.8)
        return self.get_status()

    def start_scheduler(self) -> None:
        if self._scheduler_task is None or self._scheduler_task.done():
            self._stopping = False
            self._scheduler_task = asyncio.create_task(self._daily_check_loop(), name="SelfUpdateScheduler")

    async def stop_scheduler(self) -> None:
        self._stopping = True
        if self._scheduler_task is not None:
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass
            self._scheduler_task = None

    def _is_rolled_back_sha(self, remote_sha: str) -> bool:
        """Return True if remote_sha matches a previously crashed/rolled-back overlay commit."""
        if not remote_sha:
            return False
        marker = self._read_active_marker()
        return (
            not bool(marker.get("enabled", False))
            and bool(str(marker.get("rollback_reason") or "").strip())
            and _same_sha(str(marker.get("commit_sha") or ""), remote_sha)
        )

    async def _run_scheduled_check_once(self, *, now_local: datetime | None = None) -> bool:
        settings = self.settings_store.get()
        if not settings.self_update_auto_check:
            return False
        try:
            norm = validate_hhmm(settings.self_update_check_time)
        except ValueError:
            return False
        hour, minute = (int(p) for p in norm.split(":"))
        ref = now_local or datetime.now().astimezone()
        today = ref.strftime("%Y-%m-%d")
        if self._last_auto_check_date == today:
            return False
        scheduled_today = ref.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if ref < scheduled_today:
            return False

        self._last_auto_check_date = today
        self._state["last_auto_check_date"] = today
        self._save_state()
        logger.info("Running scheduled daily self-update check (%s)", norm)
        try:
            status = await self.check_for_updates()
        except Exception as err:
            logger.warning("Scheduled self-update check failed: %s", err)
            return True

        if settings.self_update_auto_apply and status.get("update_available"):
            remote_sha = str(status.get("remote_sha") or "")
            if self._is_rolled_back_sha(remote_sha):
                logger.warning(
                    "Auto-apply skipped: remote commit %s was previously rolled back; waiting for newer commit or manual apply",
                    remote_sha[:12],
                )
                return True
            busy, reason = (
                self._is_busy_callback() if self._is_busy_callback is not None else (False, "")
            )
            if busy:
                logger.info("Auto-apply skipped because manager is busy: %s", reason)
            elif self.get_active_job() is None:
                logger.info("Manager idle and update available; starting auto-apply self-update")
                self.start_update(restart=True, force=False, update_webui=True)
        return True

    async def _daily_check_loop(self) -> None:
        while not self._stopping:
            try:
                await asyncio.sleep(30.0)
                await self._run_scheduled_check_once()
            except asyncio.CancelledError:
                break
            except Exception as err:
                logger.debug("Self-update scheduler error: %s", err)
