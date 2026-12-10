"""Tests for real subprocess lifecycle in ProcessManager (start, healthcheck, disk log piping, stop)."""

from __future__ import annotations

import asyncio
import socket
import sys
from pathlib import Path

import pytest

from cloudgame_manager.catalog import GameCatalog
from cloudgame_manager.catalog.base import GameAdapter, GameSpec
from cloudgame_manager.config import ManagerConfig
from cloudgame_manager.models import GameInstanceRecord, ManagerSettings, QueuedTask
from cloudgame_manager.server import ManagerRuntime


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _DummyGameAdapter(GameAdapter):
    spec = GameSpec(
        id="dummy",
        name="Dummy Game",
        game_name="Dummy",
        description="Test adapter launching a real tiny HTTP server subprocess",
        default_repo_url="",
        default_port=17000,
    )

    def build_install_commands(self, *, repo_dir, venv_python, use_uv, pypi_index_url=""):
        return []

    def build_launch_command(self, *, instance, game_dir, repo_dir, venv_python):
        return [sys.executable, str(repo_dir / "tiny_server.py"), str(instance.port)]

    def build_launch_env(self, *, instance, game_dir, repo_dir, settings, browser_cdp_url, browser_profiles_dir):
        return {"PYTHONUNBUFFERED": "1", "DUMMY_TOKEN": instance.internal_token}

    async def execute_queued_task(self, *, client, base_url, instance, task, stop_event):
        return {"ok": True}

    async def abort_running_task(self, *, client, base_url, instance):
        return None


@pytest.mark.asyncio
async def test_process_manager_real_subprocess_lifecycle(tmp_path: Path):
    repo_dir = tmp_path / "dummy_repo"
    repo_dir.mkdir()
    (repo_dir / "tiny_server.py").write_text(
        """
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

port = int(sys.argv[1])

class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"success":true}')

print("dummy-server-booting", flush=True)
HTTPServer(("127.0.0.1", port), H).serve_forever()
""".strip()
        + "\n",
        encoding="utf-8",
    )

    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data")
    runtime = ManagerRuntime(cfg, catalog=GameCatalog([_DummyGameAdapter()]))
    # Create venv symlink pointing to current python so resolve_venv_python finds it cleanly
    venv_bin = cfg.game_dir("dummy") / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").symlink_to(Path(sys.executable))

    port = _free_port()
    runtime.instance_store.upsert(
        GameInstanceRecord(
            game_id="dummy",
            installed=True,
            install_mode="local",
            local_source_path=str(repo_dir),
            port=port,
            internal_token="dummy-secret-tok",
        )
    )

    try:
        st = await runtime.process_manager.start("dummy", wait_healthy_sec=10.0)
        assert st["running"] is True
        assert st["healthy"] is True
        assert st["pid"] is not None

        # Wait briefly for stdout pipe to flush into disk log
        await asyncio.sleep(0.15)
        proc_log = cfg.game_dir("dummy") / "logs" / "process.log"
        assert proc_log.is_file()
        assert "dummy-server-booting" in proc_log.read_text(encoding="utf-8")

        stopped = await runtime.process_manager.stop("dummy")
        assert stopped["running"] is False
        assert stopped["state"] == "stopped"
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_process_manager_health_timeout_raises_and_auto_restart_caps_at_5(tmp_path: Path):
    from cloudgame_manager.process_manager import ProcessManagerError

    repo_dir = tmp_path / "bad_repo"
    repo_dir.mkdir()
    # Process stays alive without listening on HTTP -> triggers health check timeout
    (repo_dir / "tiny_server.py").write_text("import time; time.sleep(30)\n", encoding="utf-8")

    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data")
    runtime = ManagerRuntime(cfg, catalog=GameCatalog([_DummyGameAdapter()]))
    venv_bin = cfg.game_dir("dummy") / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").symlink_to(Path(sys.executable))

    runtime.instance_store.upsert(
        GameInstanceRecord(
            game_id="dummy",
            installed=True,
            install_mode="local",
            local_source_path=str(repo_dir),
            port=_free_port(),
            auto_restart=True,
            internal_token="tok",
        )
    )
    try:
        with pytest.raises(ProcessManagerError, match="未通过健康检查"):
            await runtime.process_manager.start("dummy", wait_healthy_sec=0.6)
        assert runtime.process_manager.is_running("dummy") is False

        # Now replace with an immediate-crash script and verify auto-restart caps at 5 attempts
        (repo_dir / "tiny_server.py").write_text("import sys; sys.exit(2)\n", encoding="utf-8")
        with pytest.raises(ProcessManagerError, match="提前退出"):
            await runtime.process_manager.start("dummy", wait_healthy_sec=2.0)

        for _ in range(8):
            await runtime.process_manager._check_auto_restart_tick()
        assert runtime.process_manager._restart_attempts["dummy"] == 5
        assert "dummy" in runtime.process_manager._restart_cap_warned
    finally:
        await runtime.shutdown()
