"""Unit and integration tests for CloudGameManager SelfUpdater & self-update HTTP endpoints."""

from __future__ import annotations

import io
import json
import subprocess
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from cloudgame_manager.config import ManagerConfig, validate_hhmm
from cloudgame_manager.logging_setup import LogManager
from cloudgame_manager.self_updater import (
    SelfUpdateBusyError,
    SelfUpdateError,
    SelfUpdater,
    compute_next_check_at,
    safe_extract_sidecar_tar_gz,
    safe_extract_tar_gz,
)
from cloudgame_manager.server import ManagerRuntime, create_app
from cloudgame_manager.storage import SettingsStore


def _make_git_repo(repo_dir: Path, *, req_text: str = "starlette>=0.40.0\n", extra_file: str = "v1") -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "main.py").write_text("print('ok')\n", encoding="utf-8")
    (repo_dir / "requirements.txt").write_text(req_text, encoding="utf-8")
    (repo_dir / "cloudgame_manager").mkdir(parents=True, exist_ok=True)
    (repo_dir / "cloudgame_manager" / "marker.txt").write_text(extra_file, encoding="utf-8")

    def git(*args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Tester")
    git("add", ".")
    git("commit", "-m", f"commit {extra_file}")
    return git("rev-parse", "HEAD")


def test_validate_hhmm_and_schedule_calculation():
    assert validate_hhmm("4:05") == "04:05"
    assert validate_hhmm("23:59") == "23:59"
    with pytest.raises(ValueError):
        validate_hhmm("24:00")
    with pytest.raises(ValueError):
        validate_hhmm("bad")

    now = datetime(2026, 12, 10, 3, 30, 0, tzinfo=timezone.utc)
    nxt_same_day = compute_next_check_at("04:00", now=now)
    assert nxt_same_day == datetime(2026, 12, 10, 4, 0, 0, tzinfo=timezone.utc)

    nxt_next_day = compute_next_check_at("03:00", now=now)
    assert nxt_next_day == datetime(2026, 12, 11, 3, 0, 0, tzinfo=timezone.utc)


def test_safe_extract_tar_gz_blocks_traversal_and_symlinks(tmp_path: Path):
    # 1. Path traversal archive must be rejected
    bad_tar = tmp_path / "traversal.tar.gz"
    with tarfile.open(bad_tar, "w:gz") as tf:
        info = tarfile.TarInfo("../escape.txt")
        data = b"evil"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    with pytest.raises(SelfUpdateError, match="路径穿越"):
        safe_extract_tar_gz(bad_tar, tmp_path / "out1")

    # 2. Symlink archive must be rejected
    sym_tar = tmp_path / "symlink.tar.gz"
    with tarfile.open(sym_tar, "w:gz") as tf:
        info = tarfile.TarInfo("index.html")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    with pytest.raises(SelfUpdateError, match="不允许的链接"):
        safe_extract_tar_gz(sym_tar, tmp_path / "out2")

    # 3. Valid archive atomically replaces destination and preserves index.html
    good_tar = tmp_path / "good.tar.gz"
    with tarfile.open(good_tar, "w:gz") as tf:
        html = b"<html><body>new-webui</body></html>"
        info = tarfile.TarInfo("index.html")
        info.size = len(html)
        tf.addfile(info, io.BytesIO(html))

    dest = tmp_path / "static"
    dest.mkdir()
    (dest / "stale.js").write_text("stale", encoding="utf-8")
    safe_extract_tar_gz(good_tar, dest)
    assert (dest / "index.html").read_text(encoding="utf-8") == "<html><body>new-webui</body></html>"
    assert not (dest / "stale.js").exists()


@pytest.mark.asyncio
async def test_docker_overlay_check_apply_req_hash_skip_webui_fallback_and_rollback(tmp_path: Path):
    # Create a real local bare-like upstream git repo to test git ls-remote & clone/fetch offline
    remote_repo = tmp_path / "remote_cgm"
    sha1 = _make_git_repo(remote_repo, req_text="starlette>=0.40.0\n", extra_file="v1")

    # Simulate Docker built-in /app (no .git, has BUILD_INFO.json & built-in static/)
    builtin_app = tmp_path / "builtin_app"
    (builtin_app / "cloudgame_manager" / "static").mkdir(parents=True)
    (builtin_app / "cloudgame_manager" / "static" / "index.html").write_text("<html>builtin-ui</html>", encoding="utf-8")
    (builtin_app / "cloudgame_manager" / "BUILD_INFO.json").write_text(
        json.dumps({"commit_sha": "0000000000000000000000000000000000000000"}),
        encoding="utf-8",
    )

    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        running_in_docker=True,
        self_update_repo_url=str(remote_repo),
        self_update_branch="main",
    )
    cfg.ensure_dirs()
    lm = LogManager(cfg)
    lm.setup()
    settings_store = SettingsStore(cfg)

    restarts: list[bool] = []
    busy_state = {"busy": False, "reason": ""}

    updater = SelfUpdater(
        cfg,
        settings_store,
        lm,
        is_busy_callback=lambda: (busy_state["busy"], busy_state["reason"]),
        request_restart_callback=lambda: restarts.append(True),
        app_root=builtin_app,
    )

    try:
        # 1. Status detects BUILD_INFO.json commit SHA in Docker mode
        st0 = updater.get_status()
        assert st0["mode"] == "docker_overlay"
        assert st0["current_sha"] == "0000000000000000000000000000000000000000"

        # 2. Remote check via real `git ls-remote`
        st1 = await updater.check_for_updates()
        assert st1["remote_sha"] == sha1
        assert st1["update_available"] is True
        assert st1["last_checked_at"]

        # 3. Queue-busy guard blocks apply when force=False
        busy_state["busy"] = True
        busy_state["reason"] = "task running"
        with pytest.raises(SelfUpdateBusyError, match="task running"):
            updater.start_update(restart=False, force=False)
        busy_state["busy"] = False

        # 4. First Docker overlay update: installs deps once & falls back to built-in static when WebUI download fails
        install_calls: list[list[str]] = []
        orig_run = updater._run_command

        async def spy_run(job, cmd, cwd=None):
            if any("pip" in str(c) for c in cmd):
                install_calls.append(cmd)
                return 0, "installed"
            return await orig_run(job, cmd, cwd=cwd)

        async def fail_download(_job, _target):
            return False

        updater._run_command = spy_run  # type: ignore[method-assign]
        updater._download_and_extract_webui = fail_download  # type: ignore[method-assign]

        job1 = updater.start_update(restart=False, force=False, update_webui=True)
        res1 = await updater.wait_for_job(job1.job_id)
        assert res1.status == "succeeded", res1.error
        assert len(install_calls) == 1
        assert (cfg.self_update_repo_dir / "cloudgame_manager" / "static" / "index.html").read_text(encoding="utf-8") == "<html>builtin-ui</html>"
        marker = json.loads(cfg.self_update_active_file.read_text(encoding="utf-8"))
        assert marker["enabled"] is True
        assert marker["commit_sha"] == sha1

        # 5. Second update with unchanged requirements.txt SKIPS pip install
        job2 = updater.start_update(restart=False, force=False, update_webui=False)
        res2 = await updater.wait_for_job(job2.job_id)
        assert res2.status == "succeeded", res2.error
        assert len(install_calls) == 1  # skipped because requirements.sha256 unchanged

        # 6. Rollback disables active.json
        st_rb = await updater.rollback(restart=False)
        assert st_rb["overlay_enabled"] is False
        marker_after = json.loads(cfg.self_update_active_file.read_text(encoding="utf-8"))
        assert marker_after["enabled"] is False
        assert "manual rollback" in marker_after["rollback_reason"]
    finally:
        lm.shutdown()


