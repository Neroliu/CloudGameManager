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
