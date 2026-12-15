"""Unit tests for M7aAdapter integration in CloudGameManager."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest import mock

import httpx
import pytest

from cloudgame_manager.catalog import GameCatalog
from cloudgame_manager.catalog.m7a import M7aAdapter
from cloudgame_manager.models import GameInstanceRecord, ManagerSettings, QueuedTask


def test_catalog_registers_m7a_adapter():
    catalog = GameCatalog()
    assert "okww" in catalog.list_ids()
    assert "m7a" in catalog.list_ids()
    adapter = catalog.get("m7a")
    assert isinstance(adapter, M7aAdapter)
    assert adapter.spec.default_port == 15075
    assert adapter.spec.default_branch == "main"
    assert adapter.spec.supports_cdp is True
    assert adapter.spec.supports_webui_proxy is True
    assert "qrcode_login" in adapter.spec.capabilities


def test_m7a_install_launch_and_env(tmp_path: Path):
    adapter = M7aAdapter()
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
    assert steps_uv[1][1] == [str(venv_python), "-m", "tools.i18n", "compile"]

    steps_pip = adapter.build_install_commands(
        repo_dir=repo_dir,
        venv_python=venv_python,
        use_uv=False,
    )
    assert "-m" in steps_pip[0][1] and "pip" in steps_pip[0][1]

    inst = GameInstanceRecord(
        game_id="m7a",
        port=15075,
        internal_token="secret-m7a-tok",
        browser_mode="cdp",
        extra_env={"M7A_USE_PAID_TIME": "true"},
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
    assert (profiles_dir / "m7a").is_dir()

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
    assert "15075" in cmd

    settings = ManagerSettings(browser_headless=True, browser_path="/usr/bin/chromium")
    env = adapter.build_launch_env(
        instance=inst,
        game_dir=game_dir,
        repo_dir=repo_dir,
        settings=settings,
        browser_cdp_url="http://127.0.0.1:9222",
        browser_profiles_dir=profiles_dir,
    )
    assert env["M7A_ACCESS_TOKEN"] == "secret-m7a-tok"
    assert env["M7A_CDP_URL"] == "http://127.0.0.1:9222"
    assert env["CGM_BROWSER_CDP_URL"] == "http://127.0.0.1:9222"
    assert env["M7A_DATA_DIR"] == str(game_dir / "userdata")
    assert env["M7A_PROFILE_ROOT"] == str(profiles_dir / "m7a")
    assert env["MARCH7TH_CLOUD_GAME_ENABLE"] == "true"
    assert env["MARCH7TH_DOCKER_STARTED"] == "true"
    assert env["M7A_USE_PAID_TIME"] == "true"

    # Verify M7A_DRIVER_PATH and ALL_PROXY -> NO_PROXY loopback guard
    fake_driver = tmp_path / "chromedriver"
    fake_driver.write_text("#!/bin/sh\n", encoding="utf-8")
    with mock.patch.dict("os.environ", {"M7A_DRIVER_PATH": str(fake_driver), "ALL_PROXY": "socks5://10.0.0.1:1080"}, clear=False):
        env_proxy = adapter.build_launch_env(
            instance=inst,
            game_dir=game_dir,
            repo_dir=repo_dir,
            settings=settings,
            browser_cdp_url="http://127.0.0.1:9222",
            browser_login_cdp_url="http://127.0.0.1:9223",
            browser_profiles_dir=profiles_dir,
        )
    assert env_proxy["M7A_DRIVER_PATH"] == str(fake_driver)
    assert env_proxy["MARCH7TH_DRIVER_PATH"] == str(fake_driver)
    assert env_proxy["M7A_LOGIN_CDP_URL"] == "http://127.0.0.1:9223"
    assert "127.0.0.1" in env_proxy["NO_PROXY"] and "localhost" in env_proxy["NO_PROXY"]


@pytest.mark.asyncio
async def test_m7a_execute_queued_task_and_abort():
    adapter = M7aAdapter()
    inst = GameInstanceRecord(game_id="m7a", port=15075, internal_token="tok-1")
    poll_count = {"n": 0}
    stopped = {"called": False}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer tok-1"
        if request.url.path == "/api/task/single":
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
            task_id="t1",
            game_id="m7a",
            kind="single_task",
            account_tag="acc-a",
            payload={"task": "daily", "poll_interval": 0.01},
        )
        res = await adapter.execute_queued_task(
            client=client,
            base_url="http://127.0.0.1:15075",
            instance=inst,
            task=task,
            stop_event=asyncio.Event(),
        )
        assert res["last_exit_code"] == 0
        assert poll_count["n"] == 2

        await adapter.abort_running_task(client=client, base_url="http://127.0.0.1:15075", instance=inst)
        assert stopped["called"] is True