@pytest.mark.asyncio
async def test_self_update_http_endpoints_and_job_logs(tmp_path: Path):
    token = "self-update-tok-999"
    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data", access_token=token)
    runtime = ManagerRuntime(cfg)
    app = create_app(runtime)
    await runtime.startup()

    try:
        transport = httpx.ASGITransport(app=app)
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Unauthorized blocked
            assert (await client.get("/api/manager/update/status")).status_code == 401

            # GET status
            r_st = await client.get("/api/manager/update/status", headers=headers)
            assert r_st.status_code == 200
            data = r_st.json()["data"]
            assert "current_version" in data and "auto_check" in data

            # Invalid HH:MM in settings PUT -> 400
            r_bad_time = await client.put(
                "/api/manager/settings",
                headers=headers,
                json={"self_update_check_time": "25:99"},
            )
            assert r_bad_time.status_code == 400

            # Valid HH:MM accepted
            r_ok_time = await client.put(
                "/api/manager/settings",
                headers=headers,
                json={"self_update_check_time": "05:30", "self_update_auto_apply": True},
            )
            assert r_ok_time.status_code == 200
            assert r_ok_time.json()["data"]["self_update_check_time"] == "05:30"

            # Busy queue returns 409 QUEUE_BUSY on /apply and /restart
            runtime.is_busy_for_maintenance = lambda: (True, "queue running task t1")  # type: ignore[method-assign]
            runtime.self_updater._is_busy_callback = runtime.is_busy_for_maintenance
            r_busy = await client.post("/api/manager/update/apply", headers=headers, json={"restart": False})
            assert r_busy.status_code == 409
            assert r_busy.json()["code"] == "QUEUE_BUSY"

            r_restart_busy = await client.post("/api/manager/restart", headers=headers, json={"force": False})
            assert r_restart_busy.status_code == 409

            # Mocked /check returns 200
            async def fake_check():
                runtime.self_updater._state["remote_sha"] = "deadbeef1234"
                return runtime.self_updater.get_status()

            runtime.self_updater.check_for_updates = fake_check  # type: ignore[method-assign]
            r_chk = await client.post("/api/manager/update/check", headers=headers, json={})
            assert r_chk.status_code == 200
            assert r_chk.json()["data"]["remote_sha"] == "deadbeef1234"

            # Apply with force=True creates a JobRecord queryable via /api/manager/jobs/{id} & logs
            async def fake_run_host(job, git_bin, *, force, update_webui):
                runtime.self_updater._emit_job_log(job, "mock self-update step ok")
                return "aaa111", "bbb222"

            runtime.self_updater._run_host_git_update = fake_run_host  # type: ignore[method-assign]
            runtime.self_updater._run_docker_overlay_update = (  # type: ignore[method-assign]
                lambda job, git_bin, *, update_webui: fake_run_host(
                    job, git_bin, force=True, update_webui=update_webui
                )
            )
            r_apply = await client.post(
                "/api/manager/update/apply",
                headers=headers,
                json={"restart": False, "force": True, "update_webui": False},
            )
            assert r_apply.status_code == 202
            job_id = r_apply.json()["data"]["job_id"]
            await runtime.self_updater.wait_for_job(job_id)

            r_job = await client.get(f"/api/manager/jobs/{job_id}", headers=headers)
            assert r_job.status_code == 200
            assert r_job.json()["data"]["status"] == "succeeded"
            assert r_job.json()["data"]["action"] == "self_update"

            r_logs = await client.get(f"/api/manager/jobs/{job_id}/logs", headers=headers)
            assert r_logs.status_code == 200
            assert any("mock self-update step ok" in e["message"] for e in r_logs.json()["data"])
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_daily_scheduler_persists_check_date_and_skips_rolled_back_sha(tmp_path: Path):
    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        running_in_docker=True,
        self_update_auto_check=True,
        self_update_check_time="04:00",
        self_update_auto_apply=True,
    )
    cfg.ensure_dirs()
    lm = LogManager(cfg)
    lm.setup()
    settings_store = SettingsStore(cfg)

    bad_sha = "deadbeef1234567890"
    cfg.self_update_dir.mkdir(parents=True, exist_ok=True)
    cfg.self_update_active_file.write_text(
        json.dumps(
            {
                "enabled": False,
                "commit_sha": bad_sha,
                "rollback_reason": "overlay crashed within 10s of startup (exit=1)",
            }
        ),
        encoding="utf-8",
    )

    try:
        updater1 = SelfUpdater(cfg, settings_store, lm, app_root=tmp_path / "builtin")
        applied: list[str] = []

        async def fake_check():
            updater1._state["remote_sha"] = bad_sha
            updater1._save_state()
            return updater1.get_status()

        updater1.check_for_updates = fake_check  # type: ignore[method-assign]
        updater1.start_update = lambda **kw: applied.append("applied")  # type: ignore[method-assign]

        now_after = datetime(2026, 12, 10, 4, 5, 0, tzinfo=timezone.utc)
        ran = await updater1._run_scheduled_check_once(now_local=now_after)
        assert ran is True
        # Rolled-back commit must NOT be auto-applied again
        assert applied == []

        # Restarting SelfUpdater on the same day must reload last_auto_check_date and skip redundant re-check
        updater2 = SelfUpdater(cfg, settings_store, lm, app_root=tmp_path / "builtin")
        assert updater2._last_auto_check_date == "2026-12-10"
        checks2: list[bool] = []

        async def fake_check2():
            checks2.append(True)
            return updater2.get_status()

        updater2.check_for_updates = fake_check2  # type: ignore[method-assign]
        assert await updater2._run_scheduled_check_once(now_local=now_after) is False
        assert checks2 == []

        # Next day with a NEWER commit SHA DOES auto-apply
        next_day = datetime(2026, 12, 11, 4, 5, 0, tzinfo=timezone.utc)
        applied2: list[str] = []

        async def fake_check_new():
            updater2._state["remote_sha"] = "cafebabe9999999999"
            updater2._save_state()
            return updater2.get_status()

        updater2.check_for_updates = fake_check_new  # type: ignore[method-assign]
        updater2.start_update = lambda **kw: applied2.append("applied")  # type: ignore[method-assign]
        assert await updater2._run_scheduled_check_once(now_local=next_day) is True
        assert applied2 == ["applied"]
    finally:
        lm.shutdown()


