"""Regression tests for memory, process, socket, and file-descriptor leak fixes."""

from __future__ import annotations

import asyncio
import os
import signal
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.requests import Request

from cloudgame_manager.browser_hub import BrowserHub
from cloudgame_manager.catalog import GameCatalog
from cloudgame_manager.catalog.base import GameAdapter, GameSpec
from cloudgame_manager.config import ManagerConfig
from cloudgame_manager.installer import GameInstaller
from cloudgame_manager.logging_setup import LogManager
from cloudgame_manager.models import GameInstanceRecord, JobRecord
from cloudgame_manager.proxy import GameProxy
from cloudgame_manager.self_updater import SelfUpdater
from cloudgame_manager.server import ManagerRuntime
from cloudgame_manager.storage import InstanceStore, SettingsStore


def _make_fake_browser_script(tmp_path: Path, name: str = "fake_chromium.sh") -> Path:
    script = tmp_path / name
    script.write_text(
        f"#!/bin/sh\nexec {sys.executable} -c \"import time; print('fake chromium started', flush=True); time.sleep(60)\"\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class _CountingLoginAdapter(GameAdapter):
    spec = GameSpec(
        id="okww",
        name="OKWW",
        game_name="Wuthering Waves",
        description="Test adapter counting release_browser calls",
        default_repo_url="",
        default_port=15074,
    )

    def __init__(self) -> None:
        self.release_calls: list[str] = []

    def build_install_commands(self, *, repo_dir, venv_python, use_uv, pypi_index_url=""):
        return []

    def build_launch_command(self, *, instance, game_dir, repo_dir, venv_python):
        return [sys.executable, "-c", "import time; time.sleep(60)"]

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
    ):
        return {}

    async def execute_queued_task(self, *, client, base_url, instance, task, stop_event):
        return {"ok": True}

    async def abort_running_task(self, *, client, base_url, instance):
        return True

    async def release_browser(self, *, client, base_url, instance, purpose: str = "all") -> None:
        self.release_calls.append(purpose)
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_login_pool_tears_down_immediately_on_release_and_lease_expiry(tmp_path: Path, monkeypatch):
    fake_bin = _make_fake_browser_script(tmp_path)
    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        browser_path=str(fake_bin),
        browser_cdp_port=19622,
        login_browser_cdp_port=19623,
    )
    cfg.ensure_dirs()
    lm = LogManager(cfg)
    lm.setup()
    settings = SettingsStore(cfg)

    async def fake_probe(_cdp_url: str):
        return {"Browser": "FakeChrome/130.0"}

    interrupted: list[tuple[str, str]] = []
    released: list[str] = []

    async def on_interrupted(lease, reason):
        interrupted.append((lease.lease_id, reason))

    async def on_released(lease):
        released.append(lease.lease_id)

    hub = BrowserHub(
        cfg,
        settings,
        lm,
        cdp_probe=fake_probe,
        on_lease_interrupted=on_interrupted,
        on_lease_released=on_released,
    )
    try:
        # 1. Default release_lease immediately stops login Chromium
        lease1 = await hub.acquire_lease(game_id="okww", account_tag="user1", purpose="login", pool="login")
        st1 = await hub.get_status()
        pid1 = st1["pools"]["login"]["pid"]
        assert st1["pools"]["login"]["running"] is True
        assert pid1 is not None

        await hub.release_lease(lease1.lease_id, pool="login")
        st1_after = await hub.get_status()
        assert st1_after["pools"]["login"]["running"] is False
        assert st1_after["pools"]["login"]["pid"] is None
        assert not _pid_alive(pid1)

        # 2. Lease expiry in _idle_monitor_loop ALSO stops login Chromium immediately
        lease2 = await hub.acquire_lease(
            game_id="okww", account_tag="user2", purpose="login", pool="login", ttl_sec=60
        )
        st2 = await hub.get_status()
        pid2 = st2["pools"]["login"]["pid"]
        assert st2["pools"]["login"]["running"] is True
        assert pid2 is not None

        login_pool = hub.get_pool("login")
        login_pool._lease_expires_monotonic = time.monotonic() - 1.0

        orig_sleep = asyncio.sleep
        ticks = 0

        async def fast_sleep(_sec: float) -> None:
            nonlocal ticks
            ticks += 1
            if ticks > 1:
                hub._stopping = True
            await orig_sleep(0)

        monkeypatch.setattr("cloudgame_manager.browser_hub.asyncio.sleep", fast_sleep)
        hub._stopping = False
        await hub._idle_monitor_loop()

        st2_after = await hub.get_status()
        assert st2_after["pools"]["login"]["running"] is False
        assert st2_after["pools"]["login"]["pid"] is None
        assert not _pid_alive(pid2)
        assert any(lid == lease2.lease_id and "expired" in reason for lid, reason in interrupted)
        assert lease2.lease_id in released
    finally:
        await hub.shutdown()
        lm.shutdown()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups only")
