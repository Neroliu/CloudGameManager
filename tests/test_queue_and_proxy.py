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
        self.cloudgame_stop_called = False
        self.last_auth_seen = ""
        self.last_mcp_body: bytes = b""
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
                    html = (
                        b'<!doctype html><html><head><title>OKWW</title>'
                        b'<script src="/assets/app.js"></script></head>'
                        b'<body><a href="/openapi.json">OpenAPI</a><script>fetch("/api/health")</script></body></html>'
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                    return
                if self.path == "/assets/app.js":
                    js = b"console.log('okww-asset');"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/javascript")
                    self.send_header("Content-Length", str(len(js)))
                    self.end_headers()
                    self.wfile.write(js)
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
                if self.path == "/api/cloudgame/stop":
                    backend.cloudgame_stop_called = True
                    self._send_json(200, {"success": True, "message": "detached", "data": {}})
                    return
                if self.path == "/mcp":
                    backend.last_mcp_body = raw
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(b'data: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n\n')
                    self.wfile.flush()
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

            # 3b. POST SSE (Streamable HTTP MCP) preserves POST method & body
            r_mcp = await client.post(
                "/api/games/okww/mcp",
                headers={**headers, "Accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert r_mcp.status_code == 200
            assert "text/event-stream" in r_mcp.headers["content-type"]
            assert '"jsonrpc":"2.0"' in r_mcp.text
            assert b'"ping"' in mock_okww.last_mcp_body

            # 4. Native WebUI 307 redirect, shim rewrite, and scoped HttpOnly cookie for sub-assets
            r_ui_redir = await client.get(f"/ui/okww?token={manager_token}", follow_redirects=False)
            assert r_ui_redir.status_code == 307
            assert r_ui_redir.headers["location"] == f"/ui/okww/?token={manager_token}"

            r_ui = await client.get(f"/ui/okww/?token={manager_token}")
            assert r_ui.status_code == 200
            assert 'data-cgm-shim="1"' in r_ui.text
            assert "window.__CGM_PROXIED__ = true" in r_ui.text
            assert 'href="/api/games/okww/openapi.json"' in r_ui.text
            assert 'src="/ui/okww/assets/app.js"' in r_ui.text
            assert "searchParams.set('token', tok)" in r_ui.text
            assert "isGatewayUrl(rewritten)" in r_ui.text
            assert "window.WebSocket" in r_ui.text
            assert "cgm_ui_auth=" in r_ui.headers.get("set-cookie", "")

            # Subsequent asset fetch authenticates via scoped HttpOnly cookie without ?token=
            r_asset = await client.get("/ui/okww/assets/app.js")
            assert r_asset.status_code == 200
            assert b"okww-asset" in r_asset.content

            # 4b. Invalid int query params return 400 (not 500) and invalid port config returns 400
            r_bad_q = await client.get("/api/logs/manager?limit=notanint", headers=headers)
            assert r_bad_q.status_code == 400
            r_bad_port = await client.put("/api/manager/games/okww/config", headers=headers, json={"port": 5070})
            assert r_bad_port.status_code == 400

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
            assert runtime.browser_hub.get_active_lease(pool="login") is not None
            assert runtime.browser_hub.get_active_lease(pool="login").account_tag == "acc2"

            r_done = await client.post(f"/api/queue/tasks/{login_tid}/complete", headers=headers, json={"ok": True})
            assert r_done.status_code == 200
            for _ in range(30):
                cur = (await client.get(f"/api/queue/tasks/{login_tid}", headers=headers)).json()["data"]
                if cur["status"] == "completed":
                    break
                await asyncio.sleep(0.05)
            assert cur["status"] == "completed"
            assert runtime.browser_hub.get_active_lease(pool="login") is None
            assert mock_okww.cloudgame_stop_called is True
    finally:
        await runtime.shutdown()
        mock_okww.stop()


@pytest.mark.asyncio
async def test_okww_adapter_env_hardening_and_resilient_polling(tmp_path: Path):
    from unittest.mock import patch

    from cloudgame_manager.catalog.okww import OkwwAdapter
    from cloudgame_manager.models import ManagerSettings, QueuedTask

    adapter = OkwwAdapter()
    game_dir = tmp_path / "games" / "okww"
    repo_dir = game_dir / "repo"
    profiles_dir = tmp_path / "profiles"
    inst = GameInstanceRecord(
        game_id="okww",
        port=15074,
        internal_token="real-secret",
        browser_mode="cdp",
        extra_env={"OKWW_ACCESS_TOKEN": "forged", "OKWW_CUSTOM": "yes"},
    )
    cmd = adapter.build_launch_command(
        instance=inst,
        game_dir=game_dir,
        repo_dir=repo_dir,
        venv_python=game_dir / "venv" / "bin" / "python",
    )
    assert "--settings-path" in cmd
    assert str(game_dir / "configs" / "headless_cloud.json") in cmd

    settings = ManagerSettings(browser_path="", http_proxy="http://127.0.0.1:7890")
    with patch.dict(
        "os.environ",
        {"OKWW_ISOLATE_TASK_WORKER": "true", "CGM_BROWSER_PATH": "/usr/local/bin/chromium-container"},
        clear=False,
    ):
        env_cdp = adapter.build_launch_env(
            instance=inst,
            game_dir=game_dir,
            repo_dir=repo_dir,
            settings=settings,
            browser_cdp_url="http://127.0.0.1:9222",
            browser_profiles_dir=profiles_dir,
        )
    assert env_cdp["OKWW_ACCESS_TOKEN"] == "real-secret"
    assert env_cdp["OKWW_ISOLATE_TASK_WORKER"] == "false"
    assert env_cdp["OKWW_BROWSER_PATH"] == "/usr/local/bin/chromium-container"
    assert "127.0.0.1" in env_cdp["NO_PROXY"] and "localhost" in env_cdp["no_proxy"]

    inst.browser_mode = "exclusive"
    env_excl = adapter.build_launch_env(
        instance=inst,
        game_dir=game_dir,
        repo_dir=repo_dir,
        settings=settings,
        browser_cdp_url="http://127.0.0.1:9222",
        browser_profiles_dir=profiles_dir,
    )
    assert env_excl["OKWW_CDP_URL"] == ""
    assert env_excl["CGM_BROWSER_CDP_URL"] == ""

    # Resilient polling: survives transient 500 error and succeeds once status recovers
    polls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/task/run":
            return httpx.Response(200, json={"success": True, "data": {"run_id": "run-42", "running": True}})
        if request.url.path == "/api/task/status":
            polls["n"] += 1
            if polls["n"] == 1:
                return httpx.Response(500, text="temporary glitch")
            return httpx.Response(
                200,
                json={"success": True, "data": {"running": False, "run_id": "run-42", "last_exit_code": 0}},
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res = await adapter.execute_queued_task(
            client=client,
            base_url="http://127.0.0.1:15074",
            instance=inst,
            task=QueuedTask(task_id="t1", game_id="okww", kind="run_tasks", payload={"poll_interval": 0.01}),
            stop_event=asyncio.Event(),
        )
    assert res["last_exit_code"] == 0
    assert polls["n"] == 2

    # Custom task detects HTTP 200 with success=False
    def custom_fail_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": False, "message": "upstream logical error"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(custom_fail_handler)) as client:
        with pytest.raises(RuntimeError, match="upstream logical error"):
            await adapter.execute_queued_task(
                client=client,
                base_url="http://127.0.0.1:15074",
                instance=inst,
                task=QueuedTask(task_id="t2", game_id="okww", kind="custom", payload={"path": "/api/test"}),
                stop_event=asyncio.Event(),
            )


def test_websocket_proxy_forwards_with_token_swap(tmp_path: Path):
    import websockets.sync.server as ws_sync_server
    from starlette.testclient import TestClient

    ws_port = _find_free_port()
    seen_headers: list[str] = []

    def echo_handler(ws):
        seen_headers.append(ws.request.headers.get("Authorization", ""))
        for msg in ws:
            ws.send(f"echo:{msg}")

    server = ws_sync_server.serve(echo_handler, "127.0.0.1", ws_port)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()

    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data", access_token="mgr-ws-secret")
    runtime = ManagerRuntime(cfg)
    runtime.instance_store.upsert(
        GameInstanceRecord(
            game_id="bgi",
            installed=True,
            install_mode="local",
            local_source_path=str(tmp_path),
            port=ws_port,
            internal_token="child-ws-secret",
        )
    )
    runtime.process_manager.is_running = lambda gid: gid == "bgi"  # type: ignore[method-assign]
    app = create_app(runtime)
    try:
        with TestClient(app) as tc:
            with tc.websocket_connect("/api/games/bgi/ws/v1/logs?token=mgr-ws-secret") as ws:
                ws.send_text("hello-ws")
                assert ws.receive_text() == "echo:hello-ws"
        assert seen_headers == ["Bearer child-ws-secret"]
    finally:
        server.shutdown()
        th.join(timeout=3.0)


@pytest.mark.asyncio
async def test_queue_task_config_overrides_apply_and_restore_both_schemas(tmp_path: Path):
    """Verify atomic snapshot -> PUT apply -> guaranteed finally restore across fields[] and config{} schemas."""
    from urllib.parse import unquote

    # Shared fake HTTP backend supporting both `fields[]` schema (okww) and `{config: {...}}` schema (bgi)
    class _ConfigAwareBackend:
        def __init__(self, expected_token: str, schema_mode: str = "fields"):
            self.expected_token = expected_token
            self.schema_mode = schema_mode
            self.port = _find_free_port()
            self.configs: dict[str, dict] = {
                "DailyTask": {"stamina": 180, "claim_mail": True, "api_secret": "***"},
                "auto_domain": {"domainName": "Cecilia", "resinMode": 1, "secretKey": "***"},
                "SecondTask": {"count": 3},
            }
            self.config_at_run_time: dict[str, dict] = {}
            self.last_run_body: dict = {}
            self.put_log: list[tuple[str, dict]] = []
            self.mode = "succeed"  # "succeed" | "fail" | "hang" | "reject_second_put"
            self.running_task = False
            self.stop_called = False
            self._server: ThreadingHTTPServer | None = None
            self._thread: threading.Thread | None = None

        def start(self) -> None:
            be = self

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, fmt, *args):
                    pass

                def _send_json(self, code: int, payload: dict):
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def _check_auth(self) -> bool:
                    return self.headers.get("Authorization", "") == f"Bearer {be.expected_token}"

                def do_GET(self):
                    if not self._check_auth():
                        self._send_json(401, {"success": False, "message": "unauth"})
                        return
                    if self.path.startswith("/api/tasks/") and self.path.endswith("/config"):
                        tid = unquote(self.path[len("/api/tasks/") : -len("/config")])
                        cur = dict(be.configs.get(tid, {}))
                        if be.schema_mode == "fields":
                            data = {
                                "task_id": tid,
                                "fields": [{"key": k, "value": v} for k, v in cur.items()],
                            }
                        else:
                            data = {"task_id": tid, "section": tid, "config": cur}
                        self._send_json(200, {"success": True, "data": data})
                        return
                    if self.path == "/api/task/status":
                        if be.mode == "hang" and be.running_task:
                            self._send_json(200, {"success": True, "data": {"running": True}})
                            return
                        if be.mode == "fail" and not be.running_task:
                            self._send_json(
                                200,
                                {"success": True, "data": {"running": False, "last_exit_code": 1, "last_error": "boom"}},
                            )
                            return
                        self._send_json(
                            200,
                            {"success": True, "data": {"running": be.running_task, "last_exit_code": 0}},
                        )
                        return
                    self._send_json(404, {"success": False, "message": "not found"})

                def do_PUT(self):
                    if not self._check_auth():
                        self._send_json(401, {"success": False, "message": "unauth"})
                        return
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                    if self.path.startswith("/api/tasks/") and self.path.endswith("/config"):
                        tid = unquote(self.path[len("/api/tasks/") : -len("/config")])
                        if be.mode == "reject_second_put" and tid == "SecondTask":
                            self._send_json(400, {"success": False, "message": "invalid SecondTask patch"})
                            return
                        be.put_log.append((tid, dict(body)))
                        be.configs.setdefault(tid, {}).update(body)
                        self._send_json(200, {"success": True, "data": {"config": be.configs[tid]}})
                        return
                    self._send_json(404, {"success": False, "message": "not found"})

                def do_POST(self):
                    if not self._check_auth():
                        self._send_json(401, {"success": False, "message": "unauth"})
                        return
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                    if self.path in ("/api/task/run", "/api/task/single"):
                        be.last_run_body = body
                        be.config_at_run_time = {k: dict(v) for k, v in be.configs.items()}
                        be.running_task = True
                        if be.mode in ("succeed", "fail"):
                            def finish_soon():
                                time.sleep(0.05)
                                be.running_task = False

                            threading.Thread(target=finish_soon, daemon=True).start()
                        self._send_json(200, {"success": True, "data": {"started": True}})
                        return
                    if self.path == "/api/task/stop":
                        be.stop_called = True
                        be.running_task = False
                        self._send_json(200, {"success": True, "message": "stopped"})
                        return
                    self._send_json(404, {"success": False, "message": "not found"})

            self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
            self._thread.start()

        def stop(self) -> None:
            if self._server:
                self._server.shutdown()
                self._server.server_close()

    okww_be = _ConfigAwareBackend("tok-okww", schema_mode="fields")
    bgi_be = _ConfigAwareBackend("tok-bgi", schema_mode="config")
    okww_be.start()
    bgi_be.start()

    fake_browser = _make_fake_browser_script(tmp_path)
    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data", browser_path=str(fake_browser), browser_cdp_port=19445)

    async def fake_probe(_cdp_url: str):
        return {"Browser": "FakeChrome/130.0"}

    runtime = ManagerRuntime(cfg, cdp_probe=fake_probe)
    runtime.instance_store.upsert(
        GameInstanceRecord(game_id="okww", installed=True, port=okww_be.port, internal_token="tok-okww")
    )
    runtime.instance_store.upsert(
        GameInstanceRecord(game_id="bgi", installed=True, port=bgi_be.port, internal_token="tok-bgi")
    )
    runtime.process_manager.is_running = lambda gid: gid in ("okww", "bgi")  # type: ignore[method-assign]

    async def _ensure_running(gid: str, *, allow_wake: bool = True):
        rec = runtime.instance_store.get(gid)
        assert rec is not None
        return rec

    runtime.process_manager.ensure_running = _ensure_running  # type: ignore[method-assign]
    await runtime.startup()

    async def wait_done(task_id: str) -> dict:
        for _ in range(80):
            st = runtime.queue_manager.get_task(task_id)
            if st and st["status"] in ("completed", "failed", "timeout", "cancelled"):
                return st
            await asyncio.sleep(0.05)
        raise AssertionError(f"task {task_id} did not finish")

    try:
        # 1. fields[] schema (okww): override applied during run, stripped from /api/task/run body, restored after
        r1 = runtime.queue_manager.submit_task(
            game_id="okww",
            kind="run_tasks",
            account_tag="u1",
            payload={
                "tasks": ["DailyTask"],
                "poll_interval": 0.02,
                "task_config_overrides": {"DailyTask": {"stamina": 240, "claim_mail": False}},
            },
        )
        st1 = await wait_done(r1["task"]["task_id"])
        assert st1["status"] == "completed", st1
        assert "task_config_overrides" not in okww_be.last_run_body
        assert okww_be.config_at_run_time["DailyTask"]["stamina"] == 240
        assert okww_be.config_at_run_time["DailyTask"]["claim_mail"] is False
        # Restored to baseline, and masked secret was never touched
        assert okww_be.configs["DailyTask"] == {"stamina": 180, "claim_mail": True, "api_secret": "***"}

        # 2. {config: {...}} schema (bgi) + task FAILURE: baseline STILL restored
        bgi_be.mode = "fail"
        r2 = runtime.queue_manager.submit_task(
            game_id="bgi",
            kind="single_task",
            account_tag="u2",
            payload={
                "task": "auto_domain",
                "poll_interval": 0.02,
                "task_config_overrides": {"auto_domain": {"domainName": "Midsummer", "resinMode": 2}},
            },
        )
        st2 = await wait_done(r2["task"]["task_id"])
        assert st2["status"] == "failed"
        assert bgi_be.config_at_run_time["auto_domain"]["domainName"] == "Midsummer"
        assert bgi_be.configs["auto_domain"] == {"domainName": "Cecilia", "resinMode": 1, "secretKey": "***"}

        # 3. Task CANCELLATION while running: abort runs first, then baseline restored cleanly
        okww_be.mode = "hang"
        okww_be.stop_called = False
        r3 = runtime.queue_manager.submit_task(
            game_id="okww",
            kind="run_tasks",
            account_tag="u3",
            payload={
                "tasks": ["DailyTask"],
                "poll_interval": 0.02,
                "task_config_overrides": {"DailyTask": {"stamina": 99}},
            },
        )
        tid3 = r3["task"]["task_id"]
        for _ in range(40):
            if okww_be.running_task:
                break
            await asyncio.sleep(0.02)
        assert okww_be.configs["DailyTask"]["stamina"] == 99
        await runtime.queue_manager.cancel_task(tid3, reason="test cancel")
        st3 = await wait_done(tid3)
        assert st3["status"] == "cancelled"
        assert okww_be.stop_called is True
        assert okww_be.configs["DailyTask"]["stamina"] == 180

        # 4. Partial PUT failure on second task still restores the already-modified first task
        okww_be.mode = "reject_second_put"
        r4 = runtime.queue_manager.submit_task(
            game_id="okww",
            kind="run_tasks",
            account_tag="u4",
            payload={
                "tasks": ["DailyTask"],
                "poll_interval": 0.02,
                "task_config_overrides": {
                    "DailyTask": {"stamina": 77},
                    "SecondTask": {"count": 999},
                },
            },
        )
        st4 = await wait_done(r4["task"]["task_id"])
        assert st4["status"] == "failed"
        assert "invalid SecondTask patch" in st4["error"]
        assert okww_be.configs["DailyTask"]["stamina"] == 180
    finally:
        await runtime.shutdown()
        okww_be.stop()
        bgi_be.stop()


@pytest.mark.asyncio
async def test_dual_queues_concurrency_login_serialization_profile_deferral_and_http_api(tmp_path: Path):
    """Verify:
    1) Task queue (:9222) and Login queue (:9223) execute concurrently for different accounts;
    2) Two concurrent login_sessions serialize on the login queue;
    3) Same-(game_id, account_tag) login waits cleanly until the running task releases that profile;
    4) release_browser sends {"purpose": "login"};
    5) Dual browser/queue HTTP API + login_browser_cdp_port collision validation.
    """
    from cloudgame_manager.catalog import GameCatalog
    from cloudgame_manager.models import ManagerSettings

    # Verify all 5 adapters inject <PREFIX>_LOGIN_CDP_URL & CGM_LOGIN_BROWSER_CDP_URL
    catalog = GameCatalog()
    expected_prefixes = {
        "okww": "OKWW_LOGIN_CDP_URL",
        "m7a": "M7A_LOGIN_CDP_URL",
        "okef": "OKEF_LOGIN_CDP_URL",
        "oknte": "OKNTE_LOGIN_CDP_URL",
        "bgi": "BGI_LOGIN_CDP_URL",
    }
    for gid, env_key in expected_prefixes.items():
        adapter = catalog.get(gid)
        assert adapter is not None, gid
        inst_cdp = GameInstanceRecord(game_id=gid, port=15074, internal_token="tok-dual", browser_mode="cdp")
        env_cdp = adapter.build_launch_env(
            instance=inst_cdp,
            game_dir=tmp_path / "g",
            repo_dir=tmp_path / "r",
            settings=ManagerSettings(),
            browser_cdp_url="http://127.0.0.1:9222",
            browser_login_cdp_url="http://127.0.0.1:9223",
            browser_profiles_dir=tmp_path / "p",
        )
        assert env_cdp[env_key] == "http://127.0.0.1:9223", f"{gid} cdp {env_key}"
        assert env_cdp["CGM_LOGIN_BROWSER_CDP_URL"] == "http://127.0.0.1:9223", f"{gid} cdp CGM_LOGIN_BROWSER_CDP_URL"
        inst_excl = GameInstanceRecord(game_id=gid, port=15074, internal_token="tok-dual", browser_mode="exclusive")
        env_excl = adapter.build_launch_env(
            instance=inst_excl,
            game_dir=tmp_path / "g",
            repo_dir=tmp_path / "r",
            settings=ManagerSettings(),
            browser_cdp_url="http://127.0.0.1:9222",
            browser_login_cdp_url="http://127.0.0.1:9223",
            browser_profiles_dir=tmp_path / "p",
        )
        assert env_excl[env_key] == "", f"{gid} exclusive {env_key}"
        assert env_excl["CGM_LOGIN_BROWSER_CDP_URL"] == "", f"{gid} exclusive CGM_LOGIN_BROWSER_CDP_URL"

    # Controllable mock backend tracking /api/cloudgame/stop payloads
    class _DualMockBackend:
        def __init__(self, expected_token: str):
            self.expected_token = expected_token
            self.port = _find_free_port()
            self.running_task = False
            self.stop_purposes: list[str] = []
            self._server: ThreadingHTTPServer | None = None
            self._thread: threading.Thread | None = None

        def start(self) -> None:
            be = self

            class H(BaseHTTPRequestHandler):
                def log_message(self, fmt, *args):
                    pass

                def _send(self, code: int, payload: dict):
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self):
                    if self.path == "/api/task/status":
                        self._send(200, {"success": True, "data": {"running": be.running_task, "last_exit_code": 0}})
                        return
                    self._send(404, {"success": False})

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                    if self.path in ("/api/task/run", "/api/task/single"):
                        be.running_task = True
                        self._send(200, {"success": True, "data": {"running": True}})
                        return
                    if self.path == "/api/task/stop":
                        be.running_task = False
                        self._send(200, {"success": True})
                        return
                    if self.path == "/api/cloudgame/stop":
                        be.stop_purposes.append(str(body.get("purpose", "")))
                        self._send(200, {"success": True})
                        return
                    self._send(404, {"success": False})

            self._server = ThreadingHTTPServer(("127.0.0.1", self.port), H)
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
            self._thread.start()

        def stop(self) -> None:
            if self._server:
                self._server.shutdown()
                self._server.server_close()

    be = _DualMockBackend("tok-dual")
    be.start()
    fake_browser = _make_fake_browser_script(tmp_path)
    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        access_token="mgr-dual-tok",
        browser_path=str(fake_browser),
        browser_cdp_port=19622,
        login_browser_cdp_port=19623,
    )

    async def fake_probe(_cdp_url: str):
        return {"Browser": "FakeChrome/130.0"}

    runtime = ManagerRuntime(cfg, cdp_probe=fake_probe)
    runtime.instance_store.upsert(
        GameInstanceRecord(game_id="okww", installed=True, port=be.port, internal_token="tok-dual")
    )
    runtime.process_manager.is_running = lambda gid: gid == "okww"  # type: ignore[method-assign]

    async def _ensure_running(gid: str, *, allow_wake: bool = True):
        rec = runtime.instance_store.get(gid)
        assert rec is not None
        return rec

    runtime.process_manager.ensure_running = _ensure_running  # type: ignore[method-assign]
    app = create_app(runtime)
    await runtime.startup()

    try:
        headers = {"Authorization": "Bearer mgr-dual-tok"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            # 0. Port collision validation: login_browser_cdp_port cannot equal browser_cdp_port
            r_dup = await client.put(
                "/api/manager/settings",
                headers=headers,
                json={"browser_cdp_port": 19622, "login_browser_cdp_port": 19622},
            )
            assert r_dup.status_code == 400

            # 1. Start a long-running task on accA (task pool :19622)
            r_t = await client.post(
                "/api/queue/tasks",
                headers=headers,
                json={"game_id": "okww", "kind": "run_tasks", "account_tag": "accA", "payload": {"poll_interval": 0.02}},
            )
            assert r_t.status_code == 202
            task_id = r_t.json()["data"]["task"]["task_id"]
            for _ in range(40):
                if (await client.get(f"/api/queue/tasks/{task_id}", headers=headers)).json()["data"]["status"] == "running":
                    break
                await asyncio.sleep(0.02)

            # 2. Submit two login_sessions while accA task is STILL running:
            #    - login1 (accB): must start IMMEDIATELY in parallel on login pool (:19623)!
            #    - login2 (accC): must serialize behind login1 in login_waiting!
            r_l1 = await client.post(
                "/api/queue/tasks",
                headers=headers,
                json={"game_id": "okww", "kind": "login_session", "account_tag": "accB", "timeout_sec": 30},
            )
            r_l2 = await client.post(
                "/api/queue/tasks",
                headers=headers,
                json={"game_id": "okww", "kind": "login_session", "account_tag": "accC", "timeout_sec": 30},
            )
            l1_id = r_l1.json()["data"]["task"]["task_id"]
            l2_id = r_l2.json()["data"]["task"]["task_id"]

            for _ in range(40):
                snap = (await client.get("/api/queue", headers=headers)).json()["data"]
                if snap["login_current"] and snap["login_current"]["status"] == "running":
                    break
                await asyncio.sleep(0.02)

            snap = (await client.get("/api/queue", headers=headers)).json()["data"]
            assert snap["current"]["task_id"] == task_id and snap["current"]["status"] == "running"
            assert snap["login_current"]["task_id"] == l1_id and snap["login_current"]["status"] == "running"
            assert snap["login_waiting_count"] == 1 and snap["login_waiting"][0]["task_id"] == l2_id

            # Browser status exposes both pools running simultaneously on :19622 and :19623
            b_st = (await client.get("/api/browser/status", headers=headers)).json()["data"]
            assert b_st["pools"]["task"]["lease"]["account_tag"] == "accA"
            assert b_st["pools"]["login"]["lease"]["account_tag"] == "accB"

            # 3. Complete login1 -> release_browser sends {"purpose": "login"} and login2 advances!
            await client.post(f"/api/queue/tasks/{l1_id}/complete", headers=headers, json={})
            for _ in range(40):
                snap2 = (await client.get("/api/queue", headers=headers)).json()["data"]
                if snap2["login_current"] and snap2["login_current"]["task_id"] == l2_id and snap2["login_current"]["status"] == "running":
                    break
                await asyncio.sleep(0.02)
            assert snap2["login_current"]["task_id"] == l2_id
            assert "login" in be.stop_purposes

            # Complete login2
            await client.post(f"/api/queue/tasks/{l2_id}/complete", headers=headers, json={})
            for _ in range(40):
                if (await client.get(f"/api/queue/tasks/{l2_id}", headers=headers)).json()["data"]["status"] == "completed":
                    break
                await asyncio.sleep(0.02)

            # 4. Cross-pool same-profile deferral: login_session for accA must WAIT while accA task runs
            r_l_same = await client.post(
                "/api/queue/tasks",
                headers=headers,
                json={"game_id": "okww", "kind": "login_session", "account_tag": "accA", "timeout_sec": 30},
            )
            l_same_id = r_l_same.json()["data"]["task"]["task_id"]
            await asyncio.sleep(0.15)
            snap_wait = (await client.get("/api/queue", headers=headers)).json()["data"]
            assert snap_wait["login_current"] is None
            assert snap_wait["login_waiting_count"] == 1 and snap_wait["login_waiting"][0]["task_id"] == l_same_id

            # Finish accA task -> accA login_session automatically wakes up and runs!
            be.running_task = False
            for _ in range(60):
                cur_l = (await client.get(f"/api/queue/tasks/{l_same_id}", headers=headers)).json()["data"]
                if cur_l["status"] == "running":
                    break
                await asyncio.sleep(0.03)
            assert cur_l["status"] == "running"
            await client.post(f"/api/queue/tasks/{l_same_id}/complete", headers=headers, json={})
            for _ in range(40):
                if (await client.get(f"/api/queue/tasks/{l_same_id}", headers=headers)).json()["data"]["status"] == "completed":
                    break
                await asyncio.sleep(0.02)

            # 5. Browser HTTP API supports pool="login" start/stop
            r_bstart = await client.post("/api/browser/start", headers=headers, json={"pool": "login", "game_id": "okww", "account_tag": "accZ"})
            assert r_bstart.status_code == 200
            assert r_bstart.json()["data"]["pools"]["login"]["running"] is True
            r_bstop = await client.post("/api/browser/stop", headers=headers, json={"pool": "all"})
            assert r_bstop.status_code == 200
            assert r_bstop.json()["data"]["pools"]["task"]["running"] is False
            assert r_bstop.json()["data"]["pools"]["login"]["running"] is False
    finally:
        await runtime.shutdown()
        be.stop()


@pytest.mark.asyncio
async def test_installer_shallow_clone_update_advances_head_and_restarts_running_game(tmp_path: Path):
    """Real local bare-repo test: shallow clone -> push new commit & branch switch -> update advances HEAD & restarts."""
    import subprocess

    from cloudgame_manager.catalog import GameCatalog
    from cloudgame_manager.installer import GameInstaller
    from cloudgame_manager.logging_setup import LogManager
    from cloudgame_manager.storage import InstanceStore, SettingsStore

    bare_repo = tmp_path / "upstream.git"
    work_repo = tmp_path / "work"
    subprocess.run(["git", "init", "--bare", str(bare_repo)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare_repo), str(work_repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work_repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(work_repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(work_repo), "checkout", "-b", "master"], check=True, capture_output=True)

    (work_repo / "marker.py").write_text('VERSION = "v1"\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(work_repo), "add", "marker.py"], check=True)
    subprocess.run(["git", "-C", str(work_repo), "commit", "-m", "v1"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work_repo), "push", "-u", "origin", "master"], check=True, capture_output=True)
    sha1 = subprocess.run(
        ["git", "-C", str(work_repo), "rev-parse", "--short", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()

    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data")
    cfg.ensure_dirs()
    log_mgr = LogManager(cfg)
    settings_store = SettingsStore(cfg)
    instance_store = InstanceStore(cfg)
    catalog = GameCatalog()

    lifecycle_events: list[str] = []
    running_state = {"okww": False}

    async def fake_stop(gid: str):
        lifecycle_events.append(f"stop:{gid}")
        running_state[gid] = False

    async def fake_start(gid: str):
        lifecycle_events.append(f"start:{gid}")
        running_state[gid] = True

    installer = GameInstaller(
        cfg,
        catalog,
        settings_store,
        instance_store,
        log_mgr,
        stop_game_callback=fake_stop,
        is_running_callback=lambda gid: running_state.get(gid, False),
        start_game_callback=fake_start,
    )

    # 1. Initial shallow clone install (git clone --depth 1 --branch master)
    install_job = installer.start_install(
        "okww",
        install_mode="git",
        repo_url=str(bare_repo),
        branch="master",
        skip_deps=True,
    )
    done_install = await installer.wait_for_job(install_job.job_id)
    assert done_install.status == "succeeded", done_install.error
    repo_dir = cfg.game_dir("okww") / "repo"
    assert (repo_dir / "marker.py").read_text(encoding="utf-8").strip() == 'VERSION = "v1"'
    rec = instance_store.get("okww")
    assert rec is not None and rec.commit_sha == sha1

    # 2. Push commit v2 AND simulate stale/broken remote.origin.fetch refspec (like single-branch/old shallow clones)
    (work_repo / "marker.py").write_text('VERSION = "v2"\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(work_repo), "commit", "-am", "v2"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work_repo), "push", "origin", "master"], check=True, capture_output=True)
    sha2 = subprocess.run(
        ["git", "-C", str(work_repo), "rev-parse", "--short", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    assert sha2 != sha1

    # Unset default remote.origin.fetch so plain `git fetch origin master` would leave refs/remotes/origin/master stale!
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "--unset-all", "remote.origin.fetch"],
        check=False,
        capture_output=True,
    )

    running_state["okww"] = True
    lifecycle_events.clear()
    update_job = installer.start_update("okww", skip_deps=True)
    done_update = await installer.wait_for_job(update_job.job_id)
    assert done_update.status == "succeeded", done_update.error

    # Verify HEAD + working tree actually advanced to sha2, logged old->new, and stopped+restarted the running game
    assert (repo_dir / "marker.py").read_text(encoding="utf-8").strip() == 'VERSION = "v2"'
    actual_head = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    assert actual_head == sha2
    rec2 = instance_store.get("okww")
    assert rec2 is not None and rec2.commit_sha == sha2
    assert lifecycle_events == ["stop:okww", "start:okww"]
    job_log_lines = [entry["message"] for entry in log_mgr.recent(installer.job_channel(update_job.job_id), limit=200)]
    assert any(f"{sha1} -> {sha2}" in line for line in job_log_lines), job_log_lines

    # 3. Also test existing-repo path with a newly pushed branch `dev` on the same shallow clone
    subprocess.run(["git", "-C", str(work_repo), "checkout", "-b", "dev"], check=True, capture_output=True)
    (work_repo / "marker.py").write_text('VERSION = "v3-dev"\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(work_repo), "commit", "-am", "v3-dev"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work_repo), "push", "-u", "origin", "dev"], check=True, capture_output=True)
    sha3 = subprocess.run(
        ["git", "-C", str(work_repo), "rev-parse", "--short", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()

    switch_job = installer.start_install(
        "okww",
        install_mode="git",
        repo_url=str(bare_repo),
        branch="dev",
        skip_deps=True,
        reinstall=False,
    )
    done_switch = await installer.wait_for_job(switch_job.job_id)
    assert done_switch.status == "succeeded", done_switch.error
    assert (repo_dir / "marker.py").read_text(encoding="utf-8").strip() == 'VERSION = "v3-dev"'
    rec3 = instance_store.get("okww")
    assert rec3 is not None and rec3.commit_sha == sha3


@pytest.mark.asyncio
async def test_proxy_injects_login_purpose_and_annotates_stale_cdp_error(tmp_path: Path):
    """Proxy injects purpose='login' on POST /api/cloudgame/start when only login lease is active,
    and appends an actionable upgrade hint if a stale backend still fails with ECONNREFUSED on task CDP port.
    """

    class _StartCaptureBackend:
        def __init__(self):
            self.port = _find_free_port()
            self.received_bodies: list[dict] = []
            self.fail_stale_cdp = False
            self._server: ThreadingHTTPServer | None = None
            self._thread: threading.Thread | None = None

        def start(self) -> None:
            be = self

            class H(BaseHTTPRequestHandler):
                def log_message(self, fmt, *args):
                    pass

                def _send(self, code: int, payload: dict):
                    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                    if self.path == "/api/cloudgame/start":
                        be.received_bodies.append(body)
                        if be.fail_stale_cdp:
                            self._send(
                                500,
                                {
                                    "success": False,
                                    "message": "BrowserType.connect_over_cdp: connect ECONNREFUSED 127.0.0.1:19722",
                                },
                            )
                            return
                        self._send(200, {"success": True, "data": {"received": body}})
                        return
                    self._send(404, {"success": False})

            self._server = ThreadingHTTPServer(("127.0.0.1", self.port), H)
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
            self._thread.start()

        def stop(self) -> None:
            if self._server:
                self._server.shutdown()
                self._server.server_close()

    be = _StartCaptureBackend()
    be.start()
    fake_browser = _make_fake_browser_script(tmp_path)
    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        access_token="proxy-tok",
        browser_path=str(fake_browser),
        browser_cdp_port=19722,
        login_browser_cdp_port=19723,
    )

    async def fake_probe(_cdp_url: str):
        return {"Browser": "FakeChrome/130.0"}

    runtime = ManagerRuntime(cfg, cdp_probe=fake_probe)
    runtime.instance_store.upsert(
        GameInstanceRecord(game_id="okww", installed=True, port=be.port, internal_token="tok-proxy")
    )
    runtime.process_manager.is_running = lambda gid: gid == "okww"  # type: ignore[method-assign]
    app = create_app(runtime)

    try:
        headers = {"Authorization": "Bearer proxy-tok"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            # 1. Active login lease ONLY -> omitting purpose defensively injects purpose="login"
            login_lease = await runtime.browser_hub.acquire_lease(
                game_id="okww", account_tag="u1", purpose="login", pool="login"
            )
            r1 = await client.post(
                "/api/games/okww/api/cloudgame/start",
                headers=headers,
                json={"account_tag": "u1"},
            )
            assert r1.status_code == 200
            assert be.received_bodies[-1] == {"account_tag": "u1", "purpose": "login"}

            # 2. Explicit purpose="task" is NOT overwritten
            r2 = await client.post(
                "/api/games/okww/api/cloudgame/start",
                headers=headers,
                json={"account_tag": "u1", "purpose": "task"},
            )
            assert r2.status_code == 200
            assert be.received_bodies[-1] == {"account_tag": "u1", "purpose": "task"}

            # 3. Stale backend hitting :19722 during login lease gets actionable upgrade/restart hint
            be.fail_stale_cdp = True
            r3 = await client.post(
                "/api/games/okww/api/cloudgame/start",
                headers=headers,
                json={"account_tag": "u1", "purpose": "login"},
            )
            assert r3.status_code == 500
            msg3 = r3.json()["message"]
            assert ":19722" in msg3 and ":19723" in msg3 and "更新" in msg3
            be.fail_stale_cdp = False

            # 4. When okww ALSO holds a task lease (or after releasing login lease), body is left untouched
            task_lease = await runtime.browser_hub.acquire_lease(
                game_id="okww", account_tag="u2", purpose="task", pool="task"
            )
            r4 = await client.post(
                "/api/games/okww/api/cloudgame/start",
                headers=headers,
                json={"account_tag": "u2"},
            )
            assert r4.status_code == 200
            assert be.received_bodies[-1] == {"account_tag": "u2"}

            await runtime.browser_hub.release_lease(task_lease.lease_id, pool="task")
            await runtime.browser_hub.release_lease(login_lease.lease_id, pool="login")
    finally:
        await runtime.shutdown()
        be.stop()


@pytest.mark.asyncio
async def test_process_manager_idle_auto_stop_and_native_worker_isolation(tmp_path: Path):
    """Verify idle game backends auto-stop when unbusy and okww/okef/oknte isolate workers in native mode."""
    import time as _time
    from types import SimpleNamespace
    from cloudgame_manager.catalog.okww import OkwwAdapter
    from cloudgame_manager.catalog.okef import OkefAdapter
    from cloudgame_manager.catalog.oknte import OknteAdapter
    from cloudgame_manager.models import ManagerSettings
    from cloudgame_manager.process_manager import _ManagedProc

    # 1. Native mode enables isolated worker subprocesses for okww / okef / oknte (100% OS RAM reclaim),
    #    while browser+cdp keeps ISOLATE_TASK_WORKER=false.
    settings = ManagerSettings(browser_path="/usr/bin/chromium")
    for adapter_cls, gid, prefix in (
        (OkwwAdapter, "okww", "OKWW"),
        (OkefAdapter, "okef", "OKEF"),
        (OknteAdapter, "oknte", "OKNTE"),
    ):
        adapter = adapter_cls()
        inst = GameInstanceRecord(
            game_id=gid,
            port=15074,
            internal_token="tok-123",
            browser_mode="cdp",
            transport_mode="native",
        )
        env_native = adapter.build_launch_env(
            instance=inst,
            game_dir=tmp_path / gid,
            repo_dir=tmp_path / gid / "repo",
            settings=settings,
            browser_cdp_url="http://127.0.0.1:9222",
            browser_profiles_dir=tmp_path / "profiles",
            transport_mode="native",
            native_sidecar_url="http://127.0.0.1:9225",
            native_sidecar_token="sec",
        )
        assert env_native["CGM_TRANSPORT_MODE"] == "native"
        assert env_native[f"{prefix}_ISOLATE_TASK_WORKER"] == "true"

        env_browser = adapter.build_launch_env(
            instance=inst,
            game_dir=tmp_path / gid,
            repo_dir=tmp_path / gid / "repo",
            settings=settings,
            browser_cdp_url="http://127.0.0.1:9222",
            browser_profiles_dir=tmp_path / "profiles",
            transport_mode="browser",
        )
        assert env_browser["CGM_TRANSPORT_MODE"] == "browser"
        assert env_browser[f"{prefix}_ISOLATE_TASK_WORKER"] == "false"

    # 2. ProcessManager idle auto-stop: does not stop while busy, stops once idle >= timeout, and respects settings API.
    cfg = ManagerConfig(
        host="127.0.0.1",
        port=15098,
        access_token="idle-tok",
        data_dir=tmp_path / "data",
        game_idle_timeout_minutes=5,
    )
    runtime = ManagerRuntime(cfg)
    app = create_app(runtime)
    try:
        inst = GameInstanceRecord(game_id="okww", port=15074, installed=True, internal_token="tok")
        runtime.instance_store.upsert(inst)

        # Validate settings API accepts game_idle_timeout_minutes >= 0 and rejects < 0
        headers = {"Authorization": "Bearer idle-tok"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r_bad = await client.put("/api/manager/settings", headers=headers, json={"game_idle_timeout_minutes": -1})
            assert r_bad.status_code == 400
            r_ok = await client.put("/api/manager/settings", headers=headers, json={"game_idle_timeout_minutes": 1})
            assert r_ok.status_code == 200
            assert r_ok.json()["data"]["game_idle_timeout_minutes"] == 1

        stopped_games: list[str] = []

        async def _fake_probe(_inst):
            return True

        async def _fake_stop(gid: str, *, grace_sec: float = 10.0):
            stopped_games.append(gid)
            runtime.process_manager._procs.pop(gid, None)
            return {}

        runtime.process_manager._probe_health = _fake_probe  # type: ignore[method-assign]
        runtime.process_manager.stop = _fake_stop  # type: ignore[method-assign]

        fake_proc = SimpleNamespace(pid=42424, returncode=None)
        mp = _ManagedProc(
            game_id="okww",
            process=fake_proc,  # type: ignore[arg-type]
            started_at=_time.monotonic() - 120.0,
            last_activity_at=_time.monotonic() - 120.0,
            healthy=True,
        )
        runtime.process_manager._procs["okww"] = mp

        # Verify the REAL ManagerRuntime._is_game_busy_for_idle_stop callback (without monkeypatching it!)
        # 1. Active native sidecar lease keeps its owning game busy, while other games stay unbusy.
        from cloudgame_manager.models import NativeLease

        runtime.native_hub._leases["lease-okww"] = NativeLease(
            lease_id="lease-okww",
            game_id="okww",
            account_tag="acc1",
            purpose="task",
            sidecar_url="http://127.0.0.1:9225",
            expires_at="",
        )
        assert runtime._is_game_busy_for_idle_stop("okww") is True
        assert runtime._is_game_busy_for_idle_stop("okef") is False
        await runtime.process_manager._check_auto_restart_tick()
        assert stopped_games == []
        assert "okww" in runtime.process_manager._procs

        # 2. Once native lease is released and idle >= timeout (60s), the REAL busy callback returns False
        #    and ProcessManager automatically stops the game backend to reclaim RAM.
        runtime.native_hub._leases.clear()
        assert runtime._is_game_busy_for_idle_stop("okww") is False
        mp.last_activity_at = _time.monotonic() - 90.0
        await runtime.process_manager._check_auto_restart_tick()
        assert stopped_games == ["okww"]
        assert "okww" not in runtime.process_manager._procs
    finally:
        await runtime.shutdown()

