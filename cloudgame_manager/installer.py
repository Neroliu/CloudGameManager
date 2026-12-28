"""Asynchronous game installer / updater / uninstaller with isolated venvs and SSE job logs."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import inspect
import logging
import os
import re
import secrets
import shutil
import sys
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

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


_GITHUB_HTTPS_RE = re.compile(r"https://github\.com/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", re.IGNORECASE)
_LFS_LS_FILES_RE = re.compile(r"^([0-9a-fA-F]{64})\s+([*-])\s+(.+)$")
_LFS_OID_RE = re.compile(r"^oid\s+sha256:([0-9a-fA-F]{64})\s*$", re.MULTILINE)
_LFS_SIZE_RE = re.compile(r"^size\s+(\d+)\s*$", re.MULTILINE)
_GIT_SMUDGE_SKIP_SUBCOMMANDS = frozenset({"clone", "fetch", "checkout", "reset", "submodule"})


def _is_git_smudge_skip_command(cmd: list[str]) -> bool:
    """Return True for git clone/fetch/checkout/reset/submodule so LFS smudge never blocks before _sync_git_lfs()."""
    if not cmd:
        return False
    exe = Path(cmd[0]).name.lower()
    if exe not in ("git", "git.exe"):
        return False
    i = 1
    while i < len(cmd):
        arg = cmd[i]
        if arg in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"):
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        return arg in _GIT_SMUDGE_SKIP_SUBCOMMANDS
    return False


def parse_github_owner_repo(remote_url: str, mirror_prefix: str = "") -> tuple[str, str] | None:
    """Extract (owner, repo) from a GitHub HTTPS URL, stripping any configured or embedded mirror prefix."""
    raw = (remote_url or "").strip()
    if not raw:
        return None
    prefix = (mirror_prefix or "").strip()
    if prefix:
        norm_prefix = prefix if prefix.endswith("/") else (prefix + "/")
        if raw.startswith(norm_prefix):
            raw = raw[len(norm_prefix) :]
        elif raw.startswith(prefix):
            raw = raw[len(prefix) :].lstrip("/")
    m = _GITHUB_HTTPS_RE.search(raw)
    if not m:
        return None
    owner, repo = m.group(1).strip(), m.group(2).strip()
    if not owner or not repo:
        return None
    return owner, repo


def parse_git_lfs_pointer(text: str) -> tuple[str, int] | None:
    """Parse a Git LFS v1 pointer file into (sha256_oid, size_bytes)."""
    if not text or "https://git-lfs.github.com/spec/v1" not in text:
        return None
    oid_m = _LFS_OID_RE.search(text)
    size_m = _LFS_SIZE_RE.search(text)
    if not oid_m or not size_m:
        return None
    return oid_m.group(1).lower(), int(size_m.group(1))


def parse_git_lfs_ls_files(output: str) -> list[tuple[str, bool, str]]:
    """Parse `git lfs ls-files --long` lines into [(oid, is_checked_out, rel_path), ...]."""
    entries: list[tuple[str, bool, str]] = []
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _LFS_LS_FILES_RE.match(line)
        if m:
            entries.append((m.group(1).lower(), m.group(2) == "*", m.group(3)))
    return entries


def build_github_lfs_media_url(owner: str, repo: str, ref: str, rel_path: str, mirror_prefix: str) -> str:
    """Build mirror-accelerated GitHub LFS media URL for direct download."""
    prefix = (mirror_prefix or "").strip()
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    clean_path = rel_path.replace("\\", "/").lstrip("/")
    encoded_path = urllib.parse.quote(clean_path, safe="/")
    media_url = f"https://media.githubusercontent.com/media/{owner}/{repo}/{ref}/{encoded_path}"
    return f"{prefix}{media_url}" if prefix else media_url


def _build_lfs_http_client(proxy_url: str | None = None, *, max_connections: int = 16) -> httpx.AsyncClient:
    """Create a shared Keep-Alive httpx.AsyncClient for Git LFS mirror downloads (enabling HTTP/2 when h2 is installed)."""
    pool_size = max(4, int(max_connections))
    timeout = httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=30.0)
    limits = httpx.Limits(
        max_connections=pool_size,
        max_keepalive_connections=pool_size,
        keepalive_expiry=60.0,
    )
    client_kwargs: dict[str, Any] = {
        "follow_redirects": True,
        "timeout": timeout,
        "limits": limits,
        "http2": importlib.util.find_spec("h2") is not None,
    }
    if proxy_url:
        client_kwargs["proxy"] = proxy_url
    return httpx.AsyncClient(**client_kwargs)


def _resolve_lfs_concurrency() -> int:
    raw = os.environ.get("CGM_LFS_CONCURRENCY", "").strip()
    if raw:
        try:
            return max(1, min(16, int(raw)))
        except ValueError:
            pass
    return 10


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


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

    def _build_cmd_env(self, *, extra_env: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        settings = self.settings_store.get()
        if settings.http_proxy:
            env["HTTP_PROXY"] = settings.http_proxy
            env["http_proxy"] = settings.http_proxy
        if settings.https_proxy:
            env["HTTPS_PROXY"] = settings.https_proxy
            env["https_proxy"] = settings.https_proxy
        env["PYTHONUNBUFFERED"] = "1"
        if extra_env:
            env.update(extra_env)
        return env

    async def _run_command(
        self,
        job: JobRecord,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        eff_extra = dict(extra_env or {})
        if _is_git_smudge_skip_command(cmd) and "GIT_LFS_SKIP_SMUDGE" not in eff_extra:
            eff_extra["GIT_LFS_SKIP_SMUDGE"] = "1"
        self._emit_job_log(job, f"$ {' '.join(cmd)}")
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd) if cwd else None,
            env=self._build_cmd_env(extra_env=eff_extra or None),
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

    async def _git_capture_stdout(self, git_bin: str, repo_dir: Path, args: list[str]) -> tuple[int, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                git_bin,
                "-C",
                str(repo_dir),
                *args,
                env=self._build_cmd_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, _ = await proc.communicate()
            return proc.returncode or 0, out.decode("utf-8", errors="replace").strip()
        except Exception:
            return -1, ""

    async def _download_lfs_object_to_file(
        self,
        url: str,
        tmp_path: Path,
        expected_oid: str,
        expected_size: int | None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[int, float]:
        """Stream an LFS object from mirror URL to tmp_path while verifying SHA-256 and optional size."""
        own_client = client is None
        if own_client:
            settings = self.settings_store.get()
            proxy_url = settings.https_proxy or settings.http_proxy or None
            client = _build_lfs_http_client(proxy_url)

        started = time.monotonic()
        digest = hashlib.sha256()
        total_bytes = 0
        try:
            assert client is not None
            async with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    raise InstallerError(f"HTTP {resp.status_code}")
                with tmp_path.open("wb") as fh:
                    async for chunk in resp.aiter_bytes(chunk_size=256 * 1024):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        digest.update(chunk)
                        total_bytes += len(chunk)
        finally:
            if own_client and client is not None:
                await client.aclose()

        actual_oid = digest.hexdigest().lower()
        if actual_oid != expected_oid.lower():
            raise InstallerError(
                f"SHA256 校验不匹配 (expected={expected_oid[:12]}, got={actual_oid[:12]}, bytes={total_bytes})"
            )
        if expected_size is not None and expected_size > 0 and total_bytes != expected_size:
            raise InstallerError(f"文件大小不匹配 (expected={expected_size}, got={total_bytes})")
        elapsed = max(0.001, time.monotonic() - started)
        return total_bytes, elapsed

    async def _try_sync_git_lfs_via_mirror(
        self,
        job: JobRecord,
        git_bin: str,
        lfs_dir: Path,
        *,
        mirror_prefix: str,
        progress_start: int | None = None,
        progress_end: int | None = None,
    ) -> bool:
        """Download Git LFS objects through git_mirror_prefix via media.githubusercontent.com + local checkout.

        Uses a shared Keep-Alive httpx.AsyncClient and bounded concurrency (default 10) with short
        backoff retries and throttled progress/log updates so large LFS submodules (thousands of files)
        complete quickly without log flooding or stalled progress bars.
        """
        prefix = (mirror_prefix or "").strip()
        if not prefix or not (lfs_dir / ".git").exists():
            return False

        rc_url, origin_url = await self._git_capture_stdout(git_bin, lfs_dir, ["remote", "get-url", "origin"])
        if rc_url != 0 or not origin_url:
            return False
        parsed_repo = parse_github_owner_repo(origin_url, prefix)
        if parsed_repo is None:
            return False
        owner, repo = parsed_repo

        rc_sha, commit_sha = await self._git_capture_stdout(git_bin, lfs_dir, ["rev-parse", "HEAD"])
        if rc_sha != 0 or not commit_sha:
            return False

        rc_gd, git_dir_raw = await self._git_capture_stdout(git_bin, lfs_dir, ["rev-parse", "--git-dir"])
        if rc_gd != 0 or not git_dir_raw:
            return False
        git_dir = Path(git_dir_raw)
        if not git_dir.is_absolute():
            git_dir = (lfs_dir / git_dir).resolve()

        rc_ls, ls_out = await self._git_capture_stdout(git_bin, lfs_dir, ["lfs", "ls-files", "--long"])
        if rc_ls != 0:
            return False
        entries = parse_git_lfs_ls_files(ls_out)
        if not entries:
            return True

        tmp_dir = git_dir / "lfs" / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)

        # Deduplicate by OID and classify already-cached objects vs pending downloads.
        seen_oids: set[str] = set()
        cached_count = 0
        pending: list[tuple[str, str, int | None, Path]] = []
        for oid, is_checked_out, rel_path in entries:
            if oid in seen_oids:
                continue
            seen_oids.add(oid)
            obj_path = git_dir / "lfs" / "objects" / oid[:2] / oid[2:4] / oid
            if obj_path.is_file() and obj_path.stat().st_size > 0:
                try:
                    if await asyncio.to_thread(_sha256_file, obj_path) == oid:
                        cached_count += 1
                        continue
                    obj_path.unlink(missing_ok=True)
                except OSError:
                    pass

            expected_size: int | None = None
            wt_file = lfs_dir / rel_path
            if wt_file.is_file():
                try:
                    if wt_file.stat().st_size <= 2048:
                        ptr = parse_git_lfs_pointer(wt_file.read_text(encoding="utf-8", errors="ignore"))
                        if ptr and ptr[0] == oid:
                            expected_size = ptr[1]
                    elif is_checked_out and await asyncio.to_thread(_sha256_file, wt_file) == oid:
                        obj_path.parent.mkdir(parents=True, exist_ok=True)
                        tmp_copy = tmp_dir / f"{oid}.{uuid.uuid4().hex[:8]}.tmp"
                        shutil.copy2(wt_file, tmp_copy)
                        os.replace(tmp_copy, obj_path)
                        cached_count += 1
                        continue
                except OSError:
                    pass

            pending.append((oid, rel_path, expected_size, obj_path))

        downloaded_count = 0
        total_pending = len(pending)
        if total_pending > 0:
            concurrency = min(_resolve_lfs_concurrency(), total_pending)
            max_retries = 2
            verbose_per_file = total_pending <= 10
            log_step = max(50, total_pending // 20)
            batch_started = time.monotonic()
            last_log_at = batch_started
            total_downloaded_bytes = 0
            completed = 0
            first_error: tuple[str, Exception] | None = None
            abort_event = asyncio.Event()
            sem = asyncio.Semaphore(concurrency)

            if not verbose_per_file:
                self._emit_job_log(
                    job,
                    f"开始通过镜像并发拉取 Git LFS ({lfs_dir.name}): 待下载 {total_pending} 个，已缓存 {cached_count} 个 (并发={concurrency})",
                )

            settings = self.settings_store.get()
            proxy_url = settings.https_proxy or settings.http_proxy or None
            dl_sig = inspect.signature(self._download_lfs_object_to_file)
            supports_client_kwarg = "client" in dl_sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in dl_sig.parameters.values()
            )

            async with _build_lfs_http_client(proxy_url, max_connections=max(16, concurrency)) as shared_client:
                async def _worker(oid: str, rel_path: str, expected_size: int | None, obj_path: Path) -> None:
                    nonlocal downloaded_count, total_downloaded_bytes, completed, last_log_at, first_error
                    if abort_event.is_set():
                        return
                    media_url = build_github_lfs_media_url(owner, repo, commit_sha, rel_path, prefix)
                    async with sem:
                        if abort_event.is_set():
                            return
                        if verbose_per_file:
                            self._emit_job_log(job, f"通过镜像拉取 Git LFS 文件 ({lfs_dir.name}): {rel_path}")
                        last_err: Exception | None = None
                        for attempt in range(max_retries + 1):
                            if abort_event.is_set():
                                return
                            tmp_file = tmp_dir / f"{oid}.{uuid.uuid4().hex[:8]}.tmp"
                            try:
                                if supports_client_kwarg:
                                    size_bytes, elapsed = await self._download_lfs_object_to_file(
                                        media_url, tmp_file, oid, expected_size, client=shared_client
                                    )
                                else:
                                    size_bytes, elapsed = await self._download_lfs_object_to_file(
                                        media_url, tmp_file, oid, expected_size
                                    )
                                obj_path.parent.mkdir(parents=True, exist_ok=True)
                                os.replace(tmp_file, obj_path)
                                downloaded_count += 1
                                completed += 1
                                total_downloaded_bytes += size_bytes

                                if progress_start is not None and progress_end is not None and progress_end > progress_start:
                                    ratio = completed / total_pending
                                    new_prog = progress_start + int(ratio * (progress_end - progress_start))
                                    if new_prog > job.progress:
                                        job.progress = min(progress_end, new_prog)
                                if not verbose_per_file:
                                    job.stage = f"拉取 Git LFS ({lfs_dir.name} {completed}/{total_pending})"

                                if verbose_per_file:
                                    mb = size_bytes / (1024 * 1024)
                                    speed_mb = mb / elapsed
                                    self._emit_job_log(
                                        job,
                                        f"镜像 LFS 下载并校验成功: {rel_path} ({mb:.2f} MB, {speed_mb:.2f} MB/s, sha256={oid[:12]})",
                                    )
                                else:
                                    now = time.monotonic()
                                    if completed == total_pending or completed % log_step == 0 or (now - last_log_at) >= 5.0:
                                        last_log_at = now
                                        elapsed_total = max(0.001, now - batch_started)
                                        total_mb = total_downloaded_bytes / (1024 * 1024)
                                        avg_speed = total_mb / elapsed_total
                                        pct = int((completed * 100) / total_pending)
                                        self._emit_job_log(
                                            job,
                                            f"镜像 LFS 进度 ({lfs_dir.name}): {completed}/{total_pending} ({pct}%), "
                                            f"已下载 {total_mb:.2f} MB, 平均 {avg_speed:.2f} MB/s",
                                        )
                                return
                            except Exception as err:
                                tmp_file.unlink(missing_ok=True)
                                last_err = err
                                if attempt < max_retries and not abort_event.is_set():
                                    err_str = str(err)
                                    delay = (1.5 * (attempt + 1)) if "429" in err_str else (0.5 * (attempt + 1))
                                    await asyncio.sleep(delay)
                                    continue
                                break

                        if first_error is None and last_err is not None:
                            first_error = (rel_path, last_err)
                        abort_event.set()

                tasks = [asyncio.create_task(_worker(*item)) for item in pending]
                await asyncio.gather(*tasks, return_exceptions=True)

            if first_error is not None:
                failed_path, failed_err = first_error
                self._emit_job_log(
                    job,
                    f"通过镜像下载 LFS 文件失败 ({failed_path}: {failed_err}，已完成 {downloaded_count}/{total_pending})，将回退原生 git lfs pull",
                    level="WARNING",
                )
                return False

            if not verbose_per_file:
                total_elapsed = max(0.001, time.monotonic() - batch_started)
                total_mb = total_downloaded_bytes / (1024 * 1024)
                self._emit_job_log(
                    job,
                    f"镜像 LFS 批量下载完成 ({lfs_dir.name}): {downloaded_count} 个文件 ({total_mb:.2f} MB, "
                    f"耗时 {total_elapsed:.1f}s, 平均 {total_mb / total_elapsed:.2f} MB/s)",
                )

        self._emit_job_log(
            job,
            f"Git LFS 镜像缓存就绪 ({lfs_dir.name}: 新下载 {downloaded_count} 个，复用缓存 {cached_count} 个)，执行本地 git lfs checkout...",
        )
        rc_co, tail_co = await self._run_command(job, [git_bin, "-C", str(lfs_dir), "lfs", "checkout"])
        if rc_co != 0:
            self._emit_job_log(
                job,
                f"git lfs checkout 失败 ({lfs_dir.name}: {tail_co})，将回退原生 git lfs pull",
                level="WARNING",
            )
            return False
        return True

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
        base_prog = max(job.progress, 25)
        span_total = 9  # Advance smoothly within e.g. 25..34 (install) or 35..44 (update)
        per_dir_span = max(1, span_total // max(1, len(lfs_dirs)))
        for idx, lfs_dir in enumerate(lfs_dirs):
            p_start = base_prog + idx * per_dir_span
            p_end = base_prog + (idx + 1) * per_dir_span
            job.stage = f"拉取 Git LFS 资源 ({lfs_dir.name})"
            self._emit_job_log(job, f"拉取 Git LFS 资源 ({lfs_dir.name})...")
            if mirror_prefix.strip():
                if await self._try_sync_git_lfs_via_mirror(
                    job,
                    git_bin,
                    lfs_dir,
                    mirror_prefix=mirror_prefix,
                    progress_start=p_start,
                    progress_end=p_end,
                ):
                    continue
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
        transport_mode: str | None = None,
        skip_deps: bool = False,
        reinstall: bool = False,
    ) -> JobRecord:
        adapter = self.catalog.get(game_id)
        if adapter is None:
            raise InstallerError(f"不支持的游戏项目: {game_id}")
        active = self.get_active_job_for_game(game_id)
        if active is not None:
            raise InstallerError(f"游戏 {game_id} 正在执行 {active.action} 任务 ({active.job_id})，请稍候")

        raw_transport = (
            transport_mode
            if (transport_mode is not None and str(transport_mode).strip())
            else adapter.spec.default_transport_mode
        )
        try:
            normalized_transport_mode = validate_transport_mode(str(raw_transport))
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
                        transport_mode or (existing.transport_mode if existing else adapter.spec.default_transport_mode)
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

    async def check_game_update(self, game_id: str) -> dict[str, Any]:
        """Check remote Git HEAD commit for an installed game without modifying files."""
        adapter = self.catalog.get(game_id)
        if adapter is None:
            raise InstallerError(f"不支持的游戏项目: {game_id}")
        existing = self.instance_store.get(game_id)
        if existing is None or not existing.installed:
            raise InstallerError(f"游戏 {game_id} 尚未安装")

        checked_at = utc_now_iso()
        branch = (existing.branch or adapter.spec.default_branch or "main").strip()
        repo_url = (existing.repo_url or adapter.spec.default_repo_url or "").strip()
        current_sha = (existing.commit_sha or "").strip()

        if existing.install_mode == "local":
            return {
                "game_id": game_id,
                "install_mode": "local",
                "repo_url": repo_url,
                "branch": branch,
                "current_sha": current_sha,
                "remote_sha": "",
                "update_available": False,
                "checked_at": checked_at,
                "message": "本地源码模式不支持远程更新检查",
            }

        git_bin = shutil.which("git")
        if not git_bin:
            raise InstallerError("未找到 git 命令，无法检查远程更新")

        repo_dir = self.config.game_dir(game_id) / "repo"
        if not current_sha and (repo_dir / ".git").exists():
            rc_head, out_head = await self._git_capture_stdout(git_bin, repo_dir, ["rev-parse", "HEAD"])
            if rc_head == 0 and out_head:
                current_sha = out_head.strip()

        mirror_prefix = self.settings_store.get().git_mirror_prefix
        candidates: list[str] = []
        if repo_url:
            eff_url = apply_git_mirror(repo_url, mirror_prefix)
            if eff_url:
                candidates.append(eff_url)
            if repo_url not in candidates:
                candidates.append(repo_url)

        remote_sha = ""
        last_err = ""
        ref = f"refs/heads/{branch}"
        env = self._build_cmd_env()
        env["GIT_TERMINAL_PROMPT"] = "0"

        for url in candidates:
            try:
                proc = await asyncio.create_subprocess_exec(
                    git_bin,
                    "ls-remote",
                    url,
                    ref,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                )
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=15.0)
                if proc.returncode == 0:
                    out_txt = stdout_b.decode("utf-8", errors="replace").strip()
                    for line in out_txt.splitlines():
                        parts = line.split()
                        if parts and len(parts[0]) >= 7:
                            remote_sha = parts[0].strip()
                            break
                    if remote_sha:
                        break
                    last_err = f"远程分支 {branch} 未找到提交记录"
                else:
                    last_err = stderr_b.decode("utf-8", errors="replace").strip() or f"git ls-remote exit={proc.returncode}"
            except asyncio.TimeoutError:
                last_err = f"连接远程仓库超时 ({url})"
            except Exception as exc:
                last_err = str(exc)

        if not remote_sha:
            raise InstallerError(f"检查 {game_id} 远程更新失败: {last_err or '未知错误'}")

        cur_low = current_sha.lower()
        rem_low = remote_sha.lower()
        same = bool(cur_low and (cur_low == rem_low or rem_low.startswith(cur_low) or cur_low.startswith(rem_low)))
        update_available = bool(rem_low) and not same
        msg = (
            f"发现新版本 ({current_sha[:7] or 'unknown'} -> {remote_sha[:7]})"
            if update_available
            else f"已是最新版本 ({remote_sha[:7]})"
        )
        return {
            "game_id": game_id,
            "install_mode": existing.install_mode,
            "repo_url": repo_url,
            "branch": branch,
            "current_sha": current_sha,
            "remote_sha": remote_sha,
            "update_available": update_available,
            "checked_at": checked_at,
            "message": msg,
        }