@pytest.mark.asyncio
async def test_webui_download_verifies_content_length_and_resumes_206(tmp_path: Path):
    import os
    import re
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from cloudgame_manager.models import JobRecord

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        html = b"<html><body>resumed-webui</body></html>"
        info = tarfile.TarInfo("index.html")
        info.size = len(html)
        tf.addfile(info, io.BytesIO(html))
        blob = os.urandom(64 * 1024)
        blob_info = tarfile.TarInfo("assets/app.js")
        blob_info.size = len(blob)
        tf.addfile(blob_info, io.BytesIO(blob))
    archive_bytes = buf.getvalue()
    total = len(archive_bytes)
    cut_point = total // 2
    seen_ranges: list[str | None] = []

    class WebuiResumeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass

        def do_GET(self):
            self.close_connection = True
            rng = self.headers.get("Range")
            seen_ranges.append(rng)
            if len(seen_ranges) == 1:
                self.send_response(200)
                self.send_header("Content-Length", str(total))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(archive_bytes[:cut_point])
                self.wfile.flush()
                return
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

    server = ThreadingHTTPServer(("127.0.0.1", 0), WebuiResumeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    lm = LogManager(cfg)
    lm.setup()
    settings_store = SettingsStore(cfg)
    settings_store.update(
        {"self_update_webui_url": f"http://127.0.0.1:{server.server_port}/webui.tar.gz"}
    )
    updater = SelfUpdater(cfg, settings_store, lm, app_root=tmp_path / "builtin")
    job = JobRecord(
        job_id="webui-dl-1",
        game_id="cloudgame-manager",
        action="self_update",
        log_file=str(cfg.job_logs_dir / "webui-dl-1.log"),
    )
    target_static = tmp_path / "overlay" / "static"

    try:
        with patch.dict("os.environ", {"CGM_WEBUI_DOWNLOAD_RETRY_DELAY": "0"}, clear=False):
            ok = await updater._download_and_extract_webui(job, target_static)
        assert ok is True
        assert seen_ranges == [None, f"bytes={cut_point}-"]
        assert (target_static / "index.html").read_text(encoding="utf-8") == "<html><body>resumed-webui</body></html>"
        leftovers = [p.name for p in target_static.parent.iterdir() if p.name.startswith(".webui-")]
        assert leftovers == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        lm.shutdown()


def _make_sidecar_tar_gz(member_name: str, payload: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(member_name)
        info.size = len(payload)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def test_self_update_sidecar_url_config_and_url_resolution(tmp_path: Path, monkeypatch):
    # Backwards compatibility with legacy settings.json lacking self_update_sidecar_url
    data_dir = tmp_path / "data"
    cfg0 = ManagerConfig.from_env(data_dir=data_dir)
    cfg0.ensure_dirs()
    (cfg0.manager_dir / "settings.json").write_text(
        json.dumps({"self_update_branch": "main"}),
        encoding="utf-8",
    )
    store0 = SettingsStore(cfg0)
    assert store0.get().self_update_sidecar_url == ""

    # Env override CGM_SELF_UPDATE_SIDECAR_URL takes precedence
    monkeypatch.setenv("CGM_SELF_UPDATE_SIDECAR_URL", "https://example.com/custom-sidecar.tar.gz")
    cfg1 = ManagerConfig.from_env(data_dir=data_dir)
    assert cfg1.self_update_sidecar_url == "https://example.com/custom-sidecar.tar.gz"
    store1 = SettingsStore(cfg1)
    assert store1.get().self_update_sidecar_url == "https://example.com/custom-sidecar.tar.gz"
    monkeypatch.delenv("CGM_SELF_UPDATE_SIDECAR_URL", raising=False)

    # Derived URLs with arch mapping + git mirror prefix
    cfg2 = ManagerConfig.from_env(
        data_dir=tmp_path / "data2",
        self_update_repo_url="https://github.com/AcmeOrg/CloudGameManager.git",
    )
    cfg2.ensure_dirs()
    lm = LogManager(cfg2)
    lm.setup()
    store2 = SettingsStore(cfg2)
    store2.update({"git_mirror_prefix": "https://mirror.example/"})
    updater = SelfUpdater(cfg2, store2, lm, app_root=tmp_path / "builtin")
    try:
        monkeypatch.setattr("cloudgame_manager.self_updater.sys.platform", "linux")
        monkeypatch.setattr("cloudgame_manager.self_updater.platform.machine", lambda: "x86_64")
        assert updater._resolve_sidecar_url() == (
            "https://mirror.example/https://github.com/AcmeOrg/CloudGameManager/releases/download/"
            "sidecar-latest/cgm-webrtc-linux-amd64.tar.gz"
        )

        monkeypatch.setattr("cloudgame_manager.self_updater.platform.machine", lambda: "aarch64")
        assert updater._resolve_sidecar_url() == (
            "https://mirror.example/https://github.com/AcmeOrg/CloudGameManager/releases/download/"
            "sidecar-latest/cgm-webrtc-linux-arm64.tar.gz"
        )

        # Unsupported arch returns empty URL
        monkeypatch.setattr("cloudgame_manager.self_updater.platform.machine", lambda: "riscv64")
        assert updater._resolve_sidecar_url() == ""

        # Explicit sidecar URL still works even on unsupported arch and applies mirror
        store2.update(
            {
                "self_update_sidecar_url": "https://github.com/AcmeOrg/CloudGameManager/releases/download/v1/custom.tar.gz"
            }
        )
        assert updater._resolve_sidecar_url() == (
            "https://mirror.example/https://github.com/AcmeOrg/CloudGameManager/releases/download/v1/custom.tar.gz"
        )
    finally:
        lm.shutdown()


def test_safe_extract_sidecar_tar_gz_validation_and_atomic_replace(tmp_path: Path):
    import stat

    # 1. Path traversal rejected
    trav_tar = tmp_path / "trav.tar.gz"
    trav_tar.write_bytes(_make_sidecar_tar_gz("../cgm-webrtc", b"\x7fELF1234"))
    with pytest.raises(SelfUpdateError, match="路径穿越"):
        safe_extract_sidecar_tar_gz(trav_tar, tmp_path / "bin" / "cgm-webrtc")

    # 2. Absolute path rejected
    abs_tar = tmp_path / "abs.tar.gz"
    abs_tar.write_bytes(_make_sidecar_tar_gz("/usr/local/bin/cgm-webrtc", b"\x7fELF1234"))
    with pytest.raises(SelfUpdateError, match="绝对路径"):
        safe_extract_sidecar_tar_gz(abs_tar, tmp_path / "bin" / "cgm-webrtc")

    # 3. Symlink rejected
    sym_tar = tmp_path / "sym.tar.gz"
    with tarfile.open(sym_tar, "w:gz") as tf:
        info = tarfile.TarInfo("cgm-webrtc")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    with pytest.raises(SelfUpdateError, match="不允许的链接"):
        safe_extract_sidecar_tar_gz(sym_tar, tmp_path / "bin" / "cgm-webrtc")

    # 4. Non-ELF rejected on Linux
    non_elf_tar = tmp_path / "non_elf.tar.gz"
    non_elf_tar.write_bytes(_make_sidecar_tar_gz("cgm-webrtc", b"#!/bin/sh\necho nope\n"))
    with pytest.raises(SelfUpdateError, match="ELF"):
        safe_extract_sidecar_tar_gz(non_elf_tar, tmp_path / "bin" / "cgm-webrtc")

    # 5. Valid ELF binary at bin/cgm-webrtc atomically replaces existing binary with 0o755
    dest = tmp_path / "out" / "cgm-webrtc"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"\x7fELFold-version")
    old_inode = dest.stat().st_ino

    new_elf = b"\x7fELF\x02\x01\x01\x00new-sidecar-payload"
    good_tar = tmp_path / "good.tar.gz"
    good_tar.write_bytes(_make_sidecar_tar_gz("bin/cgm-webrtc", new_elf))
    safe_extract_sidecar_tar_gz(good_tar, dest)

    assert dest.read_bytes() == new_elf
    assert dest.stat().st_ino != old_inode
    assert stat.S_IMODE(dest.stat().st_mode) == 0o755
    leftovers = [p.name for p in dest.parent.iterdir() if p.name.startswith(".cgm-webrtc-")]
    assert leftovers == []


@pytest.mark.asyncio
async def test_sync_native_sidecar_prebuilt_sha256_retry_mismatch_and_skip(tmp_path: Path):
    import hashlib
    import stat
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from cloudgame_manager.models import JobRecord

    elf_payload = b"\x7fELF\x02\x01\x01\x00prebuilt-sidecar-v2"
    archive_bytes = _make_sidecar_tar_gz("cgm-webrtc", elf_payload)
    valid_sha256 = hashlib.sha256(archive_bytes).hexdigest()

    state = {
        "mode": "retry_once",  # "retry_once" | "bad_sha"
        "tar_hits": 0,
        "sha_hits": 0,
    }

    class SidecarHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass

        def do_GET(self):
            self.close_connection = True
            if self.path.endswith(".sha256"):
                state["sha_hits"] += 1
                digest = valid_sha256 if state["mode"] == "retry_once" else ("0" * 64)
                body = f"{digest}  cgm-webrtc-linux-amd64.tar.gz\n".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            state["tar_hits"] += 1
            if state["mode"] == "retry_once" and state["tar_hits"] == 1:
                # Simulate truncated gzip on first attempt to verify automatic retry
                truncated = archive_bytes[: len(archive_bytes) // 2]
                self.send_response(200)
                self.send_header("Content-Length", str(len(archive_bytes)))
                self.end_headers()
                self.wfile.write(truncated)
                self.wfile.flush()
                return

            self.send_response(200)
            self.send_header("Content-Length", str(len(archive_bytes)))
            self.end_headers()
            self.wfile.write(archive_bytes)
            self.wfile.flush()

    server = ThreadingHTTPServer(("127.0.0.1", 0), SidecarHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    repo_dir = tmp_path / "repo"
    sha1 = _make_git_repo(repo_dir, extra_file="v1")

    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    lm = LogManager(cfg)
    lm.setup()
    settings_store = SettingsStore(cfg)
    settings_store.update(
        {"self_update_sidecar_url": f"http://127.0.0.1:{server.server_port}/cgm-webrtc-linux-amd64.tar.gz"}
    )
    updater = SelfUpdater(cfg, settings_store, lm, app_root=repo_dir)
    job = JobRecord(
        job_id="sidecar-sync-1",
        game_id="cloudgame-manager",
        action="self_update",
        log_file=str(cfg.job_logs_dir / "sidecar-sync-1.log"),
    )

    try:
        with patch.dict("os.environ", {"CGM_SIDECAR_DOWNLOAD_RETRY_DELAY": "0"}, clear=False):
            # 1. Prebuilt download retries after truncated attempt 1, verifies .sha256, extracts ELF
            ok = await updater._sync_native_sidecar(job, repo_dir, "", sha1)
            assert ok is True
            assert state["tar_hits"] == 2
            assert state["sha_hits"] == 1
            dest_bin = repo_dir / "native_webrtc" / "bin" / "cgm-webrtc"
            assert dest_bin.read_bytes() == elf_payload
            assert stat.S_IMODE(dest_bin.stat().st_mode) == 0o755

            # 2. Commit touching only README.md skips sidecar sync completely
            (repo_dir / "README.md").write_text("docs change\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "docs"], check=True, capture_output=True)
            sha2 = subprocess.run(
                ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            hits_before = state["tar_hits"]
            ok_skip = await updater._sync_native_sidecar(job, repo_dir, sha1, sha2)
            assert ok_skip is True
            assert state["tar_hits"] == hits_before

            # 3. SHA256 mismatch rejects archive and preserves existing binary
            state["mode"] = "bad_sha"
            (repo_dir / "native_webrtc" / "dummy.go").write_text("package main\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo_dir), "add", "native_webrtc/dummy.go"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "sidecar"], check=True, capture_output=True)
            sha3 = subprocess.run(
                ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

            with patch("cloudgame_manager.self_updater.shutil.which", side_effect=lambda name: None if name == "go" else "/usr/bin/git"):
                ok_bad = await updater._sync_native_sidecar(job, repo_dir, sha2, sha3)
            assert ok_bad is False
            # Existing binary untouched
            assert dest_bin.read_bytes() == elf_payload
            logs = lm.recent(updater.job_channel(job.job_id), limit=50)
            assert any("SHA256" in e["message"] for e in logs)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        lm.shutdown()


@pytest.mark.asyncio
async def test_sync_native_sidecar_fallback_to_local_go_build_and_graceful_warning(tmp_path: Path):
    import stat
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from cloudgame_manager.models import JobRecord

    class NotFoundHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), NotFoundHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    repo_dir = tmp_path / "repo"
    (repo_dir / "native_webrtc" / "cmd" / "cgm-webrtc").mkdir(parents=True)
    (repo_dir / "native_webrtc" / "go.mod").write_text("module cgm-webrtc\n", encoding="utf-8")

    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    lm = LogManager(cfg)
    lm.setup()
    settings_store = SettingsStore(cfg)
    settings_store.update(
        {"self_update_sidecar_url": f"http://127.0.0.1:{server.server_port}/cgm-webrtc-linux-amd64.tar.gz"}
    )
    updater = SelfUpdater(cfg, settings_store, lm, app_root=repo_dir)
    job = JobRecord(
        job_id="sidecar-go-1",
        game_id="cloudgame-manager",
        action="self_update",
        log_file=str(cfg.job_logs_dir / "sidecar-go-1.log"),
    )

    go_calls: list[tuple[list[str], Path | None, dict[str, str] | None]] = []

    async def fake_run_cmd(_job, cmd, *, cwd=None, extra_env=None):
        go_calls.append((cmd, cwd, extra_env))
        if cmd and cmd[0] == "/fake/go":
            staging = Path(cwd) / "bin" / ".cgm-webrtc.staging"
            staging.parent.mkdir(parents=True, exist_ok=True)
            staging.write_bytes(b"\x7fELFgo-built-binary")
            return 0, "ok"
        return 1, "not found"

    updater._run_command = fake_run_cmd  # type: ignore[method-assign]

    try:
        # 1. Prebuilt returns 404 -> falls back to local CGO_ENABLED=1 go build + atomic replace
        with patch("cloudgame_manager.self_updater.shutil.which", side_effect=lambda name: "/fake/go" if name == "go" else None):
            ok_go = await updater._sync_native_sidecar(job, repo_dir, "", "abc123")
        assert ok_go is True
        assert len(go_calls) == 1
        cmd, cwd, extra_env = go_calls[0]
        assert cmd == ["/fake/go", "build", "-o", "bin/.cgm-webrtc.staging", "./cmd/cgm-webrtc"]
        assert cwd == repo_dir / "native_webrtc"
        assert extra_env == {"CGO_ENABLED": "1"}
        dest_bin = repo_dir / "native_webrtc" / "bin" / "cgm-webrtc"
        assert dest_bin.read_bytes() == b"\x7fELFgo-built-binary"
        assert stat.S_IMODE(dest_bin.stat().st_mode) == 0o755
        assert not (repo_dir / "native_webrtc" / "bin" / ".cgm-webrtc.staging").exists()

        # 2. Both download and local go build unavailable -> logs [WARNING] gracefully without raising
        dest_bin.unlink()
        job2 = JobRecord(
            job_id="sidecar-warn-1",
            game_id="cloudgame-manager",
            action="self_update",
            log_file=str(cfg.job_logs_dir / "sidecar-warn-1.log"),
        )
        with patch("cloudgame_manager.self_updater.shutil.which", return_value=None):
            ok_warn = await updater._sync_native_sidecar(job2, repo_dir, "", "abc123")
        assert ok_warn is False
        logs = lm.recent(updater.job_channel(job2.job_id), limit=50)
        assert any(e["level"] == "WARNING" and "[WARNING]" in e["message"] for e in logs)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        lm.shutdown()
