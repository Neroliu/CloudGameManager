"""Regression tests for live cloud_quota streaming and no_playtime early-stop handling."""

from __future__ import annotations

import asyncio
import stat
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from cloudgame_manager.catalog import GameCatalog
from cloudgame_manager.catalog.base import (
    _FAILED_RESULT_STATES,
    CloudPlaytimeExhaustedError,
    GameAdapter,
    GameSpec,
)
from cloudgame_manager.catalog.bgi import BgiAdapter
from cloudgame_manager.catalog.m7a import M7aAdapter
from cloudgame_manager.catalog.okef import OkefAdapter
from cloudgame_manager.catalog.oknte import OknteAdapter
from cloudgame_manager.catalog.okww import OkwwAdapter
from cloudgame_manager.config import ManagerConfig
from cloudgame_manager.models import GameInstanceRecord, QueuedTask
from cloudgame_manager.server import ManagerRuntime

SAMPLE_QUOTA_OK: dict[str, Any] = {
    "supported": True,
    "checked": True,
    "has_pass": True,
    "pass_name": "畅玩卡",
    "pass_days_left": 18,
    "pass_expire_text": "剩余18天",
    "remaining_minutes": 125,
    "free_minutes": 120,
    "paid_minutes": 5,
    "remaining_text": "2小时5分钟",
    "can_play": True,
    "exhausted": False,
    "raw_summary": "畅玩卡剩余18天，剩余2小时5分钟",
}

SAMPLE_QUOTA_EXHAUSTED: dict[str, Any] = {
    "supported": True,
    "checked": True,
    "has_pass": False,
    "pass_name": "",
    "pass_days_left": 0,
    "pass_expire_text": "",
    "remaining_minutes": 0,
    "free_minutes": 0,
    "paid_minutes": 0,
    "remaining_text": "0分钟",
    "can_play": False,
    "exhausted": True,
    "raw_summary": "免费时长0分钟，付费时长0分钟",
}


