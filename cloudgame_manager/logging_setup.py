"""Structured disk logging with rotation, token redaction, ring buffers, and SSE streaming."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from collections import deque
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from cloudgame_manager.config import ManagerConfig

_SECRET_PATTERNS = [
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-~+/=]{4,}", re.IGNORECASE),
    re.compile(r"((?:access_token|token|api_key|authorization)\s*[=:]\s*[\"']?)([^\"'\s&,;]{4,})", re.IGNORECASE),
]


def sanitize_log_text(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Mask bearer tokens, query tokens, and known secret values."""
    out = text
    for secret in extra_secrets:
        if secret and len(secret) >= 4 and secret in out:
            out = out.replace(secret, "***")
    out = _SECRET_PATTERNS[0].sub(r"\1***", out)
    out = _SECRET_PATTERNS[1].sub(r"\1***", out)
    return out


class LogRingBuffer:
    """Thread-safe bounded ring buffer with asyncio subscriber queues for SSE."""

    def __init__(self, maxlen: int = 2000):
        self._entries: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = set()

    def append(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self._entries.append(entry)
            subscribers = list(self._subscribers)
        for loop, q in subscribers:
            if loop.is_closed():
                continue
            try:
                loop.call_soon_threadsafe(self._put_nowait_drop_oldest, q, entry)
            except RuntimeError:
                pass

    @staticmethod
    def _put_nowait_drop_oldest(q: asyncio.Queue[dict[str, Any]], item: dict[str, Any]) -> None:
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(item)
        except asyncio.QueueFull:
            pass

    def recent(
        self,
        *,
        limit: int = 200,
        level: str = "",
        keyword: str = "",
    ) -> list[dict[str, Any]]:
        lvl = level.strip().upper()
        kw = keyword.strip().lower()
        with self._lock:
            items = list(self._entries)
        if lvl and lvl != "ALL":
            items = [e for e in items if e.get("level", "").upper() == lvl]
        if kw:
            items = [
                e
                for e in items
                if kw in str(e.get("message", "")).lower() or kw in str(e.get("logger", "")).lower()
            ]
        if limit > 0:
            items = items[-limit:]
        return items

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=500)
        with self._lock:
            self._subscribers.add((loop, q))
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers = {(lp, sub) for (lp, sub) in self._subscribers if sub is not q}


class _RingAndRedactingHandler(logging.Handler):
    """Logging handler that sanitizes messages and appends them to a LogRingBuffer."""

    def __init__(self, channel: str, buffer: LogRingBuffer, secrets_provider):
        super().__init__()
        self.channel = channel
        self.buffer = buffer
        self._secrets_provider = secrets_provider

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            msg = sanitize_log_text(msg, self._secrets_provider())
            entry = {
                "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(timespec="milliseconds"),
                "channel": self.channel,
                "level": record.levelname,
                "logger": record.name,
                "message": msg,
            }
            self.buffer.append(entry)
        except Exception:
            self.handleError(record)


class _RedactingFilter(logging.Filter):
    """Filter that scrubs secrets before RotatingFileHandler / StreamHandler writes."""

    def __init__(self, secrets_provider):
        super().__init__()
        self._secrets_provider = secrets_provider

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            secrets = self._secrets_provider()
            if isinstance(record.msg, str):
                record.msg = sanitize_log_text(record.msg, secrets)
            if isinstance(record.args, tuple) and record.args:
                record.args = tuple(
                    sanitize_log_text(arg, secrets) if isinstance(arg, str) else arg
                    for arg in record.args
                )
            elif isinstance(record.args, dict) and record.args:
                record.args = {
                    k: (sanitize_log_text(v, secrets) if isinstance(v, str) else v)
                    for k, v in record.args.items()
                }
            elif not record.args:
                rendered = record.getMessage()
                scrubbed = sanitize_log_text(rendered, secrets)
                if scrubbed != rendered:
                    record.msg = scrubbed
                    record.args = ()
        except Exception:
            pass
        return True


