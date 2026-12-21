"""Tests for BrowserHub single-instance management, hot-reuse, profile switch, and leases."""

from __future__ import annotations

import json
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
        # Task pool immediately stops Chromium upon default lease release
        st_after_release = await hub.get_status()
        assert st_after_release["running"] is False
        assert st_after_release["pid"] is None

        # 3. Explicit stop_browser=False keeps Chromium alive and hot-reuses the exact same PID
        lease2 = await hub.acquire_lease(game_id="okww", account_tag="userA", purpose="task", mode="cdp")
        st2 = await hub.get_status()
        pid2 = st2["pid"]
        assert pid2 is not None and pid2 != pid1
        await hub.release_lease(lease2.lease_id, stop_browser=False)

        lease2b = await hub.acquire_lease(game_id="okww", account_tag="userA", purpose="task", mode="cdp")
        assert (await hub.get_status())["pid"] == pid2
        await hub.release_lease(lease2b.lease_id, stop_browser=False)

        # 4. Switching to (okww, userB) replaces the Chromium process cleanly
        lease3 = await hub.acquire_lease(game_id="okww", account_tag="userB", purpose="login", mode="cdp")
        st3 = await hub.get_status()
        assert st3["running"] is True
        assert st3["active_account_tag"] == "userB"
        assert st3["pid"] != pid2
        await hub.release_lease(lease3.lease_id, stop_browser=False)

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

        # 8. Viewport / launch fingerprint change invalidates hot-reuse (when kept warm via stop_browser=False)
        lease5 = await hub.acquire_lease(
            game_id="okww", account_tag="userB", purpose="task", mode="cdp", viewport=(1280, 720)
        )
        pid5 = (await hub.get_status())["pid"]
        await hub.release_lease(lease5.lease_id, stop_browser=False)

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
    assert "--remote-debugging-address=127.0.0.1" in args
    assert "--remote-debugging-port=9222" in args
    assert "--remote-allow-origins=*" in args
    assert "--disable-blink-features=AutomationControlled" in args
    assert "--force-device-scale-factor=1" in args
    assert "--force-color-profile=srgb" in args
    assert "--webrtc-ip-handling-policy=default" in args
    assert "--enable-unsafe-swiftshader" in args
    assert "--lang=zh-CN" in args
    assert "--accept-lang=zh-CN,zh" in args
    assert "--headless=new" in args
    assert "--screen-info={1280x720}" in args

    # Prefer non-about:blank page target for screenshot
    targets = [
        {"type": "page", "url": "about:blank", "webSocketDebuggerUrl": "ws://blank"},
        {"type": "service_worker", "url": "https://game.example/sw.js", "webSocketDebuggerUrl": "ws://sw"},
        {"type": "page", "url": "https://cg.mihoyo.com/ys", "webSocketDebuggerUrl": "ws://game"},
    ]
    chosen = BrowserHub._select_screenshot_target(targets)
    assert chosen is not None and chosen["webSocketDebuggerUrl"] == "ws://game"


def test_build_shared_chromium_args_screen_info_headless_only(tmp_path: Path):
    from cloudgame_manager.browser_hub import build_shared_chromium_args

    headless_1080p = build_shared_chromium_args(
        cdp_port=9222,
        profile_dir=tmp_path / "p1080",
        headless=True,
        width=1920,
        height=1080,
    )
    assert "--headless=new" in headless_1080p
    assert "--window-size=1920,1080" in headless_1080p
    assert "--screen-info={1920x1080}" in headless_1080p

    headless_custom = build_shared_chromium_args(
        cdp_port=9222,
        profile_dir=tmp_path / "pcustom",
        headless=True,
        width=2560,
        height=1440,
    )
    assert "--window-size=2560,1440" in headless_custom
    assert "--screen-info={2560x1440}" in headless_custom

    headed = build_shared_chromium_args(
        cdp_port=9222,
        profile_dir=tmp_path / "pheaded",
        headless=False,
        width=1920,
        height=1080,
    )
    assert "--headless=new" not in headed
    assert "--window-size=1920,1080" in headed
    assert not any(arg.startswith("--screen-info") for arg in headed)