def _make_fake_browser_script(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    script = tmp_path / "fake_chromium.sh"
    script.write_text(
        f"#!/bin/sh\nexec {sys.executable} -c \"import time; time.sleep(60)\"\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def _make_runtime(tmp_path: Path, adapter: GameAdapter) -> ManagerRuntime:
    fake_bin = _make_fake_browser_script(tmp_path)
    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        browser_path=str(fake_bin),
        browser_cdp_port=19922,
        login_browser_cdp_port=19923,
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


async def _wait_task_terminal(runtime: ManagerRuntime, task_id: str, timeout: float = 15.0) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        st = runtime.queue_manager.get_task(task_id)
        if st and st["status"] in ("completed", "failed", "timeout", "cancelled"):
            return st
        await asyncio.sleep(0.02)
    raise AssertionError(f"task {task_id} did not reach terminal state")


def test_failed_result_states_include_no_playtime_and_zero_duration():
    assert "no_playtime" in _FAILED_RESULT_STATES
    assert "zero_duration" in _FAILED_RESULT_STATES


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "adapter_cls,game_id",
    [
        (OkwwAdapter, "okww"),
        (M7aAdapter, "m7a"),
        (OkefAdapter, "okef"),
        (OknteAdapter, "oknte"),
        (BgiAdapter, "bgi"),
    ],
)
async def test_all_adapters_forward_live_cloud_quota_and_remain_backwards_compatible(
    adapter_cls: type[GameAdapter],
    game_id: str,
):
    """Every concrete adapter threads optional on_status into _dispatch_and_poll_http_task."""
    adapter = adapter_cls()
    inst = GameInstanceRecord(game_id=game_id, port=15074, internal_token="tok")
    poll_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        if request.url.path == "/api/task/run":
            return httpx.Response(200, json={"success": True, "data": {"running": False, "run_id": "r-quota"}})
        if request.url.path == "/api/task/status":
            poll_count += 1
            if poll_count == 1:
                # Stale run_id should not trigger on_status
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {
                            "running": False,
                            "run_id": "r-stale",
                            "cloud_quota": {"remaining_minutes": 999},
                        },
                    },
                )
            if poll_count == 2:
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {
                            "running": True,
                            "run_id": "r-quota",
                            "cloud_quota": SAMPLE_QUOTA_OK,
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "running": False,
                        "run_id": "r-quota",
                        "last_exit_code": 0,
                        "last_result": "success",
                        "cloud_quota": {**SAMPLE_QUOTA_OK, "remaining_minutes": 110},
                    },
                },
            )
        return httpx.Response(404)

    seen_updates: list[dict[str, Any]] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        task = QueuedTask(
            task_id=f"t-{game_id}",
            game_id=game_id,
            kind="run_tasks",
            account_tag="acc1",
            payload={"poll_interval": 0.01},
        )
        res = await adapter.execute_queued_task(
            client=client,
            base_url="http://mock",
            instance=inst,
            task=task,
            stop_event=asyncio.Event(),
            on_status=seen_updates.append,
        )
        assert len(seen_updates) == 2
        assert seen_updates[0]["running"] is True
        assert seen_updates[0]["cloud_quota"]["remaining_minutes"] == 125
        assert seen_updates[1]["running"] is False
        assert seen_updates[1]["cloud_quota"]["remaining_minutes"] == 110
        assert res["cloud_quota"]["remaining_minutes"] == 110

        # Backwards compatibility: calling without on_status still succeeds
        poll_count = 1
        res_compat = await adapter.execute_queued_task(
            client=client,
            base_url="http://mock",
            instance=inst,
            task=task,
            stop_event=asyncio.Event(),
        )
        assert res_compat["last_result"] == "success"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status_payload,expect_exhausted_err",
    [
        (
            {
                "running": False,
                "run_id": "r1",
                "last_exit_code": 0,
                "last_result": "no_playtime",
                "last_error": "云游戏时长不足，已提前退出",
                "cloud_quota": SAMPLE_QUOTA_EXHAUSTED,
            },
            True,
        ),
        (
            {
                "running": False,
                "run_id": "r1",
                "last_exit_code": 2,
                "last_result": "zero_duration",
                "cloud_quota": SAMPLE_QUOTA_EXHAUSTED,
            },
            True,
        ),
        (
            {
                "running": False,
                "run_id": "r1",
                "last_exit_code": 1,
                "last_result": "failed",
                "last_error": "cloud session rejected",
                "cloud_quota": SAMPLE_QUOTA_EXHAUSTED,
            },
            True,
        ),
        (
            # Finished cleanly with exit_code=0 and last_result=success -> do NOT fail even if quota hit 0 at end
            {
                "running": False,
                "run_id": "r1",
                "last_exit_code": 0,
                "last_result": "success",
                "cloud_quota": SAMPLE_QUOTA_EXHAUSTED,
            },
            False,
        ),
    ],
)
async def test_dispatch_and_poll_detects_cloud_playtime_exhausted(
    status_payload: dict[str, Any],
    expect_exhausted_err: bool,
):
    adapter = OkwwAdapter()
    inst = GameInstanceRecord(game_id="okww", port=15074, internal_token="tok")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/task/run":
            return httpx.Response(200, json={"success": True, "data": {"running": True, "run_id": "r1"}})
        if request.url.path == "/api/task/status":
            return httpx.Response(200, json={"success": True, "data": status_payload})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        task = QueuedTask(
            task_id="t-np",
            game_id="okww",
            kind="run_tasks",
            account_tag="acc1",
            payload={"poll_interval": 0.01},
        )
        if expect_exhausted_err:
            with pytest.raises(CloudPlaytimeExhaustedError) as exc_info:
                await adapter.execute_queued_task(
                    client=client,
                    base_url="http://mock",
                    instance=inst,
                    task=task,
                    stop_event=asyncio.Event(),
                )
            assert exc_info.value.stop_reason == "no_playtime"
            assert exc_info.value.cloud_quota == SAMPLE_QUOTA_EXHAUSTED
        else:
            res = await adapter.execute_queued_task(
                client=client,
                base_url="http://mock",
                instance=inst,
                task=task,
                stop_event=asyncio.Event(),
            )
            assert res["last_result"] == "success"
            assert res["cloud_quota"] == SAMPLE_QUOTA_EXHAUSTED


