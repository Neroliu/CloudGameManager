"""Unit tests for OknteAdapter in CloudGameManager."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from cloudgame_manager.catalog import GameCatalog
from cloudgame_manager.catalog.oknte import OknteAdapter
from cloudgame_manager.models import GameInstanceRecord, ManagerSettings, QueuedTask


def test_catalog_registers_oknte_adapter():
    catalog = GameCatalog()
    assert "okww" in catalog.list_ids()
    assert "m7a" in catalog.list_ids()
    assert "okef" in catalog.list_ids()
    assert "oknte" in catalog.list_ids()
    adapter = catalog.get("oknte")
    assert isinstance(adapter, OknteAdapter)
    assert adapter.spec.default_port == 15077
    assert adapter.spec.default_branch == "main"
    assert adapter.spec.default_repo_url == "https://github.com/Neroliu/ok-nte.git"
    assert adapter.spec.supports_cdp is True
    assert adapter.spec.supports_webui_proxy is True
    assert "shared_browser_cdp" in adapter.spec.capabilities


def test_oknte_install_launch_and_env(tmp_path: Path):
    adapter = OknteAdapter()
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
    assert "ok-script==3.0.20" in steps_uv[1][1]
    assert "--no-deps" in steps_uv[1][1]

    steps_pip = adapter.build_install_commands(
        repo_dir=repo_dir,
        venv_python=venv_python,
        use_uv=False,
    )
    assert "-m" in steps_pip[0][1] and "pip" in steps_pip[0][1]
    assert "ok-script==3.0.20" in steps_pip[1][1]

    inst = GameInstanceRecord(
        game_id="oknte",
        port=15077,
        internal_token="secret-oknte-tok",
        browser_mode="cdp",
        extra_env={"OKNTE_DAILY_TIME": "05:00"},
    )
    adapter.post_install(
        instance=inst,
        game_dir=game_dir,
        repo_dir=repo_dir,
        browser_profiles_dir=profiles_dir,
    )
    assert (game_dir / "configs" / "devices.json").is_file()
    assert (game_dir / "logs").is_dir()
    assert (game_dir / "user_data").is_dir()
    assert (profiles_dir / "oknte").is_dir()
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
    assert "15077" in cmd

    settings = ManagerSettings(browser_headless=True, browser_path="/usr/bin/chromium")
    env = adapter.build_launch_env(
        instance=inst,
        game_dir=game_dir,
        repo_dir=repo_dir,
        settings=settings,
        browser_cdp_url="http://127.0.0.1:9222",
        browser_profiles_dir=profiles_dir,
    )
    assert env["OKNTE_ACCESS_TOKEN"] == "secret-oknte-tok"
    assert env["OKNTE_CDP_URL"] == "http://127.0.0.1:9222"
    assert env["CGM_BROWSER_CDP_URL"] == "http://127.0.0.1:9222"
    assert env["OKNTE_PROFILE_ROOT"] == str(profiles_dir / "oknte")
    assert env["OKNTE_USER_DATA_DIR"] == str(game_dir / "user_data")
    assert env["OKNTE_ISOLATE_TASK_WORKER"] == "false"
    assert env["OKNTE_BROWSER_PATH"] == "/usr/bin/chromium"
    assert env["OKNTE_DAILY_TIME"] == "05:00"
    assert env["CGM_GAME_ID"] == "oknte"


@pytest.mark.asyncio
async def test_oknte_execute_queued_task_and_abort():
    adapter = OknteAdapter()
    inst = GameInstanceRecord(game_id="oknte", port=15077, internal_token="tok-nte", browser_mode="cdp")
    poll_count = {"n": 0}
    stopped = {"called": False}
    seen_body: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer tok-nte"
        if request.url.path == "/api/task/run":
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
            task_id="t-nte-1",
            game_id="oknte",
            kind="run_tasks",
            account_tag="acc-a",
            payload={"poll_interval": 0.01},
        )
        res = await adapter.execute_queued_task(
            client=client,
            base_url="http://127.0.0.1:15077",
            instance=inst,
            task=task,
            stop_event=asyncio.Event(),
        )
        assert res["last_exit_code"] == 0
        assert seen_body["tasks"] == ["DailyRoutineTask"]
        assert seen_body["account_tag"] == "acc-a"
        assert seen_body["isolate_worker"] is False
        assert poll_count["n"] == 2

        await adapter.abort_running_task(client=client, base_url="http://127.0.0.1:15077", instance=inst)
        assert stopped["called"] is True