async def test_stop_process_kills_orphan_children_even_after_leader_exited(tmp_path: Path):
    """Leader spawns a SIGTERM-ignoring child and exits immediately; stop_process must still SIGKILL the PGID."""
    child_pid_file = tmp_path / "child.pid"
    leader_script = tmp_path / "orphan_spawner.py"
    leader_script.write_text(
        f"""
import signal, subprocess, sys
child = subprocess.Popen(
    [sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
with open({str(child_pid_file)!r}, "w", encoding="utf-8") as f:
    f.write(str(child.pid))
sys.exit(0)
""".strip()
        + "\n",
        encoding="utf-8",
    )

    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    lm = LogManager(cfg)
    lm.setup()
    settings = SettingsStore(cfg)
    hub = BrowserHub(cfg, settings, lm)
    pool = hub.get_pool("login")

    child_pid = 0
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(leader_script),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        pool._process = proc
        pool._stdout_task = asyncio.create_task(pool._pipe_stream(proc.stdout, "stdout"))
        pool._stderr_task = asyncio.create_task(pool._pipe_stream(proc.stderr, "stderr"))

        # Wait for leader to exit while its child remains alive in process group proc.pid
        rc = await asyncio.wait_for(proc.wait(), timeout=5.0)
        assert rc == 0
        assert proc.returncode == 0
        for _ in range(50):
            if child_pid_file.is_file() and child_pid_file.read_text(encoding="utf-8").strip():
                break
            await asyncio.sleep(0.02)
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        assert _pid_alive(child_pid), "Child should still be alive after leader exited"

        # stop_process must still killpg SIGTERM -> SIGKILL even though proc.returncode is not None
        await pool.stop_process(reason="test orphan cleanup")
        for _ in range(50):
            if not _pid_alive(child_pid):
                break
            await asyncio.sleep(0.02)
        assert not _pid_alive(child_pid), "Surviving child in PGID must be killed by stop_process()"
        assert pool._stdout_task is None
        assert pool._stderr_task is None
    finally:
        if child_pid > 0 and _pid_alive(child_pid):
            try:
                os.kill(child_pid, signal.SIGKILL)
            except OSError:
                pass
        await hub.shutdown()
        lm.shutdown()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups only")