class _LiveQuotaAdapter(GameAdapter):
    spec = GameSpec(
        id="okww",
        name="Live Quota OKWW",
        game_name="Live Quota Test",
        description="Simulates live cloud_quota updates while running and clean no_playtime early stop",
        default_repo_url="",
        default_port=15074,
    )

    def __init__(self) -> None:
        self.quota_emitted = asyncio.Event()
        self.proceed_finish = asyncio.Event()
        self.abort_calls = 0
        self.restored_snapshots: list[tuple[str, dict[str, Any]]] = []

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

    async def apply_task_config_overrides(
        self,
        *,
        client,
        base_url,
        instance,
        overrides,
        applied_snapshots,
    ) -> None:
        for tid, patch in overrides.items():
            applied_snapshots.append((tid, {k: "baseline" for k in patch}))

    async def restore_task_config_snapshots(
        self,
        *,
        client,
        base_url,
        instance,
        snapshots,
    ) -> None:
        self.restored_snapshots.extend(snapshots)

    async def execute_queued_task(
        self,
        *,
        client,
        base_url,
        instance,
        task,
        stop_event,
        on_status=None,
    ) -> dict[str, Any]:
        scenario = str((task.payload or {}).get("scenario") or "live_complete")
        if scenario == "live_complete":
            assert on_status is not None
            # Emit initial quota, then duplicate (should be deduped), then updated quota
            on_status({"running": True, "cloud_quota": SAMPLE_QUOTA_OK})
            on_status({"running": True, "cloud_quota": dict(SAMPLE_QUOTA_OK)})
            self.quota_emitted.set()
            await asyncio.wait_for(self.proceed_finish.wait(), timeout=5.0)
            updated_quota = {**SAMPLE_QUOTA_OK, "remaining_minutes": 115}
            on_status({"running": True, "cloud_quota": updated_quota})
            return {"last_result": "success", "last_exit_code": 0}
        if scenario == "no_playtime":
            assert on_status is not None
            on_status({"running": True, "cloud_quota": SAMPLE_QUOTA_EXHAUSTED})
            raise CloudPlaytimeExhaustedError(
                "云游戏时长已耗尽，停止运行",
                cloud_quota=SAMPLE_QUOTA_EXHAUSTED,
                stop_reason="no_playtime",
            )
        if scenario == "next_user_ok":
            return {"last_result": "success", "cloud_quota": SAMPLE_QUOTA_OK}
        raise AssertionError(f"unexpected scenario {scenario}")

    async def abort_running_task(self, *, client, base_url, instance) -> bool:
        self.abort_calls += 1
        return True


