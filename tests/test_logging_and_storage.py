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
    finally:
        lm.shutdown()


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