async def test_stop_process_signals_root_before_sweeping_straggler_children(tmp_path: Path):
    """stop_process() must send SIGTERM to root PID ONLY first so children stay alive during flush,
    then sweep any straggler children in PGID afterward."""
    ready_file = tmp_path / "ready.txt"
    events_file = tmp_path / "events.log"
    child_script = tmp_path / "child_service.py"
    root_script = tmp_path / "root_browser.py"

    child_script.write_text(
        f"""
import signal, time

def on_term(_sig, _frame):
    with open({str(events_file)!r}, "a", encoding="utf-8") as f:
        f.write("child_sigterm\\n")
        f.flush()

signal.signal(signal.SIGTERM, on_term)
while True:
    time.sleep(0.5)
""".strip()
        + "\n",
        encoding="utf-8",
    )

    root_script.write_text(
        f"""
import os, signal, subprocess, sys, time

child = subprocess.Popen(
    [sys.executable, {str(child_script)!r}],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)

def on_term(_sig, _frame):
    # Simulate Chromium flushing Cookies / Local Storage WAL via NetworkService/StorageService
    time.sleep(0.15)
    child_alive = (child.poll() is None)
    with open({str(events_file)!r}, "a", encoding="utf-8") as f:
        f.write(f"root_flushed:child_alive={{child_alive}}\\n")
        f.flush()
    os._exit(0)

signal.signal(signal.SIGTERM, on_term)
with open({str(ready_file)!r}, "w", encoding="utf-8") as f:
    f.write(str(child.pid))
    f.flush()
while True:
    time.sleep(0.5)
""".strip()
        + "\n",
        encoding="utf-8",
    )

    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    lm = LogManager(cfg)
    lm.setup()
    settings = SettingsStore(cfg)
    hub = BrowserHub(cfg, settings, lm)
    pool = hub.get_pool("login")

    child_pid = 0
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(root_script),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        pool._process = proc
        pool._stdout_task = asyncio.create_task(pool._pipe_stream(proc.stdout, "stdout"))
        pool._stderr_task = asyncio.create_task(pool._pipe_stream(proc.stderr, "stderr"))

        for _ in range(100):
            if ready_file.is_file() and ready_file.read_text(encoding="utf-8").strip():
                break
            await asyncio.sleep(0.02)
        child_pid = int(ready_file.read_text(encoding="utf-8").strip())
        # Give child a moment to install its SIGTERM handler
        await asyncio.sleep(0.1)
        assert _pid_alive(proc.pid)
        assert _pid_alive(child_pid)

        await pool.stop_process(reason="release_lease stop_browser")

        events = [line.strip() for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert events, "Expected shutdown events from root and child"
        assert events[0] == "root_flushed:child_alive=True", (
            f"Root must finish flushing with child still alive BEFORE child receives SIGTERM; got {events}"
        )
        assert "child_sigterm" in events[1:], f"Expected post-exit PGID SIGTERM sweep on straggler child; got {events}"

        for _ in range(50):
            if not _pid_alive(child_pid):
                break
            await asyncio.sleep(0.02)
        assert not _pid_alive(child_pid), "SIGTERM-ignoring straggler child must still be SIGKILLed afterward"
        assert pool._stdout_task is None
        assert pool._stderr_task is None
    finally:
        if child_pid > 0 and _pid_alive(child_pid):
            try:
                os.kill(child_pid, signal.SIGKILL)
            except OSError:
                pass
        await hub.shutdown()
        lm.shutdown()


@pytest.mark.asyncio
async def test_stop_process_tries_cdp_browser_close_before_sigterm(tmp_path: Path):
    """When CDP webSocketDebuggerUrl is reachable, stop_process() sends Browser.close first."""
    import json
    import websockets

    close_trigger = tmp_path / "cdp_close.flag"
    sigterm_flag = tmp_path / "got_sigterm.flag"
    received_methods: list[str] = []

    async def ws_handler(websocket):
        async for raw in websocket:
            msg = json.loads(raw)
            received_methods.append(str(msg.get("method", "")))
            if msg.get("method") == "Browser.close":
                close_trigger.write_text("close", encoding="utf-8")
                await websocket.send(json.dumps({"id": msg.get("id", 1), "result": {}}))
                return

    fake_script = tmp_path / "fake_cdp_browser.py"
    fake_script.write_text(
        f"""#!{sys.executable}
import pathlib, signal, sys, time
flag = pathlib.Path({str(close_trigger)!r})
term = pathlib.Path({str(sigterm_flag)!r})
def on_term(_s, _f):
    term.write_text("sigterm", encoding="utf-8")
    sys.exit(0)
signal.signal(signal.SIGTERM, on_term)
for _ in range(600):
    if flag.exists():
        sys.exit(0)
    time.sleep(0.02)
""",
        encoding="utf-8",
    )
    fake_script.chmod(fake_script.stat().st_mode | stat.S_IEXEC)

    async with websockets.serve(ws_handler, "127.0.0.1", 0) as server:
        ws_port = server.sockets[0].getsockname()[1]

        async def fake_probe(_cdp_url: str):
            return {
                "Browser": "FakeChrome/130.0",
                "webSocketDebuggerUrl": f"ws://127.0.0.1:{ws_port}/devtools/browser/test",
            }

        cfg = ManagerConfig.from_env(
            data_dir=tmp_path / "data",
            browser_path=str(fake_script),
            login_browser_cdp_port=19853,
        )
        cfg.ensure_dirs()
        lm = LogManager(cfg)
        lm.setup()
        settings = SettingsStore(cfg)
        hub = BrowserHub(cfg, settings, lm, cdp_probe=fake_probe)
        try:
            lease = await hub.acquire_lease(game_id="oknte", account_tag="cdp_user", purpose="login", pool="login")
            pid = (await hub.get_status())["pools"]["login"]["pid"]
            assert pid is not None

            await hub.release_lease(lease.lease_id, stop_browser=True, pool="login")
            assert received_methods == ["Browser.close"]
            assert not sigterm_flag.exists(), "Browser should have exited cleanly via CDP Browser.close without SIGTERM"
            assert not _pid_alive(pid)
        finally:
            await hub.shutdown()
            lm.shutdown()


@pytest.mark.asyncio
async def test_login_and_task_pools_resolve_identical_profile_dir_for_at_and_cjk_tags(tmp_path: Path):
    """Login (:9223) and task (:9222) pools must always launch Chromium with the exact same --user-data-dir
    for account_tags containing '@' and CJK characters."""
    from cloudgame_manager.browser_hub import BrowserBusyError

    argv_log = tmp_path / "argv.log"
    fake_script = tmp_path / "record_args_browser.py"
    fake_script.write_text(
        f"""#!{sys.executable}
import json, sys, time
with open({str(argv_log)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:], ensure_ascii=False) + "\\n")
    f.flush()
time.sleep(60)
""",
        encoding="utf-8",
    )
    fake_script.chmod(fake_script.stat().st_mode | stat.S_IEXEC)

    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        browser_path=str(fake_script),
        browser_cdp_port=19922,
        login_browser_cdp_port=19923,
    )
    cfg.ensure_dirs()
    lm = LogManager(cfg)
    lm.setup()
    settings = SettingsStore(cfg)

    expected_launches = 0

    async def fake_probe(_cdp_url: str):
        if argv_log.is_file() and len(argv_log.read_text(encoding="utf-8").splitlines()) >= expected_launches:
            return {"Browser": "FakeChrome/130.0"}
        return None

    hub = BrowserHub(cfg, settings, lm, cdp_probe=fake_probe)
    try:
        import json

        complex_tag = "oknte_o9cq802CJNFmx-GxMGGE4gndA8qs@im._账号1_3"
        expected_dir = cfg.browser_profile_dir("oknte", complex_tag)
        assert expected_dir == cfg.browser_profiles_dir / "oknte" / "oknte_o9cq802CJNFmx-GxMGGE4gndA8qs_im___1_3"

        expected_launches = 1
        login_lease = await hub.acquire_lease(
            game_id="oknte", account_tag=complex_tag, purpose="login", pool="login"
        )
        assert login_lease.profile_dir == str(expected_dir)
        assert login_lease.cdp_url == "http://127.0.0.1:19923"
        assert hub.is_profile_leased_in_other_pool("task", "oknte", complex_tag) is True

        # Task pool must refuse opening the exact same profile while login pool holds it
        with pytest.raises(BrowserBusyError):
            await hub.acquire_lease(game_id="oknte", account_tag=complex_tag, purpose="task", pool="task")

        await hub.release_lease(login_lease.lease_id, stop_browser=True, pool="login")
        assert hub.is_profile_leased_in_other_pool("task", "oknte", complex_tag) is False

        expected_launches = 2
        task_lease = await hub.acquire_lease(
            game_id="oknte", account_tag=complex_tag, purpose="task", pool="task"
        )
        assert task_lease.profile_dir == str(expected_dir)
        assert task_lease.profile_dir == login_lease.profile_dir
        assert task_lease.cdp_url == "http://127.0.0.1:19922"
        await hub.release_lease(task_lease.lease_id, stop_browser=True, pool="task")

        # Verify actual --user-data-dir flags passed to both Chromium launches match identically
        launches = [json.loads(line) for line in argv_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(launches) == 2
        login_udd = [a for a in launches[0] if a.startswith("--user-data-dir=")]
        task_udd = [a for a in launches[1] if a.startswith("--user-data-dir=")]
        assert login_udd == [f"--user-data-dir={expected_dir}"]
        assert task_udd == [f"--user-data-dir={expected_dir}"]
        assert "--remote-debugging-port=19923" in launches[0]
        assert "--remote-debugging-port=19922" in launches[1]
    finally:
        await hub.shutdown()
        lm.shutdown()


@pytest.mark.asyncio
async def test_launch_cancellation_cleans_up_process_and_pipe_tasks(tmp_path: Path):
    fake_bin = _make_fake_browser_script(tmp_path)
    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        browser_path=str(fake_bin),
        login_browser_cdp_port=19723,
    )
    cfg.ensure_dirs()
    lm = LogManager(cfg)
    lm.setup()
    settings = SettingsStore(cfg)

    probe_started = asyncio.Event()

    async def never_ready_probe(_cdp_url: str):
        probe_started.set()
        return None

    hub = BrowserHub(cfg, settings, lm, cdp_probe=never_ready_probe)
    pool = hub.get_pool("login")
    try:
        profile_dir = cfg.browser_profile_dir("okww", "cancel_user")
        launch_task = asyncio.create_task(pool.launch("okww", "cancel_user", profile_dir))
        await asyncio.wait_for(probe_started.wait(), timeout=5.0)
        assert pool._process is not None
        spawned_pid = pool._process.pid
        stdout_task = pool._stdout_task
        stderr_task = pool._stderr_task
        assert spawned_pid is not None and _pid_alive(spawned_pid)

        launch_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await launch_task

        assert pool._process is None
        assert pool._stdout_task is None
        assert pool._stderr_task is None
        assert stdout_task is not None and stdout_task.done()
        assert stderr_task is not None and stderr_task.done()
        assert not _pid_alive(spawned_pid)
    finally:
        await hub.shutdown()
        lm.shutdown()