@pytest.mark.asyncio
async def test_browser_hub_dual_pools_and_cross_pool_profile_safety(tmp_path: Path):
    fake_bin = _make_fake_browser_script(tmp_path)
    cfg = ManagerConfig.from_env(
        data_dir=tmp_path / "data",
        browser_path=str(fake_bin),
        browser_cdp_port=19522,
        login_browser_cdp_port=19523,
    )
    cfg.ensure_dirs()
    lm = LogManager(cfg)
    lm.setup()
    settings = SettingsStore(cfg)

    async def fake_probe(_cdp_url: str):
        return {"Browser": "FakeChrome/130.0"}

    hub = BrowserHub(cfg, settings, lm, cdp_probe=fake_probe)
    try:
        assert hub.cdp_url == "http://127.0.0.1:19522"
        assert hub.login_cdp_url == "http://127.0.0.1:19523"

        # 1. Task pool & Login pool run concurrently for different accounts
        task_lease = await hub.acquire_lease(game_id="okww", account_tag="userA", purpose="task", pool="task")
        login_lease = await hub.acquire_lease(game_id="okww", account_tag="userB", purpose="login", pool="login")
        assert task_lease.pool == "task" and task_lease.cdp_url == "http://127.0.0.1:19522"
        assert login_lease.pool == "login" and login_lease.cdp_url == "http://127.0.0.1:19523"

        st = await hub.get_status()
        assert st["running"] is True
        assert st["login_cdp_url"] == "http://127.0.0.1:19523"
        assert st["pools"]["task"]["running"] is True
        assert st["pools"]["login"]["running"] is True
        assert st["pools"]["task"]["pid"] != st["pools"]["login"]["pid"]

        # 2. Default release_lease immediately tears down login Chromium; cross-pool active-lease conflict still blocks
        await hub.release_lease(login_lease.lease_id, pool="login")
        assert (await hub.get_status())["pools"]["login"]["running"] is False
        with pytest.raises(BrowserBusyError):
            await hub.acquire_lease(game_id="okww", account_tag="userA", purpose="login", pool="login")

        # 3. Releasing task lease immediately tears down task Chromium; login pool can then acquire userA cleanly
        await hub.release_lease(task_lease.lease_id, pool="task")
        assert (await hub.get_status())["pools"]["task"]["running"] is False
        login_lease_a = await hub.acquire_lease(game_id="okww", account_tag="userA", purpose="login", pool="login")
        st_after = await hub.get_status()
        assert st_after["pools"]["task"]["running"] is False
        assert st_after["pools"]["login"]["running"] is True
        assert st_after["pools"]["login"]["active_account_tag"] == "userA"

        # 4. Cross-pool IDLE sibling stop: when caller explicitly passes stop_browser=False to keep login warm on userA,
        #    task acquiring userA still stops the idle login Chromium cleanly before opening userA!
        await hub.release_lease(login_lease_a.lease_id, pool="login", stop_browser=False)
        assert (await hub.get_status())["pools"]["login"]["running"] is True
        task_lease_a = await hub.acquire_lease(game_id="okww", account_tag="userA", purpose="task", pool="task")
        st_swap = await hub.get_status()
        assert st_swap["pools"]["login"]["running"] is False
        assert st_swap["pools"]["task"]["running"] is True
        await hub.release_lease(task_lease_a.lease_id, pool="task")
        assert (await hub.get_status())["pools"]["task"]["running"] is False

        # 5. delete_profile checks BOTH pools (refuses while leased in login pool)
        login_lease_a2 = await hub.acquire_lease(game_id="okww", account_tag="userA", purpose="login", pool="login")
        with pytest.raises(BrowserBusyError):
            await hub.delete_profile("okww", "userA")
        await hub.release_lease(login_lease_a2.lease_id, pool="login")
        assert await hub.delete_profile("okww", "userA") is True
        assert (await hub.get_status())["pools"]["login"]["running"] is False
    finally:
        await hub.shutdown()
        lm.shutdown()


@pytest.mark.asyncio
async def test_browser_hub_launch_sets_zh_cn_locale_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    out_file = tmp_path / "launch_capture.json"
    script = tmp_path / "fake_chromium_env.sh"
    py_snippet = (
        "import json, os, pathlib, sys, time; "
        f"p = pathlib.Path({str(out_file)!r}); "
        "tmp = p.with_suffix('.tmp'); "
        "tmp.write_text("
        "json.dumps({'LANGUAGE': os.environ.get('LANGUAGE'), 'LANG': os.environ.get('LANG'), 'argv': sys.argv[1:]}), "
        "encoding='utf-8'); "
        "tmp.replace(p); "
        "time.sleep(60)"
    )
    script.write_text(f"#!/bin/sh\nexec {sys.executable} -c \"{py_snippet}\" \"$@\"\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)

    monkeypatch.delenv("LANGUAGE", raising=False)
    monkeypatch.delenv("LANG", raising=False)

    cfg = ManagerConfig.from_env(data_dir=tmp_path / "data", browser_path=str(script), browser_cdp_port=19622)
    cfg.ensure_dirs()
    lm = LogManager(cfg)
    lm.setup()
    settings = SettingsStore(cfg)

    async def fake_probe(_cdp_url: str):
        if not out_file.is_file():
            return None
        return {"Browser": "FakeChrome/130.0"}

    hub = BrowserHub(cfg, settings, lm, cdp_probe=fake_probe)
    try:
        lease = await hub.acquire_lease(game_id="bgi", account_tag="acc1", purpose="task", mode="cdp")
        assert out_file.is_file()
        captured = json.loads(out_file.read_text(encoding="utf-8"))
        assert captured["LANGUAGE"] == "zh_CN:zh"
        assert captured["LANG"] == "C.UTF-8"
        assert "--lang=zh-CN" in captured["argv"]
        assert "--accept-lang=zh-CN,zh" in captured["argv"]
        await hub.release_lease(lease.lease_id)

        # Preserve existing non-empty LANG while still enforcing LANGUAGE=zh_CN:zh
        out_file.unlink()
        monkeypatch.setenv("LANG", "en_US.UTF-8")
        monkeypatch.setenv("LANGUAGE", "en_US:en")
        lease2 = await hub.acquire_lease(game_id="bgi", account_tag="acc1", purpose="task", mode="cdp")
        captured2 = json.loads(out_file.read_text(encoding="utf-8"))
        assert captured2["LANGUAGE"] == "zh_CN:zh"
        assert captured2["LANG"] == "en_US.UTF-8"
        await hub.release_lease(lease2.lease_id)
    finally:
        await hub.shutdown()
        lm.shutdown()
