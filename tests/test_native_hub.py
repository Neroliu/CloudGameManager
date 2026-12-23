"""Tests for Native Protocol Mode, NativeStreamHub sidecar lifecycle, queue fallback, API, and adapter env injection."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import stat
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from cloudgame_manager.catalog import GameCatalog
from cloudgame_manager.catalog.bgi import BgiAdapter
from cloudgame_manager.catalog.m7a import M7aAdapter
from cloudgame_manager.catalog.okef import OkefAdapter
from cloudgame_manager.catalog.oknte import OknteAdapter
from cloudgame_manager.catalog.okww import OkwwAdapter
from cloudgame_manager.config import ManagerConfig
from cloudgame_manager.installer import InstallerError
from cloudgame_manager.logging_setup import LogManager
from cloudgame_manager.models import GameInstanceRecord, ManagerSettings, validate_transport_mode
from cloudgame_manager.native_hub import NativeHubBusyError, NativeHubError, NativeStreamHub
from cloudgame_manager.server import ManagerRuntime, create_app
from cloudgame_manager.storage import InstanceStore, SettingsStore


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_fake_cgm_webrtc(tmp_path: Path) -> Path:
    """Create a real executable mock cgm-webrtc server matching the Go sidecar CLI & HTTP contract."""
    script = tmp_path / "cgm-webrtc"
    script.write_text(
        f"""#!{sys.executable}
import argparse
import json
import signal
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

parser = argparse.ArgumentParser()
parser.add_argument("--listen", required=True)
parser.add_argument("--token", default="")
args = parser.parse_args()

host, port_s = args.listen.rsplit(":", 1)
port = int(port_s)
expected_token = args.token

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        pass

    def _send(self, code, payload):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {{
                "status": "ok",
                "version": "0.1.0-mock",
                "active_sessions": 0,
                "protocols": ["welink", "mihoyo"],
                "codecs": {{"h264": True, "opus": True}},
            }})
            return
        if self.path == "/api/sessions":
            if expected_token and self.headers.get("Authorization") != f"Bearer {{expected_token}}":
                self._send(401, {{"error": "unauthorized"}})
                return
            self._send(200, {{"sessions": [{{"session_id": "sess-1", "protocol": "welink"}}]}})
            return
        self._send(404, {{"error": "not found"}})

server = ThreadingHTTPServer((host, port), Handler)

def _handle_term(signum, frame):
    print("cgm-webrtc shutting down gracefully", flush=True)
    threading_stop = True
    import threading
    threading.Thread(target=server.shutdown, daemon=True).start()

