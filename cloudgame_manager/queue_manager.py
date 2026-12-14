"""Global serialized task queue coordinating all cloud-game engines and BrowserHub leases."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

import httpx

from cloudgame_manager.browser_hub import BrowserHub
from cloudgame_manager.catalog import GameCatalog
from cloudgame_manager.models import QueuedTask, utc_now_iso
from cloudgame_manager.process_manager import ProcessManager
from cloudgame_manager.storage import InstanceStore, QueueHistoryStore, SettingsStore

logger = logging.getLogger("cloudgame_manager.queue")


class QueueError(RuntimeError):
    """Error raised for invalid queue operations."""


class TaskQueueManager:
    """Single-concurrency global task queue across all games, coupled with BrowserHub."""

    def __init__(
        self,
        catalog: GameCatalog,
        settings_store: SettingsStore,
        instance_store: InstanceStore,
        history_store: QueueHistoryStore,
        process_manager: ProcessManager,
        browser_hub: BrowserHub,
    ):
        self.catalog = catalog
        self.settings_store = settings_store
        self.instance_store = instance_store
        self.history_store = history_store
        self.process_manager = process_manager
        self.browser_hub = browser_hub

        self._waiting: list[QueuedTask] = []
        self._current: QueuedTask | None = None
        self._current_stop_event: asyncio.Event | None = None
        self._login_done_event: asyncio.Event | None = None
        self._wake_event = asyncio.Event()
        self._worker_task: asyncio.Task[None] | None = None
        self._stopping = False
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def start(self) -> None:
        if self._worker_task is None or self._worker_task.done():
            self._stopping = False
            self._worker_task = asyncio.create_task(self._worker_loop(), name="TaskQueueWorker")

    async def shutdown(self) -> None:
        self._stopping = True
        await self.stop_current(reason="manager shutdown")
        self._wake_event.set()
        if self._worker_task is not None:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
            self._worker_task = None

    def subscribe_events(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        self._subscribers.add(q)
        return q

    def unsubscribe_events(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    def _broadcast(self, event_type: str, task: QueuedTask | None = None, extra: dict[str, Any] | None = None) -> None:
        evt = {
            "ts": utc_now_iso(),
            "event": event_type,
            "task": task.to_dict() if task else None,
            **(extra or {}),
        }
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(evt)
            except asyncio.QueueFull:
                pass

    def submit_task(
        self,
        *,
        game_id: str,
        kind: str = "run_tasks",
        account_tag: str = "default",
        payload: dict[str, Any] | None = None,
        source: str = "api",
        requester: dict[str, Any] | None = None,
        priority: int | None = None,
        timeout_sec: int | None = None,
    ) -> dict[str, Any]:
        adapter = self.catalog.get(game_id)
        if adapter is None:
            raise QueueError(f"不支持的游戏项目: {game_id}")
        instance = self.instance_store.get(game_id)
        if instance is None or not instance.installed:
            raise QueueError(f"游戏 {game_id} 尚未安装")

        settings = self.settings_store.get()
        if kind == "login_session":
            eff_priority = 10 if priority is None else int(priority)
            eff_timeout = int(timeout_sec or settings.default_login_ttl_sec or 300)
        else:
            eff_priority = 0 if priority is None else int(priority)
            eff_timeout = int(timeout_sec or settings.default_task_timeout_sec or 1800)

        task = QueuedTask(
            task_id=uuid.uuid4().hex[:12],
            game_id=game_id,
            kind=kind,
            account_tag=(account_tag or "default").strip() or "default",
            payload=dict(payload or {}),
            source=source or "api",
            requester=dict(requester or {}),
            priority=eff_priority,
            timeout_sec=max(10, eff_timeout),
            status="queued",
        )
        self._waiting.append(task)
        # Keep higher priority first while preserving FIFO within same priority
        self._waiting.sort(key=lambda t: (-t.priority, t.created_at))
        position = next((i + 1 for i, t in enumerate(self._waiting) if t.task_id == task.task_id), len(self._waiting))

        logger.info(
            "Enqueued task %s (game=%s, kind=%s, account=%s, source=%s, priority=%d, pos=%d)",
            task.task_id,
            task.game_id,
            task.kind,
            task.account_tag,
            task.source,
            task.priority,
            position,
        )
        self._broadcast("task_enqueued", task, {"position": position})
        self._wake_event.set()
        return {"task": task.to_dict(), "position": position}

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        if self._current and self._current.task_id == task_id:
            return self._current.to_dict()
        for idx, t in enumerate(self._waiting):
            if t.task_id == task_id:
                d = t.to_dict()
                d["position"] = idx + 1
                return d
        for t in self.history_store.list_recent(limit=200):
            if t.task_id == task_id:
                return t.to_dict()
        return None

    def get_snapshot(self, *, history_limit: int = 30) -> dict[str, Any]:
        waiting_list = []
        for idx, t in enumerate(self._waiting):
            item = t.to_dict()
            item["position"] = idx + 1
            waiting_list.append(item)
        return {
            "current": self._current.to_dict() if self._current else None,
            "waiting": waiting_list,
            "waiting_count": len(waiting_list),
            "history": [t.to_dict() for t in self.history_store.list_recent(limit=history_limit)],
        }

    async def complete_login_session(self, task_id: str, *, result: dict[str, Any] | None = None) -> bool:
        """Explicitly complete an active login_session task and release its browser lease."""
        if self._current and self._current.task_id == task_id and self._current.kind == "login_session":
            self._current.result = result or {"completed": True}
            if self._login_done_event is not None:
                self._login_done_event.set()
            return True
        return False

    async def cancel_task(self, task_id: str, *, reason: str = "cancelled by user") -> dict[str, Any]:
        # Case 1: waiting in queue
        for idx, t in enumerate(self._waiting):
            if t.task_id == task_id:
                removed = self._waiting.pop(idx)
                removed.status = "cancelled"
                removed.error = reason
                removed.finished_at = utc_now_iso()
                self.history_store.append(removed)
                logger.info("Cancelled waiting task %s (%s)", task_id, reason)
                self._broadcast("task_cancelled", removed)
                return {"cancelled": True, "was_running": False, "task": removed.to_dict()}

        # Case 2: currently running
        if self._current and self._current.task_id == task_id:
            await self.stop_current(reason=reason)
            return {"cancelled": True, "was_running": True, "task_id": task_id}

        raise QueueError(f"未找到可取消的任务: {task_id}")

    async def stop_current(self, *, reason: str = "stopped by admin") -> dict[str, Any]:
        cur = self._current
        if cur is None:
            return {"stopped": False, "message": "当前没有运行中的任务"}
        logger.warning("Stopping active task %s (game=%s, reason=%s)", cur.task_id, cur.game_id, reason)
        cur.error = reason
        if self._current_stop_event is not None:
            self._current_stop_event.set()
        if self._login_done_event is not None:
            self._login_done_event.set()
        # Best-effort immediate abort call to child backend
        adapter = self.catalog.get(cur.game_id)
        instance = self.instance_store.get(cur.game_id)
        if adapter and instance and self.process_manager.is_running(cur.game_id):
            try:
                base_url, uds_path = self.process_manager.get_upstream_endpoint(cur.game_id)
                transport = httpx.AsyncHTTPTransport(uds=uds_path) if uds_path else None
                async with httpx.AsyncClient(transport=transport, timeout=20.0, trust_env=False) as client:
                    if cur.kind == "login_session":
                        await adapter.release_browser(client=client, base_url=base_url, instance=instance)
                    else:
                        await adapter.abort_running_task(client=client, base_url=base_url, instance=instance)
            except Exception:
                pass
        return {"stopped": True, "task_id": cur.task_id}

    def clear_waiting(self, *, reason: str = "queue cleared by admin") -> int:
        count = len(self._waiting)
        while self._waiting:
            t = self._waiting.pop(0)
            t.status = "cancelled"
            t.error = reason
            t.finished_at = utc_now_iso()
            self.history_store.append(t)
            self._broadcast("task_cancelled", t)
        if count:
            logger.warning("Cleared %d waiting tasks (%s)", count, reason)
        return count

    async def _worker_loop(self) -> None:
        while not self._stopping:
            if not self._waiting:
                self._wake_event.clear()
                try:
                    await self._wake_event.wait()
                except asyncio.CancelledError:
                    break
                continue

            task = self._waiting.pop(0)
            await self._execute_single(task)

    async def _execute_single(self, task: QueuedTask) -> None:
        self._current = task
        stop_event = asyncio.Event()
        self._current_stop_event = stop_event
        self._login_done_event = asyncio.Event() if task.kind == "login_session" else None
        lease_id = ""
        adapter = None
        instance = None

        task.status = "preparing"
        task.started_at = utc_now_iso()
        self._broadcast("task_preparing", task)
        logger.info("Starting task %s (game=%s, kind=%s, account=%s)", task.task_id, task.game_id, task.kind, task.account_tag)

        try:
            adapter = self.catalog.get(task.game_id)
            if adapter is None:
                raise QueueError(f"未找到游戏适配器: {task.game_id}")

            # 1. Ensure target game subprocess is running (auto_wake if enabled)
            instance = await self.process_manager.ensure_running(task.game_id, allow_wake=True)

            # 2. Acquire exclusive BrowserHub lease for (game_id, account_tag)
            lease = await self.browser_hub.acquire_lease(
                game_id=task.game_id,
                account_tag=task.account_tag,
                purpose="login" if task.kind == "login_session" else "task",
                mode=instance.browser_mode,
                ttl_sec=task.timeout_sec + 30,
                viewport=adapter.spec.preferred_viewport,
            )
            lease_id = lease.lease_id
            task.lease_id = lease_id

            # 3. Execute task or hold login session
            task.status = "running"
            self._broadcast("task_running", task)

            if task.kind == "login_session":
                assert self._login_done_event is not None
                try:
                    await asyncio.wait_for(self._login_done_event.wait(), timeout=float(task.timeout_sec))
                    if stop_event.is_set():
                        task.status = "cancelled"
                    else:
                        task.status = "completed"
                        task.result = task.result or {"login_session": "completed"}
                except asyncio.TimeoutError:
                    task.status = "timeout"
                    task.error = f"登录会话超时 ({task.timeout_sec}s)，已自动释放共享浏览器"
            else:
                base_url, uds_path = self.process_manager.get_upstream_endpoint(task.game_id)
                transport = httpx.AsyncHTTPTransport(uds=uds_path) if uds_path else None
                raw_overrides = (task.payload or {}).get("task_config_overrides")
                if raw_overrides is not None and not isinstance(raw_overrides, dict):
                    raise QueueError("payload.task_config_overrides 必须为字典")

                # Strip task_config_overrides from the payload forwarded to adapter/child backend
                dispatch_task = QueuedTask.from_dict(task.to_dict())
                dispatch_task.payload = {
                    k: v for k, v in (task.payload or {}).items() if k != "task_config_overrides"
                }

                applied_snapshots: list[tuple[str, dict[str, Any]]] = []
                async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
                    try:
                        if raw_overrides and task.kind in ("run_tasks", "single_task"):
                            await adapter.apply_task_config_overrides(
                                client=client,
                                base_url=base_url,
                                instance=instance,
                                overrides=raw_overrides,
                                applied_snapshots=applied_snapshots,
                            )

                        res = await asyncio.wait_for(
                            adapter.execute_queued_task(
                                client=client,
                                base_url=base_url,
                                instance=instance,
                                task=dispatch_task,
                                stop_event=stop_event,
                            ),
                            timeout=float(task.timeout_sec),
                        )
                        if stop_event.is_set():
                            task.status = "cancelled"
                            task.result = res
                        else:
                            task.status = "completed"
                            task.result = res
                    except asyncio.TimeoutError:
                        stop_event.set()
                        await adapter.abort_running_task(client=client, base_url=base_url, instance=instance)
                        task.status = "timeout"
                        task.error = f"任务执行超时 ({task.timeout_sec}s)"
                    finally:
                        if applied_snapshots:
                            await adapter.restore_task_config_snapshots(
                                client=client,
                                base_url=base_url,
                                instance=instance,
                                snapshots=applied_snapshots,
                            )
        except asyncio.CancelledError:
            task.status = "cancelled"
            task.error = task.error or "cancelled"
            raise
        except Exception as err:
            if stop_event.is_set():
                task.status = "cancelled"
                task.error = task.error or str(err)
            else:
                task.status = "failed"
                task.error = str(err)
                logger.exception("Task %s failed: %s", task.task_id, err)
        finally:
            if task.kind == "login_session" and adapter is not None and instance is not None:
                if self.process_manager.is_running(task.game_id):
                    try:
                        base_url, uds_path = self.process_manager.get_upstream_endpoint(task.game_id)
                        transport = httpx.AsyncHTTPTransport(uds=uds_path) if uds_path else None
                        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
                            await adapter.release_browser(client=client, base_url=base_url, instance=instance)
                    except Exception:
                        pass
            if lease_id:
                await self.browser_hub.release_lease(lease_id)
            task.finished_at = utc_now_iso()
            self.history_store.append(task)
            logger.info(
                "Finished task %s (game=%s, status=%s, error=%s)",
                task.task_id,
                task.game_id,
                task.status,
                task.error or "none",
            )
            self._current = None
            self._current_stop_event = None
            self._login_done_event = None
            self._broadcast(f"task_{task.status}", task)
