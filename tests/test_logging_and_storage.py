"""Tests for structured disk logging, token sanitization, and atomic JSON storage."""

from __future__ import annotations

import logging
from pathlib import Path

from cloudgame_manager.config import ManagerConfig
from cloudgame_manager.logging_setup import LogManager, sanitize_log_text
from cloudgame_manager.models import GameInstanceRecord, QueuedTask
from cloudgame_manager.storage import InstanceStore, QueueHistoryStore, SettingsStore


def test_sanitize_log_text_masks_tokens():
    text = "Authorization: Bearer super-secret-12345 token=abc999999 mysecretvalue"
    cleaned = sanitize_log_text(text, extra_secrets=("mysecretvalue",))
    assert "super-secret-12345" not in cleaned
    assert "abc999999" not in cleaned
    assert "mysecretvalue" not in cleaned
    assert "***" in cleaned


def test_log_manager_writes_rotating_disk_files_and_prevents_traversal(tmp_path: Path):
    cfg = ManagerConfig.from_env(data_dir=tmp_path, access_token="top-secret-token-xyz", log_level="DEBUG")
    lm = LogManager(cfg)
    lm.setup()
    try:
        logging.getLogger("cloudgame_manager.test").info("hello with top-secret-token-xyz")
        logging.getLogger("cloudgame_manager.browser").info("browser ready")
        logging.getLogger("cloudgame_manager.queue").info("task queued")

        mgr_log = cfg.logs_dir / "manager.log"
        br_log = cfg.logs_dir / "browser.log"
        q_log = cfg.logs_dir / "queue.log"
        assert mgr_log.is_file()
        assert br_log.is_file()
        assert q_log.is_file()

        content = mgr_log.read_text(encoding="utf-8")
        assert "top-secret-token-xyz" not in content
        assert "***" in content

        recent = lm.recent("manager", limit=20)
        assert any("hello with ***" in item["message"] for item in recent)

        files = lm.list_log_files()
        paths = {f["path"] for f in files}
        assert "logs/manager.log" in paths
        assert "logs/browser.log" in paths
        assert "logs/queue.log" in paths

        assert lm.resolve_log_file("logs/manager.log") == mgr_log.resolve()
        assert lm.resolve_log_file("../etc/passwd") is None
        assert lm.resolve_log_file("manager/settings.json") is None

        # Only data/games/<game_id>/logs/* is downloadable; configs/userdata must be rejected
        game_log = cfg.game_dir("okww") / "logs" / "process.log"
        game_log.parent.mkdir(parents=True, exist_ok=True)
        game_log.write_text("ok", encoding="utf-8")
        game_cfg = cfg.game_dir("okww") / "configs" / "secret.json"
        game_cfg.parent.mkdir(parents=True, exist_ok=True)
        game_cfg.write_text('{"api_key":"secret"}', encoding="utf-8")
        assert lm.resolve_log_file("games/okww/logs/process.log") == game_log.resolve()
        assert lm.resolve_log_file("games/okww/configs/secret.json") is None
    finally:
        lm.shutdown()


def test_uvicorn_access_filter_scrubs_tokens_without_breaking_formatter(tmp_path: Path):
    import uvicorn.logging

    cfg = ManagerConfig.from_env(data_dir=tmp_path, access_token="super-mgr-token-42")
    lm = LogManager(cfg)
    lm.setup()
    try:
        access_logger = logging.getLogger("uvicorn.access")
        rec = access_logger.makeRecord(
            name="uvicorn.access",
            level=logging.INFO,
            fn="",
            lno=0,
            msg='%s - "%s %s HTTP/%s" %d',
            args=("127.0.0.1:12345", "GET", "/ui/okww/?token=super-mgr-token-42", "1.1", 200),
            exc_info=None,
        )
        assert access_logger.filter(rec)
        fmt = uvicorn.logging.AccessFormatter(use_colors=False)
        formatted = fmt.format(rec)
        assert "super-mgr-token-42" not in formatted
        assert "token=***" in formatted
    finally:
        lm.shutdown()


def test_sanitize_account_tag_and_cli_override_and_port_validation(tmp_path: Path):
    import pytest
    from cloudgame_manager.config import sanitize_account_tag

    assert sanitize_account_tag("user.1@mail") == "user_1_mail"
    assert sanitize_account_tag("user..1") == "user_1"
    assert sanitize_account_tag("a中文b") == "a_b"
    assert sanitize_account_tag("  __小号1__  ") == "1"
    assert sanitize_account_tag("!!!") == "default"
    assert sanitize_account_tag("my-acc_01") == "my-acc_01"

    # Explicit CLI override (browser_headless=False) must NOT be shadowed by stale settings.json
    cfg1 = ManagerConfig.from_env(data_dir=tmp_path)
    cfg1.ensure_dirs()
    s1 = SettingsStore(cfg1)
    s1.update({"browser_headless": True, "browser_cdp_port": 9444})

    cfg2 = ManagerConfig.from_env(data_dir=tmp_path, browser_headless=False)
    s2 = SettingsStore(cfg2)
    assert s2.get().browser_headless is False
    assert s2.get().browser_cdp_port == 9444

    # Port validation checks range, reserved ports, and collisions
    i_store = InstanceStore(cfg1)
    i_store.upsert(GameInstanceRecord(game_id="okww", port=15074, internal_token="tok"))
    with pytest.raises(ValueError):
        i_store.validate_port(0)
    with pytest.raises(ValueError):
        i_store.validate_port(70000)
    with pytest.raises(ValueError):
        i_store.validate_port(5070, reserved_ports={5070, 9222})
    with pytest.raises(ValueError):
        i_store.validate_port(15074, exclude_game_id="m7a")
    i_store.validate_port(15074, exclude_game_id="okww")
    assert i_store.allocate_port(5070, reserved_ports={5070, 9222}) == 5071


def test_stores_persist_atomically(tmp_path: Path):
    cfg = ManagerConfig.from_env(data_dir=tmp_path)
    cfg.ensure_dirs()

    s_store = SettingsStore(cfg)
    updated = s_store.update({"pypi_index_url": "https://pypi.tuna.tsinghua.edu.cn/simple", "browser_cdp_port": 9333})
    assert updated.pypi_index_url == "https://pypi.tuna.tsinghua.edu.cn/simple"
    assert SettingsStore(cfg).get().browser_cdp_port == 9333

    i_store = InstanceStore(cfg)
    p1 = i_store.allocate_port(15074)
    assert p1 == 15074
    i_store.upsert(GameInstanceRecord(game_id="okww", port=p1, internal_token="secret123"))
    assert i_store.allocate_port(15074) == 15075
    loaded = InstanceStore(cfg).get("okww")
    assert loaded is not None
    assert loaded.to_dict(mask_secret=True)["internal_token"] == "***"

    h_store = QueueHistoryStore(cfg, max_items=3)
    for idx in range(5):
        h_store.append(QueuedTask(task_id=f"t{idx}", game_id="okww", kind="run_tasks", status="completed"))
    recent = QueueHistoryStore(cfg, max_items=3).list_recent(limit=10)
    assert [t.task_id for t in recent] == ["t4", "t3", "t2"]