@pytest.mark.asyncio
async def test_queue_manager_mirrors_live_cloud_quota_while_running_and_notifies_subscribers(tmp_path: Path):
    """Verify task.result['cloud_quota'] is populated LIVE while running and broadcast to SSE listeners."""
    adapter = _LiveQuotaAdapter()
    runtime = _make_runtime(tmp_path, adapter)
    sub_q = runtime.queue_manager.subscribe_events()
    await runtime.startup()
    try:
        submitted = runtime.queue_manager.submit_task(
            game_id="okww",
            kind="run_tasks",
            account_tag="acc-live",
            payload={"scenario": "live_complete"},
        )
        tid = submitted["task"]["task_id"]

        await asyncio.wait_for(adapter.quota_emitted.wait(), timeout=5.0)

        # While STILL running, get_task() must already expose live cloud_quota!
        running_view = runtime.queue_manager.get_task(tid)
        assert running_view is not None
        assert running_view["status"] == "running"
        assert running_view["result"]["cloud_quota"] == SAMPLE_QUOTA_OK

        # Snapshot must also expose live cloud_quota on current task
        snap = runtime.queue_manager.get_snapshot()
        assert snap["current"]["task_id"] == tid
        assert snap["current"]["result"]["cloud_quota"] == SAMPLE_QUOTA_OK

        # Allow task to emit updated quota and finish
        adapter.proceed_finish.set()
        done = await _wait_task_terminal(runtime, tid)
        assert done["status"] == "completed"
        # Final result returned without cloud_quota still preserves the last streamed cloud_quota
        assert done["result"]["cloud_quota"]["remaining_minutes"] == 115

        # Drain subscriber events and verify live task_progress broadcasts (deduplicated)
        events: list[dict[str, Any]] = []
        while not sub_q.empty():
            events.append(sub_q.get_nowait())
        progress_events = [e for e in events if e.get("event") == "task_progress"]
        assert len(progress_events) == 2
        assert progress_events[0]["cloud_quota"]["remaining_minutes"] == 125
        assert progress_events[0]["task"]["status"] == "running"
        assert progress_events[1]["cloud_quota"]["remaining_minutes"] == 115
    finally:
        runtime.queue_manager.unsubscribe_events(sub_q)
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_queue_manager_handles_no_playtime_cleanly_without_restart_and_advances_queue(tmp_path: Path):
    """Verify CloudPlaytimeExhaustedError fails cleanly with stop_reason+quota, stops Chromium, never restarts child, and proceeds to next user."""
    adapter = _LiveQuotaAdapter()
    runtime = _make_runtime(tmp_path, adapter)
    restarted: list[str] = []
    release_calls: list[tuple[str | None, bool | None]] = []

    orig_release = runtime.browser_hub.release_lease

    async def _tracked_release(lease_id: str, *, stop_browser=None, pool=None):
        release_calls.append((pool, stop_browser))
        return await orig_release(lease_id, stop_browser=stop_browser, pool=pool)

    async def _fake_restart(gid: str):
        restarted.append(gid)
        return {"running": True}

    runtime.browser_hub.release_lease = _tracked_release  # type: ignore[method-assign]
    runtime.process_manager.restart = _fake_restart  # type: ignore[method-assign]
    await runtime.startup()
    try:
        sub1 = runtime.queue_manager.submit_task(
            game_id="okww",
            kind="run_tasks",
            account_tag="acc-empty",
            payload={
                "scenario": "no_playtime",
                "task_config_overrides": {"DailyTask": {"flag": True}},
            },
        )
        sub2 = runtime.queue_manager.submit_task(
            game_id="okww",
            kind="run_tasks",
            account_tag="acc-next",
            payload={"scenario": "next_user_ok"},
        )
        tid1 = sub1["task"]["task_id"]
        tid2 = sub2["task"]["task_id"]

        st1 = await _wait_task_terminal(runtime, tid1)
        st2 = await _wait_task_terminal(runtime, tid2)

        # First user failed cleanly with stop_reason + full cloud_quota
        assert st1["status"] == "failed"
        assert "云游戏时长已耗尽" in st1["error"]
        assert st1["result"]["stop_reason"] == "no_playtime"
        assert st1["result"]["last_result"] == "no_playtime"
        assert st1["result"]["cloud_quota"] == SAMPLE_QUOTA_EXHAUSTED

        # Child process was NEVER restarted and abort_running_task was NOT called
        assert restarted == []
        assert adapter.abort_calls == 0

        # Baseline task config snapshot was still restored in finally
        assert adapter.restored_snapshots == [("DailyTask", {"flag": "baseline"})]

        # Browser lease was released with stop_browser=True and queue proceeded to next user
        assert ("task", True) in release_calls
        assert st2["status"] == "completed"
        assert st2["result"]["cloud_quota"] == SAMPLE_QUOTA_OK

        # Browser pool is stopped after queue drains
        b_status = await runtime.browser_hub.get_status()
        assert b_status["pools"]["task"]["running"] is False
        assert b_status["pools"]["task"]["pid"] is None
    finally:
        await runtime.shutdown()
