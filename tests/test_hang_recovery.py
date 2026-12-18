"""Regression tests for cloud-game hang recovery, immediate task browser teardown, and error formatting."""

from __future__ import annotations

import asyncio
import logging
import stat
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from cloudgame_manager.browser_hub import build_shared_chromium_args
from cloudgame_manager.catalog import GameCatalog
from cloudgame_manager.catalog.base import (
    GameAdapter,
    GameSpec,
    UnresponsiveBackendError,
    format_exception_brief,
)
from cloudgame_manager.catalog.okww import OkwwAdapter
from cloudgame_manager.config import ManagerConfig
from cloudgame_manager.models import GameInstanceRecord, QueuedTask
from cloudgame_manager.server import ManagerRuntime, create_app


def _make_fake_browser_script(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    script = tmp_path / "fake_chromium.sh"
    script.write_text(
        f"#!/bin/sh\nexec {sys.executable} -c \"import time; time.sleep(60)\"\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


class _ScriptedAdapter(GameAdapter):
    spec = GameSpec(
        id="okww",
        name="Scripted OKWW",
        game_name="Scripted",
        description="Test adapter simulating finish, fail, timeout, and unresponsive poll failures",
        default_repo_url="",
        default_port=15074,
    )

    def __init__(self) -> None:
        self.mode: str = "complete"
        self.abort_return: bool = True
        self.abort_raises: Exception | None = None
        self.abort_calls: int = 0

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
        if self.mode == "complete":
            return {"ok": True}
        if self.mode == "fail":
            raise RuntimeError("simulated task failure")
        if self.mode == "timeout":
            await asyncio.sleep(60)
            return {"ok": True}
        if self.mode == "cancel_wait":
            while not stop_event.is_set():
                await asyncio.sleep(0.02)
            return {"aborted": True}
        if self.mode == "poll_read_timeout":
            cause = httpx.ReadTimeout("")
            raise UnresponsiveBackendError(f"轮询任务状态连续失败 (5 次): {format_exception_brief(cause)}") from cause
        raise AssertionError(f"unknown mode {self.mode}")

    async def abort_running_task(self, *, client, base_url, instance) -> bool:
        self.abort_calls += 1
        if self.abort_raises is not None:
            raise self.abort_raises
        return self.abort_return


async def _wait_task_terminal(runtime: ManagerRuntime, task_id: str, timeout: float = 15.0) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        st = runtime.queue_manager.get_task(task_id)
        if st and st["status"] in ("completed", "failed", "timeout", "cancelled"):
            return st
        await asyncio.sleep(0.05)
    raise AssertionError(f"task {task_id} did not reach terminal state")


def _make_runtime(tmp_path: Path, adapter: GameAdapter) -> ManagerRuntime:
    fake_bin = _make_fake_browser_script(tmp_path)
    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        browser_path=str(fake_bin),
        browser_cdp_port=19822,
        login_browser_cdp_port=19823,
    )
    runtime = ManagerRuntime(cfg, catalog=GameCatalog([adapter]))

    async def fake_probe(_cdp_url: str):
        return {"Browser": "FakeChrome/156.0"}

    runtime.browser_hub._cdp_probe = fake_probe
    for pool in runtime.browser_hub._pools.values():
        pool._cdp_probe = fake_probe

    inst = GameInstanceRecord(
        game_id=adapter.spec.id,
        installed=True,
        install_mode="local",
        local_source_path=str(tmp_path),
        port=15074,
        internal_token="tok",
    )
    runtime.instance_store.upsert(inst)
    runtime.process_manager.is_running = lambda gid: gid == adapter.spec.id  # type: ignore[method-assign]

    async def _ensure_running(gid: str, *, allow_wake: bool = True):
        return runtime.instance_store.get(gid)

    runtime.process_manager.ensure_running = _ensure_running  # type: ignore[method-assign]
    return runtime


@pytest.mark.asyncio
async def test_task_browser_immediately_stops_on_finish_fail_and_timeout(tmp_path: Path):
    """Verify no lingering task Chromium remains after task completion, failure, or timeout."""
    adapter = _ScriptedAdapter()
    runtime = _make_runtime(tmp_path, adapter)
    restarted: list[str] = []

    async def _fake_restart(gid: str):
        restarted.append(gid)
        return {"running": True}

    runtime.process_manager.restart = _fake_restart  # type: ignore[method-assign]
    await runtime.startup()
    try:
        # 1. Task completes -> task Chromium must be stopped immediately
        adapter.mode = "complete"
        res1 = runtime.queue_manager.submit_task(game_id="okww", kind="run_tasks", account_tag="acc1")
        st1 = await _wait_task_terminal(runtime, res1["task"]["task_id"])
        assert st1["status"] == "completed"
        b1 = await runtime.browser_hub.get_status()
        assert b1["pools"]["task"]["running"] is False
        assert b1["pools"]["task"]["pid"] is None

        # 2. Task fails -> task Chromium must be stopped immediately
        adapter.mode = "fail"
        res2 = runtime.queue_manager.submit_task(game_id="okww", kind="run_tasks", account_tag="acc1")
        st2 = await _wait_task_terminal(runtime, res2["task"]["task_id"])
        assert st2["status"] == "failed"
        b2 = await runtime.browser_hub.get_status()
        assert b2["pools"]["task"]["running"] is False
        assert b2["pools"]["task"]["pid"] is None

        # 3. Task cancelled while running -> task Chromium must be stopped immediately
        adapter.mode = "cancel_wait"
        res_cancel = runtime.queue_manager.submit_task(game_id="okww", kind="run_tasks", account_tag="acc1")
        cancel_tid = res_cancel["task"]["task_id"]
        for _ in range(60):
            cur = runtime.queue_manager.get_task(cancel_tid)
            if cur and cur["status"] == "running":
                break
            await asyncio.sleep(0.02)
        await runtime.queue_manager.cancel_task(cancel_tid, reason="test cancel")
        st_cancel = await _wait_task_terminal(runtime, cancel_tid)
        assert st_cancel["status"] == "cancelled"
        b_cancel = await runtime.browser_hub.get_status()
        assert b_cancel["pools"]["task"]["running"] is False
        assert b_cancel["pools"]["task"]["pid"] is None
    finally:
        await runtime.shutdown()

    # 4. Task times out via asyncio.wait_for (with clean abort) -> task Chromium stopped immediately, NO restart
    adapter2 = _ScriptedAdapter()
    adapter2.mode = "timeout"
    adapter2.abort_return = True
    runtime2 = _make_runtime(tmp_path / "t_timeout", adapter2)
    restarted2: list[str] = []

    async def _fake_restart2(gid: str):
        restarted2.append(gid)
        return {"running": True}

    runtime2.process_manager.restart = _fake_restart2  # type: ignore[method-assign]
    try:
        lane = runtime2.queue_manager._lanes["task"]
        t_timeout = QueuedTask(task_id="to1", game_id="okww", kind="run_tasks", account_tag="acc1", timeout_sec=0.15)  # type: ignore[arg-type]
        await runtime2.queue_manager._execute_single(lane, t_timeout)
        assert t_timeout.status == "timeout"
        assert adapter2.abort_calls == 1
        assert restarted2 == []
        b3 = await runtime2.browser_hub.get_status()
        assert b3["pools"]["task"]["running"] is False
        assert b3["pools"]["task"]["pid"] is None
    finally:
        await runtime2.shutdown()


@pytest.mark.asyncio
async def test_unresponsive_poll_and_failed_timeout_abort_trigger_child_restart(tmp_path: Path):
    """Verify unresponsive game backend triggers automatic process_manager.restart() after browser teardown."""
    adapter = _ScriptedAdapter()
    runtime = _make_runtime(tmp_path, adapter)
    events: list[str] = []

    orig_release = runtime.browser_hub.release_lease

    async def _tracked_release(lease_id: str, *, stop_browser=None, pool=None):
        events.append(f"release:{pool}:{stop_browser}")
        return await orig_release(lease_id, stop_browser=stop_browser, pool=pool)

    async def _fake_restart(gid: str):
        # Task browser must already be stopped before child process restarts
        b_st = await runtime.browser_hub.get_status()
        assert b_st["pools"]["task"]["running"] is False
        events.append(f"restart:{gid}")
        return {"running": True}

    runtime.browser_hub.release_lease = _tracked_release  # type: ignore[method-assign]
    runtime.process_manager.restart = _fake_restart  # type: ignore[method-assign]

    try:
        lane = runtime.queue_manager._lanes["task"]

        # Case A: Consecutive HTTP poll ReadTimeout + abort_running_task fails -> restart child process
        adapter.mode = "poll_read_timeout"
        adapter.abort_return = False
        t_poll = QueuedTask(task_id="poll1", game_id="okww", kind="run_tasks", account_tag="acc1", timeout_sec=30)
        await runtime.queue_manager._execute_single(lane, t_poll)
        assert t_poll.status == "failed"
        assert "ReadTimeout" in t_poll.error
        assert events == ["release:task:True", "restart:okww"]

        # Case B: Execution timeout + abort_running_task raises ConnectTimeout -> restart child process
        events.clear()
        adapter.mode = "timeout"
        adapter.abort_raises = httpx.ConnectTimeout("")
        t_to = QueuedTask(task_id="to2", game_id="okww", kind="run_tasks", account_tag="acc1", timeout_sec=0.15)  # type: ignore[arg-type]
        await runtime.queue_manager._execute_single(lane, t_to)
        assert t_to.status == "timeout"
        assert events == ["release:task:True", "restart:okww"]
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_process_manager_ensure_running_restarts_alive_but_unhealthy_process(tmp_path: Path):
    """Verify ensure_running() restarts an alive child process that fails health probing."""
    from types import SimpleNamespace

    from cloudgame_manager.process_manager import _ManagedProc

    adapter = _ScriptedAdapter()
    runtime = _make_runtime(tmp_path, adapter)
    # Restore real ensure_running on a fresh runtime
    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data_pm")
    runtime2 = ManagerRuntime(cfg, catalog=GameCatalog([adapter]))
    runtime2.instance_store.upsert(
        GameInstanceRecord(
            game_id="okww",
            installed=True,
            install_mode="local",
            local_source_path=str(tmp_path),
            port=15074,
            auto_wake=True,
            internal_token="tok",
        )
    )
    fake_proc = SimpleNamespace(pid=99999, returncode=None)
    runtime2.process_manager._procs["okww"] = _ManagedProc(
        game_id="okww",
        process=fake_proc,  # type: ignore[arg-type]
        started_at=0.0,
        healthy=False,
    )

    restarted: list[str] = []

    async def _probe_false(_inst):
        return False

    async def _fake_restart(gid: str):
        restarted.append(gid)
        return {"running": True, "healthy": True}

    runtime2.process_manager._probe_health = _probe_false  # type: ignore[method-assign]
    runtime2.process_manager.restart = _fake_restart  # type: ignore[method-assign]
    try:
        inst = await runtime2.process_manager.ensure_running("okww", allow_wake=True)
        assert inst.game_id == "okww"
        assert restarted == ["okww"]
    finally:
        runtime2.process_manager._procs.clear()
        await runtime2.shutdown()
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_empty_httpx_timeout_error_formatting_in_poll_and_restore(caplog):
    """Verify httpx.ReadTimeout('') and httpx.ConnectTimeout('') produce non-empty error messages."""
    assert format_exception_brief(httpx.ReadTimeout("")) == "ReadTimeout"
    assert format_exception_brief(httpx.ConnectTimeout("timed out")) == "ConnectTimeout: timed out"

    adapter = OkwwAdapter()
    inst = GameInstanceRecord(game_id="okww", port=15074, internal_token="tok")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/task/run":
            return httpx.Response(200, json={"success": True, "data": {"running": True, "run_id": "r1"}})
        if request.url.path == "/api/task/status":
            raise httpx.ReadTimeout("")
        if request.url.path == "/api/tasks/DailyTask/config":
            raise httpx.ConnectTimeout("")
        if request.url.path == "/api/task/stop":
            raise httpx.ReadTimeout("")
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        task = QueuedTask(
            task_id="t1",
            game_id="okww",
            kind="run_tasks",
            account_tag="acc1",
            payload={"tasks": ["DailyTask"], "poll_interval": 0.01, "max_poll_errors": 2},
        )
        with pytest.raises(UnresponsiveBackendError, match=r"轮询任务状态连续失败 \(2 次\): ReadTimeout"):
            await adapter.execute_queued_task(
                client=client,
                base_url="http://mock",
                instance=inst,
                task=task,
                stop_event=asyncio.Event(),
            )

        # abort_running_task must return False when POST /api/task/stop times out
        assert await adapter.abort_running_task(client=client, base_url="http://mock", instance=inst) is False

        # restore_task_config_snapshots must log exception class name instead of blank
        with caplog.at_level(logging.ERROR, logger="cloudgame_manager.catalog"):
            await adapter.restore_task_config_snapshots(
                client=client,
                base_url="http://mock",
                instance=inst,
                snapshots=[("DailyTask", {"foo": "bar"})],
            )
        assert any("ConnectTimeout" in rec.getMessage() for rec in caplog.records)


def test_build_shared_chromium_args_includes_swiftshader(tmp_path: Path):
    """Verify --enable-unsafe-swiftshader is passed so headless WebGL works on Chromium 156+."""
    args = build_shared_chromium_args(cdp_port=9222, profile_dir=tmp_path / "profile")
    assert "--enable-unsafe-swiftshader" in args


@pytest.mark.asyncio
async def test_queue_submit_honors_timeout_sec_and_timeout_seconds(tmp_path: Path):
    """Verify /api/queue/tasks honors both timeout_sec and timeout_seconds per-task overrides."""
    adapter = _ScriptedAdapter()
    runtime = _make_runtime(tmp_path, adapter)
    app = create_app(runtime)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        r1 = await client.post(
            "/api/queue/tasks",
            json={"game_id": "okww", "kind": "run_tasks", "account_tag": "a1", "timeout_sec": 900},
        )
        assert r1.status_code == 202
        assert r1.json()["data"]["task"]["timeout_sec"] == 900

        r2 = await client.post(
            "/api/queue/tasks",
            json={"game_id": "okww", "kind": "run_tasks", "account_tag": "a2", "timeout_seconds": 600},
        )
        assert r2.status_code == 202
        assert r2.json()["data"]["task"]["timeout_sec"] == 600
    await runtime.shutdown()
