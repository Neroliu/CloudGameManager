"""End-to-end tests for Installer, HTTP Server auth, Proxy (JSON/binary/SSE/WebUI), and TaskQueue."""

from __future__ import annotations

import asyncio
import json
import socket
import stat
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from cloudgame_manager.config import ManagerConfig
from cloudgame_manager.models import GameInstanceRecord
from cloudgame_manager.server import ManagerRuntime, create_app


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _MockOkwwBackend:
    """In-process mock HTTP server mimicking OK-WW Headless API."""

    def __init__(self, expected_token: str):
        self.expected_token = expected_token
        self.port = _find_free_port()
        self.running_task = False
        self.task_history: list[dict] = []
        self.stop_called = False
        self.last_auth_seen = ""
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        backend = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _check_auth(self) -> bool:
                auth = self.headers.get("Authorization", "")
                backend.last_auth_seen = auth
                return auth == f"Bearer {backend.expected_token}"

            def _send_json(self, code: int, payload: dict):
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/":
                    html = b"<!doctype html><html><head><title>OKWW</title></head><body><script>fetch('/api/health')</script></body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                    return
                if self.path == "/api/health":
                    self._send_json(200, {"success": True, "message": "healthy", "data": {"status": "ok"}})
                    return
                if not self._check_auth():
                    self._send_json(401, {"success": False, "message": "bad child token"})
                    return
                if self.path == "/api/backend/screenshot":
                    jpeg = b"\xff\xd8\xff\xe0MOCKJPEGDATA\xff\xd9"
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(jpeg)))
                    self.end_headers()
                    self.wfile.write(jpeg)
                    return
                if self.path == "/api/backend/logs/stream":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(b'data: {"message":"hello-sse"}\n\n')
                    self.wfile.flush()
                    return
                if self.path == "/api/task/status":
                    self._send_json(
                        200,
                        {
                            "success": True,
                            "data": {"running": backend.running_task, "last_exit_code": 0},
                        },
                    )
                    return
                self._send_json(404, {"success": False, "message": "not found"})

            def do_POST(self):
                if not self._check_auth():
                    self._send_json(401, {"success": False, "message": "bad child token"})
                    return
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                body = json.loads(raw.decode("utf-8"))
                if self.path in ("/api/task/run", "/api/task/single"):
                    backend.running_task = True
                    backend.task_history.append(body)

                    def finish_soon():
                        time.sleep(0.15)
                        backend.running_task = False

                    threading.Thread(target=finish_soon, daemon=True).start()
                    self._send_json(200, {"success": True, "message": "started", "data": {"started": True}})
                    return
                if self.path == "/api/task/stop":
                    backend.stop_called = True
                    backend.running_task = False
                    self._send_json(200, {"success": True, "message": "stopped", "data": {}})
                    return
                self._send_json(404, {"success": False, "message": "not found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()


def _make_fake_browser_script(tmp_path: Path) -> Path:
    script = tmp_path / "fake_chromium.sh"
    script.write_text(
        f"#!/bin/sh\nexec {sys.executable} -c \"import time; time.sleep(60)\"\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


@pytest.mark.asyncio
async def test_installer_local_mode_and_uninstall(tmp_path: Path):
    fake_repo = tmp_path / "fake_okww_repo"
    (fake_repo / "plugins" / "headless_cloud").mkdir(parents=True)
    (fake_repo / "plugins" / "headless_cloud" / "requirements.txt").write_text("", encoding="utf-8")
    (fake_repo / "main_headless.py").write_text("print('ok')\n", encoding="utf-8")

    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data")
    runtime = ManagerRuntime(cfg)
    try:
        job = runtime.installer.start_install(
            "okww",
            install_mode="local",
            local_source_path=str(fake_repo),
            skip_deps=True,
            port=16074,
        )
        done = await runtime.installer.wait_for_job(job.job_id)
        assert done.status == "succeeded"
        assert Path(done.log_file).is_file()
        assert (cfg.game_dir("okww") / "configs" / "devices.json").is_file()
        rec = runtime.instance_store.get("okww")
        assert rec is not None
        assert rec.port == 16074
        assert rec.install_mode == "local"

        un_job = runtime.installer.start_uninstall("okww", keep_data=True)
        un_done = await runtime.installer.wait_for_job(un_job.job_id)
        assert un_done.status == "succeeded"
        assert runtime.instance_store.get("okww") is None
        # Config preserved when keep_data=True
        assert (cfg.game_dir("okww") / "configs" / "devices.json").is_file()
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_server_auth_proxy_and_queue_end_to_end(tmp_path: Path):
    child_token = "child-internal-secret-999"
    manager_token = "manager-master-secret-777"
    mock_okww = _MockOkwwBackend(expected_token=child_token)
    mock_okww.start()

    fake_browser = _make_fake_browser_script(tmp_path)
    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        access_token=manager_token,
        browser_path=str(fake_browser),
        browser_cdp_port=19333,
    )

    async def fake_probe(_cdp_url: str):
        return {"Browser": "FakeChrome/130.0"}

    runtime = ManagerRuntime(cfg, cdp_probe=fake_probe)
    # Register installed okww pointing to our mock backend
    runtime.instance_store.upsert(
        GameInstanceRecord(
            game_id="okww",
            installed=True,
            install_mode="local",
            local_source_path=str(tmp_path),
            port=mock_okww.port,
            internal_token=child_token,
            browser_mode="cdp",
        )
    )
    # Mark okww as running in process_manager using a dummy healthy state
    runtime.process_manager.is_running = lambda gid: gid == "okww"  # type: ignore[method-assign]

    async def _ensure_running(gid: str, *, allow_wake: bool = True):
        rec = runtime.instance_store.get(gid)
        assert rec is not None
        return rec

    runtime.process_manager.ensure_running = _ensure_running  # type: ignore[method-assign]

    app = create_app(runtime)
    await runtime.startup()
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Unauthenticated /api/health passes; protected endpoint returns 401
            r_health = await client.get("/api/health")
            assert r_health.status_code == 200
            r_unauth = await client.get("/api/gateway/games")
            assert r_unauth.status_code == 401

            headers = {"Authorization": f"Bearer {manager_token}"}

            # 2. Gateway discovery
            r_gw = await client.get("/api/gateway/games", headers=headers)
            assert r_gw.status_code == 200
            gw_data = r_gw.json()["data"]
            assert gw_data["games"][0]["game_id"] == "okww"
            assert gw_data["games"][0]["proxy_prefix"] == "/api/games/okww"

            # 3. Transparent JSON + binary + SSE proxy with token swap
            r_shot = await client.get("/api/games/okww/api/backend/screenshot", headers=headers)
            assert r_shot.status_code == 200
            assert r_shot.headers["content-type"].startswith("image/jpeg")
            assert r_shot.content == b"\xff\xd8\xff\xe0MOCKJPEGDATA\xff\xd9"
            # Child received its own internal token, NEVER manager_token
            assert mock_okww.last_auth_seen == f"Bearer {child_token}"

            r_sse = await client.get("/api/games/okww/api/backend/logs/stream", headers=headers)
            assert r_sse.status_code == 200
            assert "hello-sse" in r_sse.text

            # 4. Native WebUI reverse proxy injects shim
            r_ui = await client.get(f"/ui/okww/?token={manager_token}")
            assert r_ui.status_code == 200
            assert 'data-cgm-shim="1"' in r_ui.text
            assert "/api/games/" in r_ui.text

            # 5. Serialized task queue runs task with BrowserHub lease & persists history
            r_enq = await client.post(
                "/api/queue/tasks",
                headers=headers,
                json={
                    "game_id": "okww",
                    "kind": "run_tasks",
                    "account_tag": "acc1",
                    "payload": {"tasks": ["DailyTask"], "poll_interval": 0.05},
                    "source": "cloudgameuid",
                },
            )
            assert r_enq.status_code == 202
            task_id = r_enq.json()["data"]["task"]["task_id"]

            # Wait for queue worker to finish task
            for _ in range(40):
                st = (await client.get(f"/api/queue/tasks/{task_id}", headers=headers)).json()["data"]
                if st["status"] == "completed":
                    break
                await asyncio.sleep(0.05)
            assert st["status"] == "completed"
            assert len(mock_okww.task_history) == 1
            assert mock_okww.task_history[0]["account_tag"] == "acc1"
            assert runtime.browser_hub.get_active_lease() is None

            # 6. Login session holds browser lease until /complete is called
            r_login = await client.post(
                "/api/queue/tasks",
                headers=headers,
                json={"game_id": "okww", "kind": "login_session", "account_tag": "acc2", "timeout_sec": 30},
            )
            login_tid = r_login.json()["data"]["task"]["task_id"]
            for _ in range(30):
                cur = (await client.get(f"/api/queue/tasks/{login_tid}", headers=headers)).json()["data"]
                if cur["status"] == "running":
                    break
                await asyncio.sleep(0.05)
            assert cur["status"] == "running"
            assert runtime.browser_hub.get_active_lease() is not None
            assert runtime.browser_hub.get_active_lease().account_tag == "acc2"

            r_done = await client.post(f"/api/queue/tasks/{login_tid}/complete", headers=headers, json={"ok": True})
            assert r_done.status_code == 200
            for _ in range(30):
                cur = (await client.get(f"/api/queue/tasks/{login_tid}", headers=headers)).json()["data"]
                if cur["status"] == "completed":
                    break
                await asyncio.sleep(0.05)
            assert cur["status"] == "completed"
            assert runtime.browser_hub.get_active_lease() is None
    finally:
        await runtime.shutdown()
        mock_okww.stop()