signal.signal(signal.SIGTERM, _handle_term)
print(f"cgm-webrtc mock listening on {{args.listen}} token={{expected_token}}", flush=True)
server.serve_forever()
server.server_close()
""",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def _make_fake_browser_script(tmp_path: Path) -> Path:
    script = tmp_path / "fake_chromium.sh"
    script.write_text(
        f"#!/bin/sh\nexec {sys.executable} -c \"import time; time.sleep(60)\"\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


class _MiniTaskBackend:
    """Minimal HTTP game backend responding to /api/health, /api/task/run, /api/task/status."""

    def __init__(self, token: str):
        self.token = token
        self.port = _free_port()
        self.running = False
        self.runs: list[dict] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        backend = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                pass

            def _send(self, code: int, data: dict):
                raw = json.dumps(data).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/api/health":
                    self._send(200, {"success": True, "data": {"status": "ok"}})
                    return
                if self.path == "/api/task/status":
                    self._send(200, {"success": True, "data": {"running": backend.running, "last_exit_code": 0}})
                    return
                self._send(404, {"success": False})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                if self.path in ("/api/task/run", "/api/task/single"):
                    backend.running = True
                    backend.runs.append(body)

                    def _finish():
                        time.sleep(0.08)
                        backend.running = False

                    threading.Thread(target=_finish, daemon=True).start()
                    self._send(200, {"success": True, "data": {"started": True}})
                    return
                if self.path in ("/api/task/stop", "/api/cloudgame/stop"):
                    backend.running = False
                    self._send(200, {"success": True, "data": {}})
                    return
                self._send(404, {"success": False})

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()


# ── 1. Model, Validation & Storage Round-Trip Tests ──


def test_game_instance_transport_mode_defaults_validation_and_persistence(tmp_path: Path):
    rec = GameInstanceRecord(game_id="okww")
    assert rec.transport_mode == "browser"

    assert validate_transport_mode("") == "browser"
    assert validate_transport_mode("BROWSER") == "browser"
    assert validate_transport_mode("native") == "native"
    with pytest.raises(ValueError, match="不支持的云游戏传输模式"):
        validate_transport_mode("websocket")
    with pytest.raises(ValueError, match="不支持的云游戏传输模式"):
        GameInstanceRecord(game_id="okww", transport_mode="invalid")

    # Backwards compatibility with legacy instances.json without transport_mode
    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    legacy_path = cfg.manager_dir / "instances.json"
    legacy_path.write_text(
        json.dumps({"okww": {"game_id": "okww", "port": 15074, "installed": True}}),
        encoding="utf-8",
    )
    store = InstanceStore(cfg)
    loaded_legacy = store.get("okww")
    assert loaded_legacy is not None
    assert loaded_legacy.transport_mode == "browser"

    # Persistence round-trip for native mode
    loaded_legacy.transport_mode = "native"
    store.upsert(loaded_legacy)
    store2 = InstanceStore(cfg)
    loaded_native = store2.get("okww")
    assert loaded_native is not None
    assert loaded_native.transport_mode == "native"


def test_settings_native_defaults_and_env_overrides(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CGM_NATIVE_SIDECAR_PORT", "9335")
    monkeypatch.setenv("CGM_NATIVE_SIDECAR_BIN", "/custom/bin/cgm-webrtc")
    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data")
    assert cfg.native_sidecar_port == 9335
    assert cfg.native_sidecar_bin == "/custom/bin/cgm-webrtc"

    settings_store = SettingsStore(cfg)
    st = settings_store.get()
    assert st.native_sidecar_port == 9335
    assert st.native_sidecar_idle_timeout_minutes == 10


# ── 2. All 5 Adapters Env Injection & Protected Keys ──


@pytest.mark.parametrize(
    ("adapter_cls", "game_id", "prefix"),
    [
        (OknteAdapter, "oknte", "OKNTE"),
        (OkefAdapter, "okef", "OKEF"),
        (OkwwAdapter, "okww", "OKWW"),
        (M7aAdapter, "m7a", "M7A"),
        (BgiAdapter, "bgi", "BGI"),
    ],
)
def test_all_five_adapters_inject_and_protect_native_transport_env(tmp_path: Path, adapter_cls, game_id: str, prefix: str):
    adapter = adapter_cls()
    settings = ManagerSettings()
    game_dir = tmp_path / "games" / game_id
    repo_dir = game_dir / "repo"
    profiles_dir = tmp_path / "profiles"

    # Default browser mode
    inst_browser = GameInstanceRecord(game_id=game_id, port=15080, internal_token="tok-1")
    env_b = adapter.build_launch_env(
        instance=inst_browser,
        game_dir=game_dir,
        repo_dir=repo_dir,
        settings=settings,
        browser_cdp_url="http://127.0.0.1:9222",
        browser_profiles_dir=profiles_dir,
        browser_login_cdp_url="http://127.0.0.1:9223",
    )
    assert env_b["CGM_TRANSPORT_MODE"] == "browser"
    assert env_b[f"{prefix}_TRANSPORT_MODE"] == "browser"
    assert env_b["CGM_NATIVE_SIDECAR_URL"] == ""
    assert env_b["CGM_NATIVE_SIDECAR_TOKEN"] == ""

    # Native mode + extra_env spoofing attempt (must be blocked by protected keys)
    inst_native = GameInstanceRecord(
        game_id=game_id,
        port=15080,
        internal_token="tok-2",
        transport_mode="native",
        extra_env={
            "CGM_TRANSPORT_MODE": "browser",
            f"{prefix}_TRANSPORT_MODE": "browser",
            "CGM_NATIVE_SIDECAR_URL": "http://evil:9999",
            "CGM_NATIVE_SIDECAR_TOKEN": "spoofed",
            "CUSTOM_USER_VAR": "kept",
        },
    )
    env_n = adapter.build_launch_env(
        instance=inst_native,
        game_dir=game_dir,
        repo_dir=repo_dir,
        settings=settings,
        browser_cdp_url="http://127.0.0.1:9222",
        browser_profiles_dir=profiles_dir,
        browser_login_cdp_url="http://127.0.0.1:9223",
        transport_mode="native",
        native_sidecar_url="http://127.0.0.1:9225",
        native_sidecar_token="real-sidecar-secret",
    )
    assert env_n["CGM_TRANSPORT_MODE"] == "native"
    assert env_n[f"{prefix}_TRANSPORT_MODE"] == "native"
    assert env_n["CGM_NATIVE_SIDECAR_URL"] == "http://127.0.0.1:9225"
    assert env_n["CGM_NATIVE_SIDECAR_TOKEN"] == "real-sidecar-secret"
    assert env_n["CUSTOM_USER_VAR"] == "kept"


# ── 3. NativeStreamHub Lifecycle (Start / Health / Leases / Log Redaction / Idle / Fallback) ──


@pytest.mark.asyncio
async def test_native_stream_hub_lifecycle_and_idle_shutdown(tmp_path: Path, monkeypatch):
    fake_bin = _make_fake_cgm_webrtc(tmp_path)
    port = _free_port()
    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        native_sidecar_port=port,
        native_sidecar_bin=str(fake_bin),
        native_sidecar_idle_timeout_minutes=1,
    )
    log_mgr = LogManager(cfg)
    log_mgr.setup()
    settings_store = SettingsStore(cfg)
    hub = NativeStreamHub(cfg, settings_store, log_mgr)

    try:
        assert hub.is_available() is True
        assert hub.resolve_binary() == str(fake_bin)

        st = await hub.ensure_running()
        assert st["running"] is True
        assert st["healthy"] is True
        assert st["port"] == port
        assert st["pid"] is not None
        assert st["version"] == "0.1.0-mock"
        assert st["protocols"] == ["welink", "mihoyo"]
        assert st["codecs"] == {"h264": True, "opus": True}

        # Verify bearer-authenticated /api/sessions query
        sessions = await hub.list_sessions()
        assert len(sessions) == 1
        assert sessions[0]["session_id"] == "sess-1"

        # Verify stdout was piped to logs/native_sidecar.log AND bearer token was redacted
        await asyncio.sleep(0.15)
        log_file = cfg.logs_dir / "native_sidecar.log"
        assert log_file.is_file()
        log_content = log_file.read_text(encoding="utf-8")
        assert "cgm-webrtc mock listening" in log_content
        assert hub.token not in log_content

        # Lease acquisition prevents non-force stop
        lease = await hub.acquire_lease(game_id="okww", account_tag="acc1", purpose="task", ttl_sec=60)
        assert hub.has_active_lease("okww", "acc1") is True
        with pytest.raises(NativeHubBusyError):
            await hub.stop(force=False)

        # Releasing lease allows idle timeout shutdown
        assert await hub.release_lease(lease.lease_id) is True
        assert hub.has_active_lease("okww", "acc1") is False

        # Simulate idle timeout elapsed (> 60s) and trigger monitor tick
        hub._last_activity_at = time.monotonic() - 120.0
        await hub._check_idle_and_expiry_tick()
        st_idle = await hub.status()
        assert st_idle["running"] is False
        assert st_idle["pid"] is None

        # Explicitly verify fresh-VM low kernel uptime (< 120s) where _last_activity_at is negative
        real_monotonic = time.monotonic
        base_mono = real_monotonic()

        class _LowUptimeTime:
            @staticmethod
            def monotonic() -> float:
                return 55.0 + (real_monotonic() - base_mono)

        with monkeypatch.context() as mp:
            mp.setattr("cloudgame_manager.native_hub.time", _LowUptimeTime)
            st_re_low = await hub.restart(force=False)
            assert st_re_low["running"] is True
            assert st_re_low["healthy"] is True

            hub._last_activity_at = -10.0
            st_neg_before = await hub.status()
            assert st_neg_before["idle_seconds"] >= 65.0
            await hub._check_idle_and_expiry_tick()
            st_neg_idle = await hub.status()
            assert st_neg_idle["running"] is False
            assert st_neg_idle["pid"] is None

        # Restart works cleanly
        st_re = await hub.restart(force=False)
        assert st_re["running"] is True
        assert st_re["healthy"] is True

        # Force stop clears active leases
        lease2 = await hub.acquire_lease(game_id="oknte", account_tag="acc2")
        assert lease2.lease_id
        st_stopped = await hub.stop(force=True)
        assert st_stopped["running"] is False
        assert st_stopped["active_lease_count"] == 0
    finally:
        await hub.shutdown()
        log_mgr.shutdown()


@pytest.mark.asyncio
async def test_native_stream_hub_missing_binary_reports_unavailable(tmp_path: Path):
    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        native_sidecar_bin=str(tmp_path / "does-not-exist-cgm-webrtc"),
    )
    log_mgr = LogManager(cfg)
    log_mgr.setup()
    hub = NativeStreamHub(cfg, SettingsStore(cfg), log_mgr)
    try:
        assert hub.is_available() is False
        assert hub.resolve_binary() == ""
        st = await hub.status()
        assert st["available"] is False
        assert st["running"] is False
        with pytest.raises(NativeHubError, match="未找到 cgm-webrtc"):
            await hub.ensure_running()
    finally:
        await hub.shutdown()
        log_mgr.shutdown()


# ── 4. Queue Manager Native Mode (Skips Chromium) & Fallback When Binary Missing ──


@pytest.mark.asyncio
async def test_queue_native_mode_skips_chromium_and_respects_login_conflict(tmp_path: Path):
    fake_bin = _make_fake_cgm_webrtc(tmp_path)
    fake_browser = _make_fake_browser_script(tmp_path)
    backend = _MiniTaskBackend(token="tok-native")
    backend.start()

    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        browser_path=str(fake_browser),
        browser_cdp_port=_free_port(),
        login_browser_cdp_port=_free_port(),
        native_sidecar_port=_free_port(),
        native_sidecar_bin=str(fake_bin),
    )

    async def fake_cdp_probe(_url: str):
        return {"Browser": "FakeChrome/130"}

    runtime = ManagerRuntime(cfg, cdp_probe=fake_cdp_probe)
    runtime.instance_store.upsert(
        GameInstanceRecord(
            game_id="okww",
            installed=True,
            install_mode="local",
            local_source_path=str(tmp_path),
            port=backend.port,
            internal_token="tok-native",
            browser_mode="cdp",
            transport_mode="native",
        )
    )
    runtime.process_manager.is_running = lambda gid: gid == "okww"  # type: ignore[method-assign]

    async def _ensure_running(gid: str, *, allow_wake: bool = True):
        rec = runtime.instance_store.get(gid)
        assert rec is not None
        return rec

    runtime.process_manager.ensure_running = _ensure_running  # type: ignore[method-assign]

    # Spy on BrowserHub.acquire_lease to assert task pool Chromium is NEVER invoked for native task
    browser_acquire_calls: list[tuple[str, str, str]] = []
    orig_acquire = runtime.browser_hub.acquire_lease

    async def _spy_acquire(*args, **kwargs):
        browser_acquire_calls.append((kwargs.get("pool", "task"), kwargs.get("game_id", ""), kwargs.get("purpose", "")))
        return await orig_acquire(*args, **kwargs)

    runtime.browser_hub.acquire_lease = _spy_acquire  # type: ignore[method-assign]

    try:
        runtime.queue_manager.start()

        # Submit a regular task -> should use NativeStreamHub and NEVER launch task Chromium
        submitted = runtime.queue_manager.submit_task(
            game_id="okww",
            kind="run_tasks",
            account_tag="acc_native",
            payload={"tasks": ["DailyTask"], "poll_interval": 0.05},
        )
        tid = submitted["task"]["task_id"]

        for _ in range(100):
            t = runtime.queue_manager.get_task(tid)
            if t and t["status"] in ("completed", "failed", "timeout", "cancelled"):
                break
            await asyncio.sleep(0.05)

        final_t = runtime.queue_manager.get_task(tid)
        assert final_t is not None
        assert final_t["status"] == "completed", final_t
        assert browser_acquire_calls == []
        br_st = await runtime.browser_hub.get_status()
        assert br_st["pools"]["task"]["running"] is False
        nat_st = await runtime.native_hub.status()
        assert nat_st["running"] is True
        assert nat_st["active_lease_count"] == 0

        # Now verify login_session still uses BrowserHub's login pool even when transport_mode == "native"
        login_sub = runtime.queue_manager.submit_task(
            game_id="okww",
            kind="login_session",
            account_tag="acc_native",
            timeout_sec=30,
        )
        login_tid = login_sub["task"]["task_id"]
        for _ in range(60):
            lt = runtime.queue_manager.get_task(login_tid)
            if lt and lt["status"] == "running":
                break
            await asyncio.sleep(0.05)
        assert ("login", "okww", "login") in browser_acquire_calls

        # Enqueue a native task for the SAME account while login_session holds the profile -> must wait!
        blocked_sub = runtime.queue_manager.submit_task(
            game_id="okww",
            kind="run_tasks",
            account_tag="acc_native",
            payload={"tasks": ["DailyTask"], "poll_interval": 0.05},
        )
        blocked_tid = blocked_sub["task"]["task_id"]
        await asyncio.sleep(0.15)
        bt = runtime.queue_manager.get_task(blocked_tid)
        assert bt is not None and bt["status"] == "queued"

        # Complete login session -> native task should now unblock and complete
        assert await runtime.queue_manager.complete_login_session(login_tid) is True
        for _ in range(100):
            bt = runtime.queue_manager.get_task(blocked_tid)
            if bt and bt["status"] in ("completed", "failed", "timeout", "cancelled"):
                break
            await asyncio.sleep(0.05)
        assert bt is not None and bt["status"] == "completed", bt
        # Task pool BrowserHub was STILL never called
        assert all(pool == "login" for pool, _, _ in browser_acquire_calls)
    finally:
        await runtime.shutdown()
        backend.stop()


@pytest.mark.asyncio
async def test_queue_native_mode_falls_back_to_browser_when_binary_missing(tmp_path: Path, caplog):
    fake_browser = _make_fake_browser_script(tmp_path)
    backend = _MiniTaskBackend(token="tok-fb")
    backend.start()

    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        browser_path=str(fake_browser),
        browser_cdp_port=_free_port(),
        login_browser_cdp_port=_free_port(),
        native_sidecar_port=_free_port(),
        native_sidecar_bin=str(tmp_path / "missing-cgm-webrtc"),
    )

    async def fake_cdp_probe(_url: str):
        return {"Browser": "FakeChrome/130"}

    runtime = ManagerRuntime(cfg, cdp_probe=fake_cdp_probe)
    runtime.instance_store.upsert(
        GameInstanceRecord(
            game_id="okww",
            installed=True,
            install_mode="local",
            local_source_path=str(tmp_path),
            port=backend.port,
            internal_token="tok-fb",
            browser_mode="cdp",
            transport_mode="native",
        )
    )
    runtime.process_manager.is_running = lambda gid: gid == "okww"  # type: ignore[method-assign]

    async def _ensure_running(gid: str, *, allow_wake: bool = True):
        rec = runtime.instance_store.get(gid)
        assert rec is not None
        return rec

    runtime.process_manager.ensure_running = _ensure_running  # type: ignore[method-assign]

    browser_acquire_calls: list[str] = []
    orig_acquire = runtime.browser_hub.acquire_lease

    async def _spy_acquire(*args, **kwargs):
        browser_acquire_calls.append(kwargs.get("pool", "task"))
        return await orig_acquire(*args, **kwargs)

    runtime.browser_hub.acquire_lease = _spy_acquire  # type: ignore[method-assign]

    try:
        caplog.set_level(logging.WARNING, logger="cloudgame_manager.queue")
        runtime.queue_manager.start()

        submitted = runtime.queue_manager.submit_task(
            game_id="okww",
            kind="run_tasks",
            account_tag="acc_fb",
            payload={"tasks": ["DailyTask"], "poll_interval": 0.05},
        )
        tid = submitted["task"]["task_id"]

        for _ in range(100):
            t = runtime.queue_manager.get_task(tid)
            if t and t["status"] in ("completed", "failed", "timeout", "cancelled"):
                break
            await asyncio.sleep(0.05)

        final_t = runtime.queue_manager.get_task(tid)
        assert final_t is not None
        assert final_t["status"] == "completed", final_t
        assert browser_acquire_calls == ["task"]
        # Verify clear WARNING logged
        queue_logs = runtime.log_manager.recent("queue", limit=50)
        assert any("falling back to BrowserHub Chromium" in e["message"] for e in queue_logs)
    finally:
        await runtime.shutdown()
        backend.stop()


# ── 5. HTTP API Endpoints & Installer Port Reservation ──


@pytest.mark.asyncio
async def test_api_native_endpoints_config_update_and_port_reservation(tmp_path: Path):
    fake_bin = _make_fake_cgm_webrtc(tmp_path)
    native_port = _free_port()
    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        native_sidecar_port=native_port,
        native_sidecar_bin=str(fake_bin),
    )
    runtime = ManagerRuntime(cfg)
    app = create_app(runtime)

    # Install an instance via installer with transport_mode="native"
    fake_repo = tmp_path / "fake_okww"
    (fake_repo / "plugins" / "headless_cloud").mkdir(parents=True)
    (fake_repo / "plugins" / "headless_cloud" / "requirements.txt").write_text("", encoding="utf-8")
    (fake_repo / "main_headless.py").write_text("print('ok')\n", encoding="utf-8")

    # Reserving native_sidecar_port during install should fail
    with pytest.raises(InstallerError, match="冲突"):
        runtime.installer.start_install(
            "okww",
            install_mode="local",
            local_source_path=str(fake_repo),
            port=native_port,
            skip_deps=True,
        )

    # Invalid transport_mode during install should fail
    with pytest.raises(InstallerError, match="不支持的云游戏传输模式"):
        runtime.installer.start_install(
            "okww",
            install_mode="local",
            local_source_path=str(fake_repo),
            transport_mode="invalid",
            skip_deps=True,
        )

    job = runtime.installer.start_install(
        "okww",
        install_mode="local",
        local_source_path=str(fake_repo),
        port=_free_port(),
        transport_mode="native",
        skip_deps=True,
    )
    done = await runtime.installer.wait_for_job(job.job_id)
    assert done.status == "succeeded"
    assert runtime.instance_store.get("okww").transport_mode == "native"

    restarted_games: list[str] = []
    runtime.process_manager.is_running = lambda gid: gid == "okww"  # type: ignore[method-assign]

    async def _fake_restart(gid: str):
        restarted_games.append(gid)
        return runtime.process_manager.get_status(gid)

    runtime.process_manager.restart = _fake_restart  # type: ignore[method-assign]

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # system-info exposes cgm_webrtc binary
            sys_resp = await client.get("/api/manager/system-info")
            assert sys_resp.status_code == 200
            sys_data = sys_resp.json()["data"]
            assert sys_data["tools"]["cgm_webrtc"] == str(fake_bin)
            assert sys_data["native"]["available"] is True

            # GET/PUT game config: invalid transport_mode -> 400
            bad_cfg = await client.put("/api/manager/games/okww/config", json={"transport_mode": "bogus"})
            assert bad_cfg.status_code == 400

            # PUT game config: changing transport_mode triggers restart when running
            ok_cfg = await client.put("/api/manager/games/okww/config", json={"transport_mode": "browser"})
            assert ok_cfg.status_code == 200
            assert ok_cfg.json()["data"]["transport_mode"] == "browser"
            assert restarted_games == ["okww"]

            # PUT settings: port conflict with task CDP -> 400
            bad_set = await client.put(
                "/api/manager/settings",
                json={"native_sidecar_port": runtime.settings_store.get().browser_cdp_port},
            )
            assert bad_set.status_code == 400

            # PUT settings: valid native settings update
            ok_set = await client.put(
                "/api/manager/settings",
                json={"native_sidecar_idle_timeout_minutes": 15},
            )
            assert ok_set.status_code == 200
            assert ok_set.json()["data"]["native_sidecar_idle_timeout_minutes"] == 15

            # /api/native/{status,start,restart,stop}
            st0 = await client.get("/api/native/status")
            assert st0.status_code == 200
            assert st0.json()["data"]["running"] is False

            st1 = await client.post("/api/native/start", json={})
            assert st1.status_code == 200
            assert st1.json()["data"]["running"] is True
            assert st1.json()["data"]["healthy"] is True

            # Active lease blocks non-force stop with 409
            lease = await runtime.native_hub.acquire_lease(game_id="okww", account_tag="default")
            stop_busy = await client.post("/api/native/stop", json={"force": False})
            assert stop_busy.status_code == 409
            assert stop_busy.json()["code"] == "NATIVE_BUSY"

            # Release lease -> restart & stop succeed
            await runtime.native_hub.release_lease(lease.lease_id)
            re_resp = await client.post("/api/native/restart", json={})
            assert re_resp.status_code == 200
            assert re_resp.json()["data"]["running"] is True

            stop_ok = await client.post("/api/native/stop", json={})
            assert stop_ok.status_code == 200
            assert stop_ok.json()["data"]["running"] is False
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_process_manager_injects_native_transport_env_into_child(tmp_path: Path):
    """Verify ProcessManager passes transport_mode, native_sidecar_url, and native_sidecar_token to build_launch_env."""
    from cloudgame_manager.catalog.base import GameAdapter, GameSpec, apply_proxy_and_extra_env, apply_transport_env

    captured_env: dict[str, str] = {}

    class _EnvProbeAdapter(GameAdapter):
        spec = GameSpec(
            id="envprobe",
            name="EnvProbe",
            game_name="EnvProbe",
            description="Test adapter inspecting native transport env injection",
            default_repo_url="",
            default_port=17099,
        )

        def build_install_commands(self, *, repo_dir, venv_python, use_uv, pypi_index_url=""):
            return []

        def build_launch_command(self, *, instance, game_dir, repo_dir, venv_python):
            return [sys.executable, str(repo_dir / "probe_server.py"), str(instance.port)]

        def build_launch_env(
            self,
            *,
            instance,
            game_dir,
            repo_dir,
            settings,
            browser_cdp_url,
            browser_profiles_dir,
            browser_login_cdp_url="",
            transport_mode=None,
            native_sidecar_url="",
            native_sidecar_token="",
        ):
            env = {"PYTHONUNBUFFERED": "1"}
            apply_transport_env(
                env,
                instance=instance,
                prefix="PROBE",
                transport_mode=transport_mode,
                native_sidecar_url=native_sidecar_url,
                native_sidecar_token=native_sidecar_token,
            )
            out = apply_proxy_and_extra_env(
                env,
                settings=settings,
                instance=instance,
                protected_keys={"PROBE_TRANSPORT_MODE"},
            )
            captured_env.update(out)
            return out

        async def execute_queued_task(self, *, client, base_url, instance, task, stop_event, on_status=None):
            return {"ok": True}

        async def abort_running_task(self, *, client, base_url, instance):
            return True

    repo_dir = tmp_path / "probe_repo"
    repo_dir.mkdir()
    (repo_dir / "probe_server.py").write_text(
        """
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

