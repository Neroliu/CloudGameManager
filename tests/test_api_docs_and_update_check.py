from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from starlette.routing import Route
from starlette.testclient import TestClient

from cloudgame_manager.config import ManagerConfig
from cloudgame_manager.models import GameInstanceRecord
from cloudgame_manager.server import ManagerRuntime, create_app


def _make_app(tmp_path: Path, token: str = "test-secret"):
    cfg = ManagerConfig(
        host="127.0.0.1",
        port=5070,
        access_token=token,
        data_dir=tmp_path,
        running_in_docker=False,
    )
    runtime = ManagerRuntime(cfg)
    app = create_app(runtime)
    return app, runtime


def test_openapi_covers_every_api_route_and_docs_page_renders(tmp_path: Path):
    app, _runtime = _make_app(tmp_path)
    with TestClient(app) as client:
        r_docs = client.get("/api/docs")
        assert r_docs.status_code == 200
        assert "text/html" in r_docs.headers.get("content-type", "")
        assert "CloudGameManager API" in r_docs.text
        assert "/openapi.json" in r_docs.text

        r_spec = client.get("/openapi.json")
        assert r_spec.status_code == 200
        spec = r_spec.json()
        assert spec["openapi"] == "3.0.3"
        paths = spec["paths"]

        # Normalize Starlette path converter suffixes (e.g. :path) and assert every /api/* route is documented
        for route in app.routes:
            if not isinstance(route, Route):
                continue
            p = route.path
            if not p.startswith("/api/"):
                continue
            norm = p.replace(":path}", "}")
            assert norm in paths, f"Route {p} missing from /openapi.json"


def test_game_check_update_api_for_local_and_git_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app, runtime = _make_app(tmp_path)
    hdr = {"Authorization": "Bearer test-secret"}

    # 1. Local mode instance returns update_available=False cleanly
    runtime.instance_store.upsert(
        GameInstanceRecord(
            game_id="okww",
            installed=True,
            install_mode="local",
            local_source_path=str(tmp_path),
            branch="master",
            commit_sha="1111111",
        )
    )
    with TestClient(app) as client:
        r1 = client.post("/api/manager/games/okww/check-update", headers=hdr)
        assert r1.status_code == 200
        j1 = r1.json()
        assert j1["success"] is True
        assert j1["data"]["install_mode"] == "local"
        assert j1["data"]["update_available"] is False

        # 2. Git mode instance invokes git ls-remote and detects new remote commit
        runtime.instance_store.upsert(
            GameInstanceRecord(
                game_id="oknte",
                installed=True,
                install_mode="git",
                repo_url="https://github.com/Neroliu/ok-nte.git",
                branch="main",
                commit_sha="aaaaaaa",
            )
        )

        class _FakeProc:
            returncode = 0

            async def communicate(self):
                return (b"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\trefs/heads/main\n", b"")

        monkeypatch.setattr(
            "cloudgame_manager.installer.asyncio.create_subprocess_exec",
            AsyncMock(return_value=_FakeProc()),
        )
        r2 = client.post("/api/manager/games/oknte/check-update", headers=hdr)
        assert r2.status_code == 200
        j2 = r2.json()
        assert j2["success"] is True
        assert j2["data"]["update_available"] is True
        assert j2["data"]["remote_sha"].startswith("bbbbbbb")

        # Unauthenticated request rejected
        r3 = client.post("/api/manager/games/oknte/check-update")
        assert r3.status_code == 401
