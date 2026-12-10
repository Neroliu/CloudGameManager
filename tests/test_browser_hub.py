"""Tests for BrowserHub single-instance management, hot-reuse, profile switch, and leases."""

from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest

from cloudgame_manager.browser_hub import BrowserBusyError, BrowserHub
from cloudgame_manager.config import ManagerConfig
from cloudgame_manager.logging_setup import LogManager
from cloudgame_manager.storage import SettingsStore


def _make_fake_browser_script(tmp_path: Path) -> Path:
    script = tmp_path / "fake_chromium.sh"
    script.write_text(
        f"#!/bin/sh\nexec {sys.executable} -c \"import time; print('fake chromium started', flush=True); time.sleep(60)\"\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


@pytest.mark.asyncio
async def test_browser_hub_hot_reuse_switch_and_exclusive_lease(tmp_path: Path):
    fake_bin = _make_fake_browser_script(tmp_path)
    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data", browser_path=str(fake_bin), browser_cdp_port=19222)
    cfg.ensure_dirs()
    lm = LogManager(cfg)
    lm.setup()
    settings = SettingsStore(cfg)

    async def fake_probe(_cdp_url: str):
        return {"Browser": "FakeChrome/130.0"}

    hub = BrowserHub(cfg, settings, lm, cdp_probe=fake_probe)
    try:
        # 1. Acquire lease for okww / userA
        lease1 = await hub.acquire_lease(game_id="okww", account_tag="userA", purpose="task", mode="cdp")
        st1 = await hub.get_status()
        assert st1["running"] is True
        assert st1["active_game_id"] == "okww"
        assert st1["active_account_tag"] == "userA"
        pid1 = st1["pid"]
        assert pid1 is not None

        # 2. Second concurrent acquire must fail with BrowserBusyError
        with pytest.raises(BrowserBusyError):
            await hub.acquire_lease(game_id="okww", account_tag="userB", purpose="task", mode="cdp")

        # Cannot delete profile while leased
        with pytest.raises(BrowserBusyError):
            await hub.delete_profile("okww", "userA")

        await hub.release_lease(lease1.lease_id)

        # 3. Re-acquiring same (okww, userA) hot-reuses the exact same Chromium PID
        lease2 = await hub.acquire_lease(game_id="okww", account_tag="userA", purpose="task", mode="cdp")
        st2 = await hub.get_status()
        assert st2["pid"] == pid1
        await hub.release_lease(lease2.lease_id)

        # 4. Switching to (okww, userB) replaces the Chromium process cleanly
        lease3 = await hub.acquire_lease(game_id="okww", account_tag="userB", purpose="login", mode="cdp")
        st3 = await hub.get_status()
        assert st3["running"] is True
        assert st3["active_account_tag"] == "userB"
        assert st3["pid"] != pid1
        await hub.release_lease(lease3.lease_id)

        # 5. Exclusive mode stops shared Chromium so no two browsers coexist
        lease4 = await hub.acquire_lease(game_id="okww", account_tag="userB", purpose="task", mode="exclusive")
        st4 = await hub.get_status()
        assert st4["running"] is False
        assert lease4.cdp_url == ""
        await hub.release_lease(lease4.lease_id)

        # 6. Profiles list & delete
        profiles = hub.list_profiles()
        assert {(p["game_id"], p["account_tag"]) for p in profiles} == {("okww", "userA"), ("okww", "userB")}
        assert await hub.delete_profile("okww", "userA") is True
        assert {(p["game_id"], p["account_tag"]) for p in hub.list_profiles()} == {("okww", "userB")}

        # 7. Live cdp_url reads updated settings port when stopped
        settings.update({"browser_cdp_port": 19444})
        assert hub.cdp_url == "http://127.0.0.1:19444"

        # 8. Viewport / launch fingerprint change invalidates hot-reuse
        lease5 = await hub.acquire_lease(
            game_id="okww", account_tag="userB", purpose="task", mode="cdp", viewport=(1280, 720)
        )
        pid5 = (await hub.get_status())["pid"]
        await hub.release_lease(lease5.lease_id)

        lease6 = await hub.acquire_lease(
            game_id="okww", account_tag="userB", purpose="task", mode="cdp", viewport=(1920, 1080)
        )
        pid6 = (await hub.get_status())["pid"]
        assert pid6 != pid5

        # 9. Force stop notifies on_lease_interrupted callback
        interrupted: list[tuple[str, str]] = []

        async def on_interrupted(lease, reason):
            interrupted.append((lease.lease_id, reason))

        hub.set_lease_interrupted_callback(on_interrupted)
        await hub.stop(force=True)
        assert len(interrupted) == 1
        assert interrupted[0][0] == lease6.lease_id
    finally:
        await hub.shutdown()
        lm.shutdown()


def test_browser_hub_chromium_args_and_target_selection(tmp_path: Path):
    from cloudgame_manager.browser_hub import build_shared_chromium_args

    args = build_shared_chromium_args(cdp_port=9222, profile_dir=tmp_path / "p")
    assert "--disable-blink-features=AutomationControlled" in args
    assert "--force-device-scale-factor=1" in args
    assert "--force-color-profile=srgb" in args
    assert "--webrtc-ip-handling-policy=default" in args

    # Prefer non-about:blank page target for screenshot
    targets = [
        {"type": "page", "url": "about:blank", "webSocketDebuggerUrl": "ws://blank"},
        {"type": "service_worker", "url": "https://game.example/sw.js", "webSocketDebuggerUrl": "ws://sw"},
        {"type": "page", "url": "https://cg.mihoyo.com/ys", "webSocketDebuggerUrl": "ws://game"},
    ]
    chosen = BrowserHub._select_screenshot_target(targets)
    assert chosen is not None and chosen["webSocketDebuggerUrl"] == "ws://game"