class LogManager:
    """Centralized rotating file + ring-buffer log manager for manager/browser/queue/games/jobs."""

    def __init__(self, config: ManagerConfig):
        self.config = config
        self.config.ensure_dirs()
        self._lock = threading.Lock()
        self._secrets: set[str] = set()
        if config.access_token:
            self._secrets.add(config.access_token)
        self._buffers: dict[str, LogRingBuffer] = {}
        self._file_handlers: dict[str, RotatingFileHandler] = {}
        self._configured = False

    def register_secret(self, value: str) -> None:
        if value and len(value.strip()) >= 4:
            with self._lock:
                self._secrets.add(value.strip())

    def _get_secrets(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._secrets)

    def _ensure_buffer(self, channel: str) -> LogRingBuffer:
        with self._lock:
            buf = self._buffers.get(channel)
            if buf is None:
                buf = LogRingBuffer(maxlen=2000)
                self._buffers[channel] = buf
            return buf

    def _make_rotating_handler(self, path: Path) -> RotatingFileHandler:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            path,
            maxBytes=self.config.log_max_mb * 1024 * 1024,
            backupCount=self.config.log_backups,
            encoding="utf-8",
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
        )
        handler.addFilter(_RedactingFilter(self._get_secrets))
        return handler

    def setup(self) -> None:
        """Configure manager, browser, and queue rotating disk logs."""
        with self._lock:
            if self._configured:
                return
            self._configured = True

        level = getattr(logging, self.config.log_level.upper(), logging.INFO)
        console_fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
        msg_fmt = logging.Formatter("%(message)s")

        # Main manager logger hierarchy
        root_mgr = logging.getLogger("cloudgame_manager")
        root_mgr.setLevel(level)
        root_mgr.propagate = False
        root_mgr.handlers.clear()

        mgr_file = self._make_rotating_handler(self.config.logs_dir / "manager.log")
        self._file_handlers["manager"] = mgr_file
        root_mgr.addHandler(mgr_file)

        stream_h = logging.StreamHandler()
        stream_h.setFormatter(console_fmt)
        stream_h.addFilter(_RedactingFilter(self._get_secrets))
        root_mgr.addHandler(stream_h)

        mgr_buf = self._ensure_buffer("manager")
        mgr_ring = _RingAndRedactingHandler("manager", mgr_buf, self._get_secrets)
        mgr_ring.setFormatter(msg_fmt)
        root_mgr.addHandler(mgr_ring)

        # Dedicated browser channel (also propagates to manager.log)
        self._attach_subchannel("cloudgame_manager.browser", "browser", self.config.logs_dir / "browser.log", level)
        # Dedicated native sidecar channel (also propagates to manager.log)
        self._attach_subchannel("cloudgame_manager.native", "native", self.config.logs_dir / "native_sidecar.log", level)
        # Dedicated queue channel (also propagates to manager.log)
        self._attach_subchannel("cloudgame_manager.queue", "queue", self.config.logs_dir / "queue.log", level)

        # Scrub query tokens (?token=...) in uvicorn.access logs without breaking AccessFormatter args
        uvicorn_access = logging.getLogger("uvicorn.access")
        redacting_filter = _RedactingFilter(self._get_secrets)
        uvicorn_access.filters = [f for f in uvicorn_access.filters if not isinstance(f, _RedactingFilter)]
        uvicorn_access.addFilter(redacting_filter)
        for handler in uvicorn_access.handlers:
            handler.filters = [f for f in handler.filters if not isinstance(f, _RedactingFilter)]
            handler.addFilter(redacting_filter)

    def _attach_subchannel(self, logger_name: str, channel: str, file_path: Path, level: int) -> None:
        sub_logger = logging.getLogger(logger_name)
        sub_logger.setLevel(level)
        sub_logger.handlers.clear()
        fh = self._make_rotating_handler(file_path)
        self._file_handlers[channel] = fh
        sub_logger.addHandler(fh)
        buf = self._ensure_buffer(channel)
        ring = _RingAndRedactingHandler(channel, buf, self._get_secrets)
        ring.setFormatter(logging.Formatter("%(message)s"))
        sub_logger.addHandler(ring)
        sub_logger.propagate = True

    def write_channel_line(
        self,
        channel: str,
        line: str,
        *,
        level: str = "INFO",
        logger_name: str = "",
        file_path: Path | None = None,
    ) -> dict[str, Any]:
        """Write a raw process / subprocess line directly to ring buffer & rotating file."""
        clean = sanitize_log_text(line.rstrip("\r\n"), self._get_secrets())
        ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        entry = {
            "ts": ts,
            "channel": channel,
            "level": level.upper(),
            "logger": logger_name or channel,
            "message": clean,
        }
        buf = self._ensure_buffer(channel)
        buf.append(entry)

        if file_path is not None:
            with self._lock:
                fh = self._file_handlers.get(channel)
                if fh is None:
                    fh = self._make_rotating_handler(file_path)
                    self._file_handlers[channel] = fh
            rec = logging.LogRecord(
                name=logger_name or channel,
                level=getattr(logging, level.upper(), logging.INFO),
                pathname="",
                lineno=0,
                msg=clean,
                args=(),
                exc_info=None,
            )
            fh.emit(rec)
        return entry

    def recent(self, channel: str, *, limit: int = 200, level: str = "", keyword: str = "") -> list[dict[str, Any]]:
        with self._lock:
            buf = self._buffers.get(channel)
        if buf is None:
            return []
        return buf.recent(limit=limit, level=level, keyword=keyword)

    def subscribe(self, channel: str) -> asyncio.Queue[dict[str, Any]]:
        return self._ensure_buffer(channel).subscribe()

    def unsubscribe(self, channel: str, q: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            buf = self._buffers.get(channel)
        if buf is not None:
            buf.unsubscribe(q)

    def close_channel(self, channel: str, *, drop_buffer: bool = False) -> None:
        """Close and remove the RotatingFileHandler for a completed channel (and optionally evict its ring buffer)."""
        with self._lock:
            fh = self._file_handlers.pop(channel, None)
            if drop_buffer:
                self._buffers.pop(channel, None)
        if fh is not None:
            try:
                fh.flush()
                fh.close()
            except Exception:
                pass

    def list_channels(self) -> list[str]:
        with self._lock:
            base = {"manager", "browser", "native", "queue"}
            return sorted(base | set(self._buffers.keys()))

    def list_log_files(self) -> list[dict[str, Any]]:
        """List downloadable disk log files under data/logs and data/games/*/logs."""
        files: list[dict[str, Any]] = []
        search_roots = [
            ("logs", self.config.logs_dir),
        ]
        if self.config.games_dir.is_dir():
            for child in sorted(self.config.games_dir.iterdir()):
                glog = child / "logs"
                if glog.is_dir():
                    search_roots.append((f"games/{child.name}/logs", glog))
        for prefix, root in search_roots:
            if not root.is_dir():
                continue
            for p in sorted(root.rglob("*")):
                if p.is_file():
                    rel = f"{prefix}/{p.relative_to(root).as_posix()}"
                    st = p.stat()
                    files.append(
                        {
                            "path": rel,
                            "name": p.name,
                            "size": st.st_size,
                            "modified_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(
                                timespec="seconds"
                            ),
                        }
                    )
        return files

    def resolve_log_file(self, rel_path: str) -> Path | None:
        """Resolve a relative log path strictly under data/logs or data/games/<game_id>/logs."""
        cleaned = rel_path.strip().lstrip("/")
        if not cleaned or ".." in Path(cleaned).parts:
            return None
        candidate = (self.config.data_dir / cleaned).resolve()
        logs_root = self.config.logs_dir.resolve()
        games_root = self.config.games_dir.resolve()

        allowed = False
        if candidate == logs_root or logs_root in candidate.parents:
            allowed = True
        elif games_root in candidate.parents:
            rel_games = candidate.relative_to(games_root)
            # Only allow data/games/<game_id>/logs/...
            if len(rel_games.parts) >= 3 and rel_games.parts[1] == "logs":
                allowed = True

        if not allowed:
            return None
        if not candidate.is_file():
            return None
        return candidate

    def shutdown(self) -> None:
        with self._lock:
            handlers = list(self._file_handlers.values())
            self._file_handlers.clear()
        for h in handlers:
            try:
                h.flush()
                h.close()
            except Exception:
                pass
