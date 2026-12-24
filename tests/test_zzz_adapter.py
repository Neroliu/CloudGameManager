"""Unit tests for ZzzAdapter integration in CloudGameManager."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from cloudgame_manager.catalog import GameCatalog
from cloudgame_manager.catalog.zzz import ZzzAdapter
from cloudgame_manager.models import GameInstanceRecord, ManagerSettings, QueuedTask


def test_catalog_registers_zzz_adapter():
    catalog = GameCatalog()
    assert "zzz" in catalog.list_ids()
    adapter = catalog.get("zzz")
    assert isinstance(adapter, ZzzAdapter)
    assert adapter.spec.default_port == 15078
    assert adapter.spec.default_branch == "main"
    assert adapter.spec.default_transport_mode == "native"
    assert adapter.spec.supports_cdp is False
    assert adapter.spec.supports_webui_proxy is True
    assert "qrcode_login" in adapter.spec.capabilities
    assert "native_webrtc" in adapter.spec.capabilities


def test_zzz_install_launch_and_env(tmp_path: Path):
    adapter = ZzzAdapter()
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
    assert len(steps_uv) == 1
    assert "requirements.txt" in " ".join(steps_uv[0][1])
    assert "--index-url" in steps_uv[0][1]

    steps_pip = adapter.build_install_commands(
        repo_dir=repo_dir,
        venv_python=venv_python,
        use_uv=False,
    )
    assert "-m" in steps_pip[0][1] and "pip" in steps_pip[0][1]

    inst = GameInstanceRecord(
        game_id="zzz",
        port=15078,
        internal_token="secret-zzz-tok",
        transport_mode="native",
        extra_env={"ZZZ_APP_VERSION": "3.5.0", "ZZZ_ACCESS_TOKEN": "should-be-ignored"},
    )
    adapter.post_install(
        instance=inst,
        game_dir=game_dir,
        repo_dir=repo_dir,
        browser_profiles_dir=profiles_dir,
    )
    assert (game_dir / "userdata").is_dir()
    assert (game_dir / "configs").is_dir()
    assert (game_dir / "logs").is_dir()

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
    assert "15078" in cmd

    settings = ManagerSettings()
    env = adapter.build_launch_env(
        instance=inst,
        game_dir=game_dir,
        repo_dir=repo_dir,
        settings=settings,
        browser_cdp_url="",
        browser_profiles_dir=profiles_dir,
        transport_mode="browser",  # Cloud ZZZ always forces native WebRTC
        native_sidecar_url="http://127.0.0.1:19800",
        native_sidecar_token="sidecar-secret",
    )
    assert env["ZZZ_ACCESS_TOKEN"] == "secret-zzz-tok"
    assert env["ZZZ_TRANSPORT_MODE"] == "native"
    assert env["CGM_TRANSPORT_MODE"] == "native"
    assert env["ZZZ_NATIVE_SIDECAR_URL"] == "http://127.0.0.1:19800"
    assert env["ZZZ_NATIVE_SIDECAR_TOKEN"] == "sidecar-secret"
    assert env["ZZZ_DATA_DIR"] == str(game_dir / "userdata")
    assert env["ZZZ_APP_VERSION"] == "3.5.0"


@pytest.mark.asyncio
async def test_zzz_execute_queued_task_and_abort():
    adapter = ZzzAdapter()
    inst = GameInstanceRecord(game_id="zzz", port=15078, internal_token="tok-zzz", transport_mode="native")
    poll_count = {"n": 0}
    stopped = {"called": False}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer tok-zzz"
        if request.url.path == "/api/task/run":
            import json as _json

            sent = _json.loads(request.content.decode("utf-8"))
            assert sent["max_queue_time"] == 2400
            assert sent["use_paid_time"] is True
            return httpx.Response(
                200,
                json={"success": True, "message": "started", "data": {"running": True, "run_id": "zzz-1"}},
            )
        if request.url.path == "/api/task/status":
            poll_count["n"] += 1
            if poll_count["n"] == 1:
                return httpx.Response(200, json={"success": True, "data": {"running": True, "run_id": "zzz-1"}})
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "running": False,
                        "run_id": "zzz-1",
                        "last_exit_code": 0,
                        "last_result": "completed",
                        "last_error": "",
                    },
                },
            )
        if request.url.path == "/api/task/stop":
            stopped["called"] = True
            return httpx.Response(200, json={"success": True})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        task = QueuedTask(
            task_id="t-zzz-1",
            game_id="zzz",
            kind="run_tasks",
            account_tag="acc1",
            timeout_sec=2400,
            payload={"poll_interval": 0.01, "use_paid_time": True},
        )
        res = await adapter.execute_queued_task(
            client=client,
            base_url="http://127.0.0.1:15078",
            instance=inst,
            task=task,
            stop_event=asyncio.Event(),
        )
        assert res["last_exit_code"] == 0
        assert poll_count["n"] == 2
        assert await adapter.abort_running_task(client=client, base_url="http://127.0.0.1:15078", instance=inst) is True
        assert stopped["called"] is True