@pytest.mark.asyncio
async def test_pipe_readers_survive_oversized_lines(tmp_path: Path):
    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    lm = LogManager(cfg)
    lm.setup()
    settings = SettingsStore(cfg)
    hub = BrowserHub(cfg, settings, lm)
    runtime = ManagerRuntime(cfg)
    try:
        # 1. BrowserHub._pipe_stream survives ValueError from oversized line
        reader1 = asyncio.StreamReader(limit=32)
        reader1.feed_data(b"X" * 200 + b"\nnormal-browser-line\n")
        reader1.feed_eof()
        await hub.get_pool("login")._pipe_stream(reader1, "stdout")
        br_msgs = [e["message"] for e in lm.recent("browser", limit=50)]
        assert any("truncated oversized" in m for m in br_msgs)
        assert any("normal-browser-line" in m for m in br_msgs)

        # 2. ProcessManager._pipe_output survives ValueError from oversized line
        reader2 = asyncio.StreamReader(limit=32)
        reader2.feed_data(b"Y" * 200 + b"\nnormal-game-line\n")
        reader2.feed_eof()
        await runtime.process_manager._pipe_output("okww", reader2, "stderr")
        game_msgs = [e["message"] for e in runtime.log_manager.recent("game:okww", limit=50)]
        assert any("truncated oversized" in m for m in game_msgs)
        assert any("normal-game-line" in m for m in game_msgs)
    finally:
        await hub.shutdown()
        lm.shutdown()
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_proxy_forward_api_closes_client_and_upstream_on_cancelled_error(tmp_path: Path, monkeypatch):
    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    catalog = GameCatalog([_CountingLoginAdapter()])
    settings = SettingsStore(cfg)
    instances = InstanceStore(cfg)
    instances.upsert(GameInstanceRecord(game_id="okww", installed=True, port=15074, internal_token="tok"))

    fake_pm = SimpleNamespace(
        is_running=lambda _gid: True,
        get_upstream_endpoint=lambda _gid: ("http://127.0.0.1:15074", None),
        browser_hub=None,
    )
    proxy = GameProxy(catalog, settings, instances, fake_pm)  # type: ignore[arg-type]

    def _make_request() -> Request:
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/games/okww/api/cloudgame/status",
            "query_string": b"",
            "headers": [],
        }

        async def _recv():
            return {"type": "http.request", "body": b"", "more_body": False}

        return Request(scope, _recv)

    # Case A: CancelledError during client.send()
    events_a: list[str] = []

    class _CancelOnSendClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def build_request(self, method: str, url: str, headers=None, content=None):
            return ("REQ", method, url)

        async def send(self, req: Any, stream: bool = False):
            raise asyncio.CancelledError("client disconnected during send")

        async def aclose(self) -> None:
            events_a.append("client.aclose")

    monkeypatch.setattr(httpx, "AsyncClient", _CancelOnSendClient)
    with pytest.raises(asyncio.CancelledError):
        await proxy.forward_api(_make_request(), "okww", "api/cloudgame/status")
    assert events_a == ["client.aclose"]

    # Case B: CancelledError during upstream.aread() closes BOTH upstream and client
    events_b: list[str] = []

    class _FakeUpstream:
        status_code = 200
        headers = {"content-type": "application/json"}

        async def aread(self) -> bytes:
            raise asyncio.CancelledError("client disconnected during aread")

        async def aclose(self) -> None:
            events_b.append("upstream.aclose")

    class _CancelOnReadClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def build_request(self, method: str, url: str, headers=None, content=None):
            return ("REQ", method, url)

        async def send(self, req: Any, stream: bool = False):
            return _FakeUpstream()

        async def aclose(self) -> None:
            events_b.append("client.aclose")

    monkeypatch.setattr(httpx, "AsyncClient", _CancelOnReadClient)
    with pytest.raises(asyncio.CancelledError):
        await proxy.forward_api(_make_request(), "okww", "api/cloudgame/status")
    assert events_b == ["upstream.aclose", "client.aclose"]


