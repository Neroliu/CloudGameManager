"""Unit tests for OkefAdapter and submodule sync in CloudGameManager."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from cloudgame_manager.catalog import GameCatalog
from cloudgame_manager.catalog.okef import OkefAdapter
from cloudgame_manager.config import ManagerConfig
from cloudgame_manager.installer import GameInstaller
from cloudgame_manager.logging_setup import LogManager
from cloudgame_manager.models import GameInstanceRecord, JobRecord, ManagerSettings, QueuedTask
from cloudgame_manager.storage import InstanceStore, SettingsStore


def test_catalog_registers_okef_adapter():
    catalog = GameCatalog()
    assert "okww" in catalog.list_ids()
    assert "m7a" in catalog.list_ids()
    assert "okef" in catalog.list_ids()
    adapter = catalog.get("okef")
    assert isinstance(adapter, OkefAdapter)
    assert adapter.spec.default_port == 15076
    assert adapter.spec.default_branch == "master"
    assert adapter.spec.supports_cdp is True
    assert adapter.spec.supports_webui_proxy is True
    assert "qrcode_login" in adapter.spec.capabilities
    assert "shared_browser_cdp" in adapter.spec.capabilities


def test_okef_install_launch_and_env(tmp_path: Path):
    adapter = OkefAdapter()
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    game_dir = tmp_path / "game"
    profiles_dir = tmp_path / "profiles"
    venv_python = tmp_path / "venv" / "bin" / "python"

    steps_uv = adapter.build_install_commands(
        repo_dir=repo_dir,
        venv_python=venv_python,
        use_uv=True,
        pypi_index_url="https://pypi.example/simple",
    )
    assert len(steps_uv) == 2
    assert "requirements.txt" in " ".join(steps_uv[0][1])
    assert "--index-url" in steps_uv[0][1]
    assert "ok-script==3.0.18" in steps_uv[1][0]
    assert "ok-script==3.0.18" in steps_uv[1][1]
    assert "--no-deps" in steps_uv[1][1]

    steps_pip = adapter.build_install_commands(
        repo_dir=repo_dir,
        venv_python=venv_python,
        use_uv=False,
    )
    assert "-m" in steps_pip[0][1] and "pip" in steps_pip[0][1]
    assert "ok-script==3.0.18" in steps_pip[1][0]
    assert "ok-script==3.0.18" in steps_pip[1][1]
    assert "--no-deps" in steps_pip[1][1]

    inst = GameInstanceRecord(
        game_id="okef",
        port=15076,
        internal_token="secret-okef-tok",
        browser_mode="cdp",
        extra_env={"OKEF_DAILY_TIME": "05:00"},
    )
    adapter.post_install(
        instance=inst,
        game_dir=game_dir,
        repo_dir=repo_dir,
        browser_profiles_dir=profiles_dir,
    )
    assert (game_dir / "configs" / "devices.json").is_file()
    assert (game_dir / "logs").is_dir()
    assert (profiles_dir / "okef").is_dir()
    assert (repo_dir / "cache" / "playwright_headless").is_symlink()

    cmd = adapter.build_launch_command(
        instance=inst,
        game_dir=game_dir,
        repo_dir=repo_dir,
        venv_python=venv_python,
    )
    assert cmd[0] == str(venv_python)
    assert str(repo_dir / "main_headless.py") in cmd
    assert "--serve" in cmd
    assert "--no-scheduler" in cmd
    assert "15076" in cmd

    settings = ManagerSettings(browser_headless=True, browser_path="/usr/bin/chromium")
    env = adapter.build_launch_env(
        instance=inst,
        game_dir=game_dir,
        repo_dir=repo_dir,
        settings=settings,
        browser_cdp_url="http://127.0.0.1:9222",
        browser_profiles_dir=profiles_dir,
    )
    assert env["OKEF_ACCESS_TOKEN"] == "secret-okef-tok"
    assert env["OKEF_CDP_URL"] == "http://127.0.0.1:9222"
    assert env["CGM_BROWSER_CDP_URL"] == "http://127.0.0.1:9222"
    assert env["OKEF_PROFILE_ROOT"] == str(profiles_dir / "okef")
    assert env["OKEF_ISOLATE_TASK_WORKER"] == "false"
    assert env["OKEF_BROWSER_PATH"] == "/usr/bin/chromium"
    assert env["OKEF_DAILY_TIME"] == "05:00"
    assert env["CGM_GAME_ID"] == "okef"


@pytest.mark.asyncio
async def test_okef_execute_queued_task_and_abort():
    adapter = OkefAdapter()
    inst = GameInstanceRecord(game_id="okef", port=15076, internal_token="tok-ef", browser_mode="cdp")
    poll_count = {"n": 0}
    stopped = {"called": False}
    seen_body: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer tok-ef"
        if request.url.path == "/api/task/single":
            import json

            seen_body.update(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"success": True, "message": "started", "data": {"running": True}})
        if request.url.path == "/api/task/status":
            poll_count["n"] += 1
            if poll_count["n"] == 1:
                return httpx.Response(200, json={"success": True, "data": {"running": True}})
            return httpx.Response(
                200,
                json={"success": True, "data": {"running": False, "last_exit_code": 0, "last_error": ""}},
            )
        if request.url.path == "/api/task/stop":
            stopped["called"] = True
            return httpx.Response(200, json={"success": True})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        task = QueuedTask(
            task_id="t-ef-1",
            game_id="okef",
            kind="single_task",
            account_tag="acc-a",
            payload={"task": "DailyTask", "poll_interval": 0.01},
        )
        res = await adapter.execute_queued_task(
            client=client,
            base_url="http://127.0.0.1:15076",
            instance=inst,
            task=task,
            stop_event=asyncio.Event(),
        )
        assert res["last_exit_code"] == 0
        assert seen_body["task"] == "DailyTask"
        assert seen_body["account_tag"] == "acc-a"
        assert seen_body["isolate_worker"] is False
        assert poll_count["n"] == 2

        await adapter.abort_running_task(client=client, base_url="http://127.0.0.1:15076", instance=inst)
        assert stopped["called"] is True


@pytest.mark.asyncio
async def test_installer_sync_submodules_with_mirror_and_fallback(tmp_path: Path):
    cfg = ManagerConfig(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    settings_store = SettingsStore(cfg)
    instance_store = InstanceStore(cfg)
    log_manager = LogManager(cfg)
    installer = GameInstaller(cfg, GameCatalog(), settings_store, instance_store, log_manager)

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / ".gitmodules").write_text("[submodule \"ok_templates\"]\n\tpath = ok_templates\n", encoding="utf-8")

    job = JobRecord(job_id="j1", game_id="okef", action="install", log_file=str(cfg.job_logs_dir / "j1.log"))
    commands: list[list[str]] = []

    async def fake_run(j, cmd, cwd=None):
        commands.append(cmd)
        # Simulate shallow submodule fetch failing, then full depth succeeding
        if "--depth" in cmd:
            return 1, "fatal: shallow fetch rejected"
        return 0, "ok"

    installer._run_command = fake_run  # type: ignore[method-assign]
    await installer._sync_submodules(
        job,
        "git",
        repo_dir,
        mirror_prefix="https://ghproxy.example/",
        submodule_paths=["assets/nav-grid-data"],
    )

    assert len(commands) == 3
    assert commands[0][-5:] == ["submodule", "sync", "--recursive", "--", "assets/nav-grid-data"]
    assert "url.https://ghproxy.example/https://github.com/.insteadOf=https://github.com/" in commands[1]
    assert "--depth" in commands[1]
    assert commands[1][-2:] == ["--", "assets/nav-grid-data"]
    assert "--depth" not in commands[2]
    assert commands[2][-5:] == ["update", "--init", "--recursive", "--", "assets/nav-grid-data"]


@pytest.mark.asyncio
async def test_installer_git_lfs_root_and_submodule_and_opt_in_submodules(tmp_path: Path):
    from unittest.mock import patch

    cfg = ManagerConfig(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    settings_store = SettingsStore(cfg)
    instance_store = InstanceStore(cfg)
    log_manager = LogManager(cfg)
    catalog = GameCatalog()
    installer = GameInstaller(cfg, catalog, settings_store, instance_store, log_manager)

    # Verify opt-in submodule sync defaults across all 5 adapters
    assert catalog.get("okef").spec.sync_submodules is True
    assert catalog.get("m7a").spec.sync_submodules is False
    assert catalog.get("oknte").spec.sync_submodules is False
    assert catalog.get("bgi").spec.sync_submodules is False
    assert catalog.get("okww").spec.sync_submodules is False

    # Verify _sync_git_lfs pulls BOTH root repo_dir AND submodule when .gitattributes has filter=lfs
    repo_dir = tmp_path / "repo"
    sub_dir = repo_dir / "assets" / "nav-grid-data"
    sub_dir.mkdir(parents=True)
    (repo_dir / ".gitattributes").write_text("*.onnx filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")
    (sub_dir / ".gitattributes").write_text("*.npz filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")

    job = JobRecord(job_id="j2", game_id="okef", action="install", log_file=str(cfg.job_logs_dir / "j2.log"))
    lfs_cmds: list[list[str]] = []

    async def fake_run(j, cmd, cwd=None):
        lfs_cmds.append(cmd)
        return 0, "ok"

    installer._run_command = fake_run  # type: ignore[method-assign]
    with patch("cloudgame_manager.installer.shutil.which", return_value="/usr/bin/git-lfs"):
        await installer._sync_git_lfs(
            job,
            "git",
            repo_dir,
            mirror_prefix="https://ghproxy.example/",
            submodule_paths=["assets/nav-grid-data"],
        )

    assert len(lfs_cmds) == 2
    assert str(repo_dir) in lfs_cmds[0] and lfs_cmds[0][-2:] == ["lfs", "pull"]
    assert str(sub_dir) in lfs_cmds[1] and lfs_cmds[1][-2:] == ["lfs", "pull"]
    assert any("insteadOf=https://github.com/" in arg for arg in lfs_cmds[0])


@pytest.mark.asyncio
async def test_installer_git_lfs_mirror_fast_path_sha256_and_fallback(tmp_path: Path):
    import hashlib
    from unittest.mock import patch
    from cloudgame_manager.installer import (
        _is_git_smudge_skip_command,
        build_github_lfs_media_url,
        parse_git_lfs_ls_files,
        parse_git_lfs_pointer,
        parse_github_owner_repo,
    )

    # 1. Pure helper checks: smudge-skip detection & URL/pointer parsing
    assert _is_git_smudge_skip_command(["git", "clone", "--depth", "1", "https://example.com/a.git", "dir"]) is True
    assert _is_git_smudge_skip_command(["git", "-C", "/tmp/r", "checkout", "-B", "main", "FETCH_HEAD"]) is True
    assert _is_git_smudge_skip_command(["git", "-C", "/tmp/r", "-c", "a=b", "submodule", "update"]) is True
    assert _is_git_smudge_skip_command(["git", "-C", "/tmp/r", "lfs", "pull"]) is False
    assert _is_git_smudge_skip_command(["git", "-C", "/tmp/r", "lfs", "checkout"]) is False
    assert _is_git_smudge_skip_command(["python", "-m", "pip", "install", "foo"]) is False

    assert parse_github_owner_repo("https://gh-proxy.com/https://github.com/Neroliu/ok-end-field.git", "https://gh-proxy.com/") == ("Neroliu", "ok-end-field")
    assert parse_github_owner_repo("https://github.com/Neroliu/ok-end-field", "https://gh-proxy.com") == ("Neroliu", "ok-end-field")
    assert parse_github_owner_repo("https://gitee.com/foo/bar.git", "https://gh-proxy.com/") is None

    blob = b"fake-onnx-model-binary-content-1234567890"
    oid = hashlib.sha256(blob).hexdigest()
    ptr_text = f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(blob)}\n"
    assert parse_git_lfs_pointer(ptr_text) == (oid, len(blob))
    assert parse_git_lfs_ls_files(f"{oid} - assets/best.onnx\n") == [(oid, False, "assets/best.onnx")]
    assert build_github_lfs_media_url("Neroliu", "ok-end-field", "a" * 40, "assets/best model.onnx", "https://gh-proxy.com") == (
        f"https://gh-proxy.com/https://media.githubusercontent.com/media/Neroliu/ok-end-field/{'a' * 40}/assets/best%20model.onnx"
    )

    # 2. Mirror fast-path populates <git_dir>/lfs/objects/<oid[:2]>/<oid[2:4]>/<oid> & runs local `git lfs checkout`
    cfg = ManagerConfig(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    installer = GameInstaller(cfg, GameCatalog(), SettingsStore(cfg), InstanceStore(cfg), LogManager(cfg))

    repo_dir = tmp_path / "repo"
    git_dir = repo_dir / ".git"
    (repo_dir / "assets").mkdir(parents=True)
    git_dir.mkdir(parents=True)
    (repo_dir / ".gitattributes").write_text("*.onnx filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")
    (repo_dir / "assets" / "best.onnx").write_text(ptr_text, encoding="utf-8")

    job = JobRecord(job_id="j_lfs", game_id="okef", action="install", log_file=str(cfg.job_logs_dir / "j_lfs.log"))
    run_cmds: list[list[str]] = []
    downloaded_urls: list[str] = []

    async def fake_git_capture(git_bin, rdir, args):
        if args == ["remote", "get-url", "origin"]:
            return 0, "https://gh-proxy.com/https://github.com/Neroliu/ok-end-field.git"
        if args == ["rev-parse", "HEAD"]:
            return 0, "b" * 40
        if args == ["rev-parse", "--git-dir"]:
            return 0, ".git"
        if args == ["lfs", "ls-files", "--long"]:
            return 0, f"{oid} - assets/best.onnx"
        return 1, ""

    async def fake_download(url, tmp_path_arg, expected_oid, expected_size):
        downloaded_urls.append(url)
        assert expected_oid == oid
        assert expected_size == len(blob)
        tmp_path_arg.write_bytes(blob)
        return len(blob), 0.01

    async def fake_run(j, cmd, cwd=None):
        run_cmds.append(cmd)
        return 0, "ok"

    installer._git_capture_stdout = fake_git_capture  # type: ignore[method-assign]
    installer._download_lfs_object_to_file = fake_download  # type: ignore[method-assign]
    installer._run_command = fake_run  # type: ignore[method-assign]

    with patch("cloudgame_manager.installer.shutil.which", return_value="/usr/bin/git-lfs"):
        await installer._sync_git_lfs(job, "git", repo_dir, mirror_prefix="https://gh-proxy.com/")

    obj_path = git_dir / "lfs" / "objects" / oid[:2] / oid[2:4] / oid
    assert obj_path.is_file() and obj_path.read_bytes() == blob
    assert downloaded_urls == [
        f"https://gh-proxy.com/https://media.githubusercontent.com/media/Neroliu/ok-end-field/{'b' * 40}/assets/best.onnx"
    ]
    assert len(run_cmds) == 1 and run_cmds[0][-2:] == ["lfs", "checkout"]

    # 3. Second sync reuses verified local cache with ZERO HTTP download
    run_cmds.clear()
    downloaded_urls.clear()
    with patch("cloudgame_manager.installer.shutil.which", return_value="/usr/bin/git-lfs"):
        await installer._sync_git_lfs(job, "git", repo_dir, mirror_prefix="https://gh-proxy.com/")
    assert downloaded_urls == []
    assert len(run_cmds) == 1 and run_cmds[0][-2:] == ["lfs", "checkout"]

    # 4. Mirror failure cleans up and falls back cleanly to native `git lfs pull`
    obj_path.unlink()
    run_cmds.clear()

    async def failing_download(url, tmp_path_arg, expected_oid, expected_size):
        tmp_path_arg.write_bytes(b"corrupted-html-502")
        raise InstallerError("SHA256 校验不匹配")

    installer._download_lfs_object_to_file = failing_download  # type: ignore[method-assign]
    with patch("cloudgame_manager.installer.shutil.which", return_value="/usr/bin/git-lfs"):
        await installer._sync_git_lfs(job, "git", repo_dir, mirror_prefix="https://gh-proxy.com/")
    assert not obj_path.exists()
    assert len(run_cmds) == 1 and run_cmds[0][-2:] == ["lfs", "pull"]


@pytest.mark.asyncio
async def test_installer_git_lfs_concurrent_shared_client_retry_and_progress_throttling(tmp_path: Path):
    import asyncio
    import hashlib
    from unittest.mock import patch

    cfg = ManagerConfig(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    installer = GameInstaller(cfg, GameCatalog(), SettingsStore(cfg), InstanceStore(cfg), LogManager(cfg))

    repo_dir = tmp_path / "nav-grid-data"
    git_dir = repo_dir / ".git"
    repo_dir.mkdir(parents=True)
    git_dir.mkdir(parents=True)
    (repo_dir / ".gitattributes").write_text("*.npz filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")

    # 60 LFS files to trigger batch/throttled logging (>10 files) and bounded concurrency
    blobs: dict[str, bytes] = {}
    ls_lines: list[str] = []
    for idx in range(60):
        data = f"grid-tile-{idx:04d}".encode("utf-8")
        oid = hashlib.sha256(data).hexdigest()
        blobs[oid] = data
        ls_lines.append(f"{oid} - tile_{idx:04d}.npz")

    job = JobRecord(job_id="j_batch", game_id="okef", action="install", progress=25, log_file=str(cfg.job_logs_dir / "j_batch.log"))
    emitted_logs: list[str] = []
    orig_emit = installer._emit_job_log

    def spy_emit(j, msg, *, level="INFO"):
        emitted_logs.append(msg)
        orig_emit(j, msg, level=level)

    installer._emit_job_log = spy_emit  # type: ignore[method-assign]

    async def fake_git_capture(git_bin, rdir, args):
        if args == ["remote", "get-url", "origin"]:
            return 0, "https://github.com/ok-oldking/nav-grid-data.git"
        if args == ["rev-parse", "HEAD"]:
            return 0, "c" * 40
        if args == ["rev-parse", "--git-dir"]:
            return 0, ".git"
        if args == ["lfs", "ls-files", "--long"]:
            return 0, "\n".join(ls_lines)
        return 1, ""

    client_ids: set[int] = set()
    in_flight = 0
    max_in_flight = 0
    flaky_attempts = 0
    flaky_oid = next(iter(blobs.keys()))
    run_cmds: list[list[str]] = []

    async def fake_download(url, tmp_path_arg, expected_oid, expected_size, *, client=None):
        nonlocal in_flight, max_in_flight, flaky_attempts
        assert client is not None
        client_ids.add(id(client))
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.01)
            if expected_oid == flaky_oid and flaky_attempts == 0:
                flaky_attempts += 1
                raise InstallerError("HTTP 502")
            data = blobs[expected_oid]
            tmp_path_arg.write_bytes(data)
            return len(data), 0.01
        finally:
            in_flight -= 1

    async def fake_run(j, cmd, cwd=None):
        run_cmds.append(cmd)
        return 0, "ok"

    installer._git_capture_stdout = fake_git_capture  # type: ignore[method-assign]
    installer._download_lfs_object_to_file = fake_download  # type: ignore[method-assign]
    installer._run_command = fake_run  # type: ignore[method-assign]

    with patch("cloudgame_manager.installer.shutil.which", return_value="/usr/bin/git-lfs"):
        await installer._sync_git_lfs(job, "git", repo_dir, mirror_prefix="https://gh-proxy.com/")

    # Shared Keep-Alive client reused across all 60 files
    assert len(client_ids) == 1
    # Genuine concurrency achieved and bounded <= 10
    assert 2 <= max_in_flight <= 10
    # Transient 502 retried and recovered cleanly without falling back to git lfs pull
    assert flaky_attempts == 1
    assert len(run_cmds) == 1 and run_cmds[0][-2:] == ["lfs", "checkout"]
    # All 60 objects stored in .git/lfs/objects/
    for oid, data in blobs.items():
        obj_path = git_dir / "lfs" / "objects" / oid[:2] / oid[2:4] / oid
        assert obj_path.is_file() and obj_path.read_bytes() == data
    # Job progress advanced beyond initial 25% and logs were throttled (not 120 lines!)
    assert job.progress > 25
    assert len(emitted_logs) < 15
