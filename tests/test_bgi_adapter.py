"""Tests for BetterGI (better-genshin-impact / bgi) dual-mode adapter and non-Python installer support."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from cloudgame_manager.catalog import GameCatalog
from cloudgame_manager.catalog.bgi import BgiAdapter
from cloudgame_manager.models import GameInstanceRecord, ManagerSettings, QueuedTask


def test_bgi_registered_in_default_catalog():
    catalog = GameCatalog()
    adapter = catalog.get("bgi")
    assert adapter is not None
    assert isinstance(adapter, BgiAdapter)
    assert adapter.spec.id == "bgi"
    assert adapter.spec.default_port == 15078
    assert adapter.spec.runtime_type == "dotnet"
    assert adapter.spec.supports_cdp is True
    assert adapter.spec.supports_webui_proxy is True
    assert "qrcode_login" in adapter.spec.capabilities
    assert "shared_browser_cdp" in adapter.spec.capabilities


def test_bgi_dual_mode_install_dotnet_source_vs_release_download(tmp_path: Path):
    adapter = BgiAdapter()
    game_dir = tmp_path / "games" / "bgi"
    repo_dir = game_dir / "repo"
    csproj = repo_dir / "BetterGenshinImpact.Headless" / "BetterGenshinImpact.Headless.csproj"
    csproj.parent.mkdir(parents=True)
    csproj.write_text("<Project />", encoding="utf-8")

    # Mode 1: .NET 10 SDK available -> dotnet publish from source
    with (
        patch("cloudgame_manager.catalog.bgi.shutil.which", return_value="/usr/local/bin/dotnet"),
        patch("cloudgame_manager.catalog.bgi._has_dotnet10_sdk", return_value=True),
    ):
        steps = adapter.build_runtime_install_commands(
            game_dir=game_dir,
            repo_dir=repo_dir,
            venv_python=game_dir / "venv" / "bin" / "python",
            use_uv=True,
        )
    assert len(steps) == 1
    label, cmd = steps[0]
    assert "源码构建" in label
    assert cmd[:3] == ["/usr/local/bin/dotnet", "publish", str(csproj)]
    assert str(game_dir / "bin") in cmd

    # Mode 2a: dotnet exists but NOT .NET 10 SDK (e.g. .NET 8 or runtime-only) -> fallback to release download
    with (
        patch("cloudgame_manager.catalog.bgi.shutil.which", return_value="/usr/local/bin/dotnet"),
        patch("cloudgame_manager.catalog.bgi._has_dotnet10_sdk", return_value=False),
        patch("cloudgame_manager.catalog.bgi._detect_linux_arch", return_value="x64"),
    ):
        steps_fallback = adapter.build_runtime_install_commands(
            game_dir=game_dir,
            repo_dir=repo_dir,
            venv_python=game_dir / "venv" / "bin" / "python",
            use_uv=True,
        )
    assert "预构建" in steps_fallback[0][0]

    # Mode 2b: no dotnet SDK -> download self-contained GitHub release archive (with mirror prefix)
    with (
        patch("cloudgame_manager.catalog.bgi.shutil.which", return_value=None),
        patch("cloudgame_manager.catalog.bgi._detect_linux_arch", return_value="x64"),
    ):
        steps = adapter.build_runtime_install_commands(
            game_dir=game_dir,
            repo_dir=repo_dir,
            venv_python=game_dir / "venv" / "bin" / "python",
            use_uv=True,
            git_mirror_prefix="https://ghproxy.example/",
        )
    assert len(steps) == 1
    label, cmd = steps[0]
    assert "预构建" in label
    assert cmd[1] == "-c"
    assert "https://ghproxy.example/https://github.com/Neroliu/better-genshin-impact/releases/download/headless-latest/" in cmd[2]

    # Unsupported arm64 without BGI_RELEASE_ARCHIVE_URL raises clear error
    with (
        patch("cloudgame_manager.catalog.bgi.shutil.which", return_value=None),
        patch("cloudgame_manager.catalog.bgi._detect_linux_arch", return_value="arm64"),
        patch.dict("os.environ", {"BGI_RELEASE_ARCHIVE_URL": ""}, clear=False),
    ):
        with pytest.raises(RuntimeError, match="linux-x64"):
            adapter.build_runtime_install_commands(
                game_dir=game_dir,
                repo_dir=repo_dir,
                venv_python=game_dir / "venv" / "bin" / "python",
                use_uv=True,
            )


def test_bgi_launch_command_and_env(tmp_path: Path):
    adapter = BgiAdapter()
    game_dir = tmp_path / "games" / "bgi"
    repo_dir = game_dir / "repo"
    profiles_dir = tmp_path / "profiles"
    instance = GameInstanceRecord(
        game_id="bgi",
        port=15078,
        internal_token="bgi-secret",
        browser_mode="cdp",
        extra_env={"BGI_CUSTOM_FLAG": "1"},
    )
    adapter.post_install(
        instance=instance,
        game_dir=game_dir,
        repo_dir=repo_dir,
        browser_profiles_dir=profiles_dir,
    )
    assert (game_dir / "userdata").is_dir()
    assert (game_dir / "logs").is_dir()
    assert (profiles_dir / "bgi").is_dir()

    # Native self-contained executable takes precedence when executable
    native_exe = game_dir / "bin" / "BetterGI.Headless"
    native_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    native_exe.chmod(0o755)
    cmd = adapter.build_launch_command(
        instance=instance,
        game_dir=game_dir,
        repo_dir=repo_dir,
        venv_python=game_dir / "venv" / "bin" / "python",
    )
    assert cmd[0] == str(native_exe)
    assert "--port" in cmd and "15078" in cmd
    assert "--no-scheduler" in cmd

    # Framework-dependent publish (native_exe + dll WITHOUT libhostfxr.so) prefers `dotnet <dll>`
    dll = game_dir / "bin" / "BetterGI.Headless.dll"
    dll.write_bytes(b"dll")
    with patch("cloudgame_manager.catalog.bgi.shutil.which", return_value="/usr/local/bin/dotnet"):
        cmd_fd = adapter.build_launch_command(
            instance=instance,
            game_dir=game_dir,
            repo_dir=repo_dir,
            venv_python=game_dir / "venv" / "bin" / "python",
        )
    assert cmd_fd[:2] == ["/usr/local/bin/dotnet", str(dll)]

    # Self-contained publish (with libhostfxr.so) prefers native_exe directly
    (game_dir / "bin" / "libhostfxr.so").write_bytes(b"so")
    cmd_sc = adapter.build_launch_command(
        instance=instance,
        game_dir=game_dir,
        repo_dir=repo_dir,
        venv_python=game_dir / "venv" / "bin" / "python",
    )
    assert cmd_sc[0] == str(native_exe)
    assert adapter.requires_repo_dir(instance=instance, game_dir=game_dir, repo_dir=repo_dir) is False
    assert adapter.resolve_launch_cwd(instance=instance, game_dir=game_dir, repo_dir=repo_dir) == game_dir / "bin"

    # Fallback to dotnet + dll when native exe absent
    native_exe.unlink()
    (game_dir / "bin" / "libhostfxr.so").unlink()
    with patch("cloudgame_manager.catalog.bgi.shutil.which", return_value="/usr/local/bin/dotnet"):
        cmd_dll = adapter.build_launch_command(
            instance=instance,
            game_dir=game_dir,
            repo_dir=repo_dir,
            venv_python=game_dir / "venv" / "bin" / "python",
        )
    assert cmd_dll[:2] == ["/usr/local/bin/dotnet", str(dll)]

    settings = ManagerSettings(
        browser_headless=True,
        browser_mute_audio=True,
        browser_path="/usr/bin/chromium",
        https_proxy="http://127.0.0.1:7890",
    )
    instance.extra_env["BGI_ACCESS_TOKEN"] = "hijacked-token"
    env = adapter.build_launch_env(
        instance=instance,
        game_dir=game_dir,
        repo_dir=repo_dir,
        settings=settings,
        browser_cdp_url="http://127.0.0.1:9222",
        browser_profiles_dir=profiles_dir,
    )
    assert env["BGI_PORT"] == "15078"
    assert env["BGI_ACCESS_TOKEN"] == "bgi-secret"  # protected from extra_env override
    assert env["BGI_CDP_URL"] == "http://127.0.0.1:9222"
    assert env["CGM_BROWSER_CDP_URL"] == "http://127.0.0.1:9222"
    assert env["BGI_NO_SCHEDULER"] == "true"
    assert env["BGI_CUSTOM_FLAG"] == "1"
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert "127.0.0.1" in env["NO_PROXY"] and "localhost" in env["no_proxy"]

    # Exclusive mode explicitly sets empty CDP env vars
    instance.browser_mode = "exclusive"
    env_excl = adapter.build_launch_env(
        instance=instance,
        game_dir=game_dir,
        repo_dir=repo_dir,
        settings=settings,
        browser_cdp_url="http://127.0.0.1:9222",
        browser_profiles_dir=profiles_dir,
    )
    assert env_excl["BGI_CDP_URL"] == ""
    assert env_excl["CGM_BROWSER_CDP_URL"] == ""


@pytest.mark.asyncio
async def test_bgi_execute_queued_task_and_abort():
    adapter = BgiAdapter()
    instance = GameInstanceRecord(game_id="bgi", port=15078, internal_token="tok-1")
    poll_count = 0
    seen_requests: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        assert request.headers.get("authorization") == "Bearer tok-1"
        body = request.content.decode() if request.content else "{}"
        import json as _json

        parsed = _json.loads(body) if body else {}
        seen_requests.append((request.method, request.url.path, parsed))

        if request.url.path == "/api/task/run":
            return httpx.Response(200, json={"success": True, "message": "ok", "data": {"run_id": "r1"}})
        if request.url.path == "/api/task/single":
            return httpx.Response(200, json={"success": True, "message": "ok", "data": {"run_id": "r2"}})
        if request.url.path == "/api/task/status":
            poll_count += 1
            if poll_count == 1:
                return httpx.Response(200, json={"success": True, "data": {"running": True, "run_id": "r1", "current_task": "one_dragon"}})
            return httpx.Response(
                200,
                json={"success": True, "data": {"running": False, "run_id": "r1", "last_exit_code": 0, "last_task": "one_dragon"}},
            )
        if request.url.path == "/api/task/stop":
            return httpx.Response(200, json={"success": True, "message": "stopped"})
        return httpx.Response(404, json={"success": False, "message": "not found"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        task = QueuedTask(
            task_id="t1",
            game_id="bgi",
            kind="run_tasks",
            account_tag="acc1",
            payload={"tasks": ["one_dragon"], "poll_interval": 0.01},
        )
        result = await adapter.execute_queued_task(
            client=client,
            base_url="http://127.0.0.1:15078",
            instance=instance,
            task=task,
            stop_event=asyncio.Event(),
        )
        assert result["running"] is False
        assert result["last_exit_code"] == 0
        assert seen_requests[0][1] == "/api/task/run"
        assert seen_requests[0][2]["account_tag"] == "acc1"
        assert seen_requests[0][2]["tasks"] == ["one_dragon"]

        # Verify single_task passes one_dragon_config
        single_task = QueuedTask(
            task_id="t2",
            game_id="bgi",
            kind="single_task",
            account_tag="acc1",
            payload={"task": "one_dragon", "one_dragon_config": "main_cfg", "poll_interval": 0.01},
        )
        # Keep status aligned with r2
        await adapter.abort_running_task(client=client, base_url="http://127.0.0.1:15078", instance=instance)
        assert any(path == "/api/task/stop" for _, path, _ in seen_requests)
        assert seen_requests[-1][1] == "/api/task/status"

        # Confirm single_task payload builds one_dragon_config
        poll_count = 10
        seen_single: list[dict] = []

        def single_handler(request: httpx.Request) -> httpx.Response:
            import json as _json

            if request.url.path == "/api/task/single":
                seen_single.append(_json.loads(request.content.decode()))
                return httpx.Response(200, json={"success": True, "data": {"run_id": "r2"}})
            return httpx.Response(200, json={"success": True, "data": {"running": False, "run_id": "r2", "last_exit_code": 0}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(single_handler)) as sclient:
            await adapter.execute_queued_task(
                client=sclient,
                base_url="http://127.0.0.1:15078",
                instance=instance,
                task=single_task,
                stop_event=asyncio.Event(),
            )
        assert seen_single[0]["one_dragon_config"] == "main_cfg"


def test_bgi_release_download_script_uses_safe_tar_extract_and_cleanup(tmp_path: Path):
    import subprocess
    import sys
    import tarfile

    from cloudgame_manager.catalog.bgi import _build_release_download_script

    archive = tmp_path / "bgi-headless-linux-x64.tar.gz"
    src_exe = tmp_path / "BetterGI.Headless"
    src_exe.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(src_exe, arcname="BetterGI.Headless")

    dest_dir = tmp_path / "extracted"
    script = _build_release_download_script(archive.as_uri(), dest_dir)
    assert "filter='data'" in script
    assert "finally:" in script

    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    assert "BetterGI Headless ready" in proc.stdout
    extracted_exe = dest_dir / "BetterGI.Headless"
    assert extracted_exe.is_file()
    assert extracted_exe.stat().st_mode & 0o111


@pytest.mark.asyncio
async def test_bgi_reinstall_and_uninstall_clean_bin_dir(tmp_path: Path):
    from cloudgame_manager.config import ManagerConfig
    from cloudgame_manager.installer import GameInstaller
    from cloudgame_manager.logging_setup import LogManager
    from cloudgame_manager.storage import InstanceStore, SettingsStore

    cfg = ManagerConfig(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    log_mgr = LogManager(cfg)
    settings_store = SettingsStore(cfg)
    instance_store = InstanceStore(cfg)
    catalog = GameCatalog()
    installer = GameInstaller(cfg, catalog, settings_store, instance_store, log_mgr)

    local_repo = tmp_path / "bgi-repo"
    local_repo.mkdir()
    game_dir = cfg.game_dir("bgi")
    stale_bin = game_dir / "bin" / "stale.dll"
    stale_bin.parent.mkdir(parents=True)
    stale_bin.write_bytes(b"stale")
    user_file = game_dir / "userdata" / "config.json"
    user_file.parent.mkdir(parents=True)
    user_file.write_text("{}", encoding="utf-8")

    job = installer.start_install(
        "bgi",
        install_mode="local",
        local_source_path=str(local_repo),
        skip_deps=True,
        reinstall=True,
    )
    res = await installer.wait_for_job(job.job_id)
    assert res.status == "succeeded", res.error
    assert not stale_bin.exists()
    assert not (game_dir / "venv").exists()
    assert user_file.is_file()

    # Now create a binary again and uninstall with keep_data=True -> bin removed, userdata kept
    new_bin = game_dir / "bin" / "BetterGI.Headless"
    new_bin.write_bytes(b"bin")

    # Verify update cleans stale bin/ files and rolls back cleanly if build fails
    old_dll = game_dir / "bin" / "old.dll"
    old_dll.write_bytes(b"old")

    async def fail_run(job, cmd, cwd=None):
        return 1, "simulated build failure"

    installer._run_command = fail_run  # type: ignore[method-assign]
    with patch("cloudgame_manager.catalog.bgi.shutil.which", return_value=None):
        upd_fail = installer.start_update("bgi", skip_deps=False)
        upd_fail_res = await installer.wait_for_job(upd_fail.job_id)
    assert upd_fail_res.status == "failed"
    # Rollback restored previous bin/
    assert old_dll.is_file()

    u_job = installer.start_uninstall("bgi", keep_data=True)
    u_res = await installer.wait_for_job(u_job.job_id)
    assert u_res.status == "succeeded", u_res.error
    assert not (game_dir / "bin").exists()
    assert user_file.is_file()


def _build_dummy_bgi_archive(tmp_path: Path, payload_size: int = 256 * 1024) -> bytes:
    """Create a real .tar.gz containing BetterGI.Headless + incompressible payload bytes."""
    import io
    import os
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        exe_data = b"#!/bin/sh\necho bgi-ok\n"
        exe_info = tarfile.TarInfo("BetterGI.Headless")
        exe_info.size = len(exe_data)
        exe_info.mode = 0o755
        tf.addfile(exe_info, io.BytesIO(exe_data))

        blob = os.urandom(payload_size)
        blob_info = tarfile.TarInfo("payload.bin")
        blob_info.size = len(blob)
        tf.addfile(blob_info, io.BytesIO(blob))
    return buf.getvalue()


def _start_local_server(handler_cls):
    import threading
    from http.server import ThreadingHTTPServer

    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_bgi_download_resumes_206_and_uses_dest_parent_not_tmp(tmp_path: Path):
    import os
    import re
    import subprocess
    import sys
    from http.server import BaseHTTPRequestHandler

    from cloudgame_manager.catalog.bgi import _build_release_download_script

    archive_bytes = _build_dummy_bgi_archive(tmp_path)
    total = len(archive_bytes)
    cut_point = total // 2
    dest_dir = tmp_path / "games" / "bgi" / "bin"
    dest_parent = dest_dir.parent
    isolated_tmp = tmp_path / "isolated_tmp"
    isolated_tmp.mkdir()

    seen_ranges: list[str | None] = []
    observed_temp_files_in_parent: list[str] = []
    observed_temp_files_in_tmpdir: list[str] = []

    class TruncateThenResumeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass

        def do_GET(self):
            self.close_connection = True
            rng = self.headers.get("Range")
            seen_ranges.append(rng)
            if dest_parent.exists():
                observed_temp_files_in_parent.extend(
                    p.name for p in dest_parent.iterdir() if p.name.startswith(".bgi-download-")
                )
            observed_temp_files_in_tmpdir.extend(p.name for p in isolated_tmp.iterdir())

            if len(seen_ranges) == 1:
                # Attempt 1: send 200 OK with full Content-Length, but drop connection halfway
                self.send_response(200)
                self.send_header("Content-Length", str(total))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(archive_bytes[:cut_point])
                self.wfile.flush()
                return

            # Attempt 2: honor Range header with 206 Partial Content
            m = re.match(r"^bytes=(\d+)-$", rng or "")
            assert m is not None, f"expected Range header, got {rng!r}"
            start = int(m.group(1))
            rest = archive_bytes[start:]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{total - 1}/{total}")
            self.send_header("Content-Length", str(len(rest)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(rest)
            self.wfile.flush()

    server, thread = _start_local_server(TruncateThenResumeHandler)
    try:
        url = f"http://127.0.0.1:{server.server_port}/bgi-headless-linux-x64.tar.gz"
        script = _build_release_download_script(url, dest_dir)
        env = dict(os.environ)
        env["BGI_DOWNLOAD_RETRY_DELAY"] = "0"
        env["TMPDIR"] = str(isolated_tmp)
        env["TEMP"] = str(isolated_tmp)
        env["TMP"] = str(isolated_tmp)
        proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, check=True)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert seen_ranges == [None, f"bytes={cut_point}-"]
    assert observed_temp_files_in_parent, "expected .bgi-download-*.tar.gz inside dest_dir.parent"
    assert observed_temp_files_in_tmpdir == [], f"temp archive leaked into TMPDIR: {observed_temp_files_in_tmpdir}"
    assert "incomplete" in proc.stdout.lower()
    assert "BetterGI Headless ready" in proc.stdout
    assert (dest_dir / "BetterGI.Headless").is_file()
    assert (dest_dir / "payload.bin").is_file()
    # Temp archive and staging directory cleaned up after success
    leftovers = [p.name for p in dest_parent.iterdir() if p.name.startswith(".bgi-")]
    assert leftovers == []


def test_bgi_download_restarts_cleanly_on_200_without_range_support(tmp_path: Path):
    import os
    import subprocess
    import sys
    from http.server import BaseHTTPRequestHandler

    from cloudgame_manager.catalog.bgi import _build_release_download_script

    archive_bytes = _build_dummy_bgi_archive(tmp_path)
    total = len(archive_bytes)
    cut_point = total // 3
    dest_dir = tmp_path / "games" / "bgi" / "bin"
    seen_ranges: list[str | None] = []

    class NoRangeServerHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass

        def do_GET(self):
            self.close_connection = True
            seen_ranges.append(self.headers.get("Range"))
            self.send_response(200)
            self.send_header("Content-Length", str(total))
            self.send_header("Connection", "close")
            self.end_headers()
            if len(seen_ranges) == 1:
                self.wfile.write(archive_bytes[:cut_point])
            else:
                # Server ignores Range and sends full 200 OK payload
                self.wfile.write(archive_bytes)
            self.wfile.flush()

    server, thread = _start_local_server(NoRangeServerHandler)
    try:
        url = f"http://127.0.0.1:{server.server_port}/bgi-headless-linux-x64.tar.gz"
        script = _build_release_download_script(url, dest_dir)
        env = dict(os.environ)
        env["BGI_DOWNLOAD_RETRY_DELAY"] = "0"
        proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, check=True)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert seen_ranges == [None, f"bytes={cut_point}-"]
    assert "200 OK" in proc.stdout
    assert "BetterGI Headless ready" in proc.stdout
    assert (dest_dir / "BetterGI.Headless").is_file()
    assert (dest_dir / "payload.bin").is_file()


def test_bgi_download_permanently_truncated_preserves_existing_dest_and_cleans_up(tmp_path: Path):
    import os
    import subprocess
    import sys
    from http.server import BaseHTTPRequestHandler

    from cloudgame_manager.catalog.bgi import _build_release_download_script

    archive_bytes = _build_dummy_bgi_archive(tmp_path)
    total = len(archive_bytes)
    cut_point = total // 4
    dest_dir = tmp_path / "games" / "bgi" / "bin"
    dest_dir.mkdir(parents=True)
    existing_marker = dest_dir / "BetterGI.Headless"
    existing_marker.write_text("existing-good-version", encoding="utf-8")

    attempts = 0

    class AlwaysTruncatedHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass

        def do_GET(self):
            nonlocal attempts
            self.close_connection = True
            attempts += 1
            rng = self.headers.get("Range")
            if rng:
                # Claim 206 for the rest, then immediately drop connection with 0 bytes
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {cut_point}-{total - 1}/{total}")
                self.send_header("Content-Length", str(total - cut_point))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.flush()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(total))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(archive_bytes[:cut_point])
            self.wfile.flush()

    server, thread = _start_local_server(AlwaysTruncatedHandler)
    try:
        url = f"http://127.0.0.1:{server.server_port}/bgi-headless-linux-x64.tar.gz"
        script = _build_release_download_script(url, dest_dir)
        env = dict(os.environ)
        env["BGI_DOWNLOAD_RETRY_DELAY"] = "0"
        proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, check=False)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert proc.returncode != 0
    assert attempts == 6
    combined = proc.stdout + "\n" + proc.stderr
    assert str(cut_point) in combined
    assert str(total) in combined
    # Existing dest_dir stays completely untouched
    assert existing_marker.read_text(encoding="utf-8") == "existing-good-version"
    # Temp download file and staging directory cleaned up
    leftovers = [p.name for p in dest_dir.parent.iterdir() if p.name.startswith(".bgi-")]
    assert leftovers == []


def test_bgi_download_retries_from_scratch_on_corrupted_stream_without_content_length(tmp_path: Path):
    import os
    import subprocess
    import sys
    from http.server import BaseHTTPRequestHandler

    from cloudgame_manager.catalog.bgi import _build_release_download_script

    archive_bytes = _build_dummy_bgi_archive(tmp_path)
    cut_point = len(archive_bytes) // 2
    dest_dir = tmp_path / "games" / "bgi" / "bin"
    attempts = 0

    class ProxyNoLengthCorruptOnceHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, format, *args):
            pass

        def do_GET(self):
            nonlocal attempts
            attempts += 1
            self.send_response(200)
            # Intentionally omit Content-Length (simulating proxy stripping header)
            self.end_headers()
            if attempts == 1:
                self.wfile.write(archive_bytes[:cut_point])
            else:
                self.wfile.write(archive_bytes)
            self.wfile.flush()

    server, thread = _start_local_server(ProxyNoLengthCorruptOnceHandler)
    try:
        url = f"http://127.0.0.1:{server.server_port}/bgi-headless-linux-x64.tar.gz"
        script = _build_release_download_script(url, dest_dir)
        env = dict(os.environ)
        env["BGI_DOWNLOAD_RETRY_DELAY"] = "0"
        proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, check=True)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert attempts == 2
    assert "re-downloading archive from scratch" in proc.stdout
    assert "BetterGI Headless ready" in proc.stdout
    assert (dest_dir / "BetterGI.Headless").is_file()