@pytest.mark.asyncio
async def test_login_session_cancel_deduplicates_release_browser_and_stops_login_chromium(tmp_path: Path):
    fake_bin = _make_fake_browser_script(tmp_path)
    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        browser_path=str(fake_bin),
        browser_cdp_port=19822,
        login_browser_cdp_port=19823,
    )
    adapter = _CountingLoginAdapter()
    runtime = ManagerRuntime(cfg, catalog=GameCatalog([adapter]))

    async def fake_probe(_cdp_url: str):
        return {"Browser": "FakeChrome/130.0"}

    for pool in runtime.browser_hub._pools.values():
        pool._cdp_probe = fake_probe

    inst = GameInstanceRecord(
        game_id="okww",
        installed=True,
        install_mode="local",
        local_source_path=str(tmp_path),
        port=15074,
        internal_token="tok",
    )
    runtime.instance_store.upsert(inst)

    async def fake_ensure_running(gid: str, *, allow_wake: bool = True):
        return inst

    runtime.process_manager.ensure_running = fake_ensure_running  # type: ignore[method-assign]
    runtime.process_manager.is_running = lambda gid: gid == "okww"  # type: ignore[method-assign]

    runtime.queue_manager.start()
    try:
        # 1. Cancel a running login_session -> release_browser called ONCE + login Chromium stopped immediately
        enq = runtime.queue_manager.submit_task(
            game_id="okww", kind="login_session", account_tag="acc_cancel", timeout_sec=60
        )
        tid = enq["task"]["task_id"]

        for _ in range(80):
            cur = runtime.queue_manager.get_task(tid)
            if cur and cur["status"] == "running":
                break
            await asyncio.sleep(0.05)
        assert runtime.queue_manager.get_task(tid)["status"] == "running"  # type: ignore[index]
        assert (await runtime.browser_hub.get_status())["pools"]["login"]["running"] is True

        await runtime.queue_manager.cancel_task(tid, reason="user cancelled login")
        for _ in range(80):
            cur = runtime.queue_manager.get_task(tid)
            if cur and cur["status"] == "cancelled":
                break
            await asyncio.sleep(0.05)
        assert runtime.queue_manager.get_task(tid)["status"] == "cancelled"  # type: ignore[index]
        assert adapter.release_calls == ["login"], f"Expected exactly 1 release_browser call, got {adapter.release_calls}"
        assert (await runtime.browser_hub.get_status())["pools"]["login"]["running"] is False

        # 2. Complete a login_session -> login Chromium ALSO stops immediately
        adapter.release_calls.clear()
        enq2 = runtime.queue_manager.submit_task(
            game_id="okww", kind="login_session", account_tag="acc_done", timeout_sec=60
        )
        tid2 = enq2["task"]["task_id"]
        for _ in range(80):
            cur2 = runtime.queue_manager.get_task(tid2)
            if cur2 and cur2["status"] == "running":
                break
            await asyncio.sleep(0.05)
        assert (await runtime.browser_hub.get_status())["pools"]["login"]["running"] is True
        assert await runtime.queue_manager.complete_login_session(tid2, result={"logged_in": True}) is True
        for _ in range(80):
            cur2 = runtime.queue_manager.get_task(tid2)
            if cur2 and cur2["status"] == "completed":
                break
            await asyncio.sleep(0.05)
        assert runtime.queue_manager.get_task(tid2)["status"] == "completed"  # type: ignore[index]
        assert adapter.release_calls == ["login"]
        assert (await runtime.browser_hub.get_status())["pools"]["login"]["running"] is False
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_log_manager_readonly_recent_and_bounded_job_handlers(tmp_path: Path):
    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    lm = LogManager(cfg)
    lm.setup()
    settings = SettingsStore(cfg)
    instances = InstanceStore(cfg)
    catalog = GameCatalog([_CountingLoginAdapter()])

    try:
        # 1. Read-only recent() MUST NOT auto-allocate _buffers[channel]
        assert lm.recent("nonexistent-probe-channel") == []
        assert "nonexistent-probe-channel" not in lm._buffers
        assert "nonexistent-probe-channel" not in lm.list_channels()

        # 2. GameInstaller closes completed job RotatingFileHandler FDs and bounds _jobs / _job_tasks / buffers
        installer = GameInstaller(cfg, catalog, settings, instances, lm)
        installer._max_completed_jobs = 3

        job_ids: list[str] = []
        for idx in range(5):
            # Trigger fast failing install (missing local source dir) so _run_install_job runs end-to-end
            job = installer.start_install(
                "okww",
                install_mode="local",
                local_source_path=str(tmp_path / f"missing_dir_{idx}"),
                skip_deps=True,
            )
            finished = await installer.wait_for_job(job.job_id)
            assert finished.status == "failed"
            job_ids.append(job.job_id)
            # Handler FD for completed job must already be closed & removed
            assert installer.job_channel(job.job_id) not in lm._file_handlers

        assert len(installer._job_tasks) == 0
        assert len(installer._jobs) == 3
        # Oldest 2 jobs were evicted along with their job:* ring buffers
        for old_jid in job_ids[:2]:
            assert installer.get_job(old_jid) is None
            assert installer.job_channel(old_jid) not in lm._buffers
        # Most recent 3 jobs remain queryable with ring-buffer logs still readable
        for recent_jid in job_ids[2:]:
            assert installer.get_job(recent_jid) is not None
            assert len(lm.recent(installer.job_channel(recent_jid))) > 0

        # 3. SelfUpdater closes completed job RotatingFileHandler FDs and bounds _jobs / _job_tasks / buffers
        updater = SelfUpdater(cfg, settings, lm, app_root=tmp_path / "app_no_git")
        updater._max_completed_jobs = 3

        su_job_ids: list[str] = []
        for idx in range(5):
            jid = f"sujob{idx}"
            rec = JobRecord(
                job_id=jid,
                game_id="cloudgame-manager",
                action="self_update",
                status="succeeded",
                stage="done",
                log_file=str(cfg.job_logs_dir / f"{jid}.log"),
                started_at=f"2026-01-01T00:00:0{idx}+00:00",
                finished_at=f"2026-01-01T00:00:1{idx}+00:00",
            )
            updater._jobs[jid] = rec
            updater._emit_job_log(rec, f"self update log {idx}")
            fh = lm._file_handlers.get(updater.job_channel(jid))
            assert fh is not None
            updater._finalize_job_resources(rec)
            assert updater.job_channel(jid) not in lm._file_handlers
            assert fh.stream is None
            su_job_ids.append(jid)

        assert len(updater._job_tasks) == 0
        assert len(updater._jobs) == 3
        for old_jid in su_job_ids[:2]:
            assert updater.get_job(old_jid) is None
            assert updater.job_channel(old_jid) not in lm._buffers
        for recent_jid in su_job_ids[2:]:
            assert updater.get_job(recent_jid) is not None
            assert len(lm.recent(updater.job_channel(recent_jid))) == 1
    finally:
        lm.shutdown()