port = int(sys.argv[1])

class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        pass
    def do_GET(self):
        payload = {
            "CGM_TRANSPORT_MODE": os.environ.get("CGM_TRANSPORT_MODE"),
            "PROBE_TRANSPORT_MODE": os.environ.get("PROBE_TRANSPORT_MODE"),
            "CGM_NATIVE_SIDECAR_URL": os.environ.get("CGM_NATIVE_SIDECAR_URL"),
            "CGM_NATIVE_SIDECAR_TOKEN": os.environ.get("CGM_NATIVE_SIDECAR_TOKEN"),
        }
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

HTTPServer(("127.0.0.1", port), H).serve_forever()
""".strip()
        + "\n",
        encoding="utf-8",
    )

    native_port = _free_port()
    game_port = _free_port()
    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data", native_sidecar_port=native_port)
    runtime = ManagerRuntime(cfg, catalog=GameCatalog([_EnvProbeAdapter()]))
    venv_bin = cfg.game_dir("envprobe") / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").symlink_to(Path(sys.executable))

    runtime.instance_store.upsert(
        GameInstanceRecord(
            game_id="envprobe",
            installed=True,
            install_mode="local",
            local_source_path=str(repo_dir),
            port=game_port,
            internal_token="probe-tok",
            transport_mode="native",
        )
    )

    try:
        st = await runtime.process_manager.start("envprobe", wait_healthy_sec=10.0)
        assert st["running"] is True
        async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
            resp = await client.get(f"http://127.0.0.1:{game_port}/api/health")
            assert resp.status_code == 200
            seen = resp.json()
        assert seen["CGM_TRANSPORT_MODE"] == "native"
        assert seen["PROBE_TRANSPORT_MODE"] == "native"
        assert seen["CGM_NATIVE_SIDECAR_URL"] == f"http://127.0.0.1:{native_port}"
        assert seen["CGM_NATIVE_SIDECAR_TOKEN"] == runtime.native_hub.token
        assert captured_env["CGM_NATIVE_SIDECAR_TOKEN"] == runtime.native_hub.token
    finally:
        await runtime.shutdown()


def test_detect_and_resolve_binary_prefers_overlay_repo_over_system_and_honors_overrides(tmp_path: Path, monkeypatch):
    import cloudgame_manager.config as config_mod
    import cloudgame_manager.native_hub as native_hub_mod

    fake_repo = tmp_path / "overlay_repo"
    (fake_repo / "cloudgame_manager").mkdir(parents=True)
    repo_bin = fake_repo / "native_webrtc" / "bin" / "cgm-webrtc"
    repo_bin.parent.mkdir(parents=True)
    repo_bin.write_bytes(b"\x7fELFrepo-binary")
    repo_bin.chmod(0o755)

    system_bin = tmp_path / "usr_local_bin" / "cgm-webrtc"
    system_bin.parent.mkdir(parents=True)
    system_bin.write_bytes(b"\x7fELFsystem-binary")
    system_bin.chmod(0o755)

    explicit_bin = tmp_path / "explicit" / "cgm-webrtc"
    explicit_bin.parent.mkdir(parents=True)
    explicit_bin.write_bytes(b"\x7fELFexplicit-binary")
    explicit_bin.chmod(0o755)

    env_bin = tmp_path / "env" / "cgm-webrtc"
    env_bin.parent.mkdir(parents=True)
    env_bin.write_bytes(b"\x7fELFenv-binary")
    env_bin.chmod(0o755)

    monkeypatch.delenv("CGM_NATIVE_SIDECAR_BIN", raising=False)
    monkeypatch.setattr(config_mod, "__file__", str(fake_repo / "cloudgame_manager" / "config.py"))
    monkeypatch.setattr(native_hub_mod, "__file__", str(fake_repo / "cloudgame_manager" / "native_hub.py"))
    monkeypatch.setattr(config_mod, "SYSTEM_NATIVE_SIDECAR_BIN", system_bin)
    monkeypatch.setattr(native_hub_mod, "SYSTEM_NATIVE_SIDECAR_BIN", system_bin)

    # 1. Both repo/overlay binary and system binary exist -> prefer repo/overlay binary
    assert config_mod.detect_native_sidecar_bin() == str(repo_bin)

    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data")
    # Even if non-explicit config.native_sidecar_bin points to system_bin, repo_bin wins
    cfg.native_sidecar_bin = str(system_bin)
    assert "native_sidecar_bin" not in cfg.explicit_settings_overrides
    lm = LogManager(cfg)
    lm.setup()
    try:
        hub = NativeStreamHub(cfg, SettingsStore(cfg), lm)
        assert hub.resolve_binary() == str(repo_bin)

        # 2. Explicit config override beats repo/overlay binary
        cfg_explicit = ManagerConfig.from_env(data_dir=tmp_path / "data2", native_sidecar_bin=str(explicit_bin))
        hub_explicit = NativeStreamHub(cfg_explicit, SettingsStore(cfg_explicit), lm)
        assert hub_explicit.resolve_binary() == str(explicit_bin)

        # 3. CGM_NATIVE_SIDECAR_BIN env var beats both explicit override and repo/overlay binary
        monkeypatch.setenv("CGM_NATIVE_SIDECAR_BIN", str(env_bin))
        assert config_mod.detect_native_sidecar_bin() == str(env_bin)
        assert hub_explicit.resolve_binary() == str(env_bin)
        assert hub.resolve_binary() == str(env_bin)
        monkeypatch.delenv("CGM_NATIVE_SIDECAR_BIN", raising=False)

        # 4. Removing repo/overlay binary (e.g. rollback to built-in /app) reverts to /usr/local/bin/cgm-webrtc
        repo_bin.unlink()
        assert config_mod.detect_native_sidecar_bin() == str(system_bin)
        assert hub.resolve_binary() == str(system_bin)

        # 5. If neither repo nor system exists, non-explicit config.native_sidecar_bin serves as fallback
        system_bin.unlink()
        cfg.native_sidecar_bin = str(explicit_bin)
        assert hub.resolve_binary() == str(explicit_bin)
    finally:
        lm.shutdown()


@pytest.mark.asyncio
async def test_queue_native_qr_login_skips_chromium_for_mihoyo_games(tmp_path: Path):
    """m7a / bgi in native transport_mode use pure-HTTP Passport QR login without acquiring BrowserHub Chromium."""
    fake_bin = _make_fake_cgm_webrtc(tmp_path)
    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        browser_cdp_port=_free_port(),
        login_browser_cdp_port=_free_port(),
        native_sidecar_port=_free_port(),
        native_sidecar_bin=str(fake_bin),
    )

    runtime = ManagerRuntime(cfg)
    runtime.instance_store.upsert(
        GameInstanceRecord(
            game_id="m7a",
            installed=True,
            install_mode="local",
            local_source_path=str(tmp_path),
            port=_free_port(),
            internal_token="tok-m7a",
            browser_mode="cdp",
            transport_mode="native",
        )
    )
    runtime.instance_store.upsert(
        GameInstanceRecord(
            game_id="oknte",
            installed=True,
            install_mode="local",
            local_source_path=str(tmp_path),
            port=_free_port(),
            internal_token="tok-oknte",
            browser_mode="cdp",
            transport_mode="native",
        )
    )
    runtime.process_manager.is_running = lambda gid: gid in ("m7a", "oknte")  # type: ignore[method-assign]

    async def _ensure_running(gid: str, *, allow_wake: bool = True):
        rec = runtime.instance_store.get(gid)
        assert rec is not None
        return rec

    runtime.process_manager.ensure_running = _ensure_running  # type: ignore[method-assign]

    browser_acquire_calls: list[tuple[str, str]] = []

    async def _fail_if_called(*args, **kwargs):
        browser_acquire_calls.append((kwargs.get("game_id", ""), kwargs.get("purpose", "")))
        raise AssertionError("BrowserHub should NOT be called for native-mode m7a login_session")

    runtime.browser_hub.acquire_lease = _fail_if_called  # type: ignore[method-assign]

    try:
        runtime.queue_manager.start()
        submitted = runtime.queue_manager.submit_task(
            game_id="m7a",
            kind="login_session",
            account_tag="acct1",
            timeout_sec=30,
        )
        task_id = submitted["task"]["task_id"] if isinstance(submitted.get("task"), dict) else submitted["task_id"]
        # Wait briefly until task is running
        for _ in range(40):
            cur = runtime.queue_manager.get_snapshot().get("login_current")
            if cur and cur.get("task_id") == task_id and cur.get("status") == "running":
                break
            await asyncio.sleep(0.05)

        assert browser_acquire_calls == []
        ok = await runtime.queue_manager.complete_login_session(task_id, result={"native_qr": True})
        assert ok is True
        for _ in range(40):
            if runtime.queue_manager.get_snapshot().get("login_current") is None:
                break
            await asyncio.sleep(0.05)
        assert runtime.queue_manager.get_snapshot().get("login_current") is None

        # Also verify oknte pure-HTTP Wanmei SMS login skips BrowserHub Chromium in native mode
        submitted_nte = runtime.queue_manager.submit_task(
            game_id="oknte",
            kind="login_session",
            account_tag="nte_acct1",
            timeout_sec=30,
        )
        nte_tid = (
            submitted_nte["task"]["task_id"]
            if isinstance(submitted_nte.get("task"), dict)
            else submitted_nte["task_id"]
        )
        for _ in range(40):
            cur = runtime.queue_manager.get_snapshot().get("login_current")
            if cur and cur.get("task_id") == nte_tid and cur.get("status") == "running":
                break
            await asyncio.sleep(0.05)
        assert browser_acquire_calls == []
        ok_nte = await runtime.queue_manager.complete_login_session(nte_tid, result={"native_sms": True})
        assert ok_nte is True
        for _ in range(40):
            if runtime.queue_manager.get_snapshot().get("login_current") is None:
                break
            await asyncio.sleep(0.05)
        assert runtime.queue_manager.get_snapshot().get("login_current") is None
    finally:
        await runtime.queue_manager.shutdown()
        runtime.log_manager.shutdown()

