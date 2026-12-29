"""Dual serialized task & login queues coordinating all cloud-game engines and BrowserHub pools."""

from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx

from cloudgame_manager.browser_hub import BrowserBusyError, BrowserHub
from cloudgame_manager.catalog import GameCatalog
from cloudgame_manager.catalog.base import (
    CloudPlaytimeExhaustedError,
    UnresponsiveBackendError,
    format_exception_brief,
)
from cloudgame_manager.models import QueuedTask, utc_now_iso
from cloudgame_manager.native_hub import NativeStreamHub
from cloudgame_manager.process_manager import ProcessManager
from cloudgame_manager.storage import InstanceStore, QueueHistoryStore, SettingsStore

logger = logging.getLogger("cloudgame_manager.queue")

VALID_QUEUE_POOLS = ("task", "login")


class QueueError(RuntimeError):
    """Error raised for invalid queue operations."""


@dataclass
class _QueueLane:
    """Single serialized queue lane ('task' or 'login')."""

    name: str
    waiting: list[QueuedTask] = field(default_factory=list)
    current: QueuedTask | None = None
    current_stop_event: asyncio.Event | None = None
    login_done_event: asyncio.Event | None = None
    wake_event: asyncio.Event = field(default_factory=asyncio.Event)
    worker_task: asyncio.Task[None] | None = None


class TaskQueueManager:
    """Dual serialized queues (`task` + `login`) across all games, coupled with dual BrowserHub pools."""

    def __init__(
        self,
        catalog: GameCatalog,
        settings_store: SettingsStore,
        instance_store: InstanceStore,
        history_store: QueueHistoryStore,
        process_manager: ProcessManager,
        browser_hub: BrowserHub,
        native_hub: NativeStreamHub | None = None,
    ):
        self.catalog = catalog
        self.settings_store = settings_store
        self.instance_store = instance_store
        self.history_store = history_store
        self.process_manager = process_manager
        self.browser_hub = browser_hub
        self.native_hub = native_hub

        self._lanes: dict[str, _QueueLane] = {
            "task": _QueueLane(name="task"),
            "login": _QueueLane(name="login"),
        }
        self._stopping = False
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self.browser_hub.set_lease_released_callback(self._on_browser_lease_released)
        if self.native_hub is not None:
            self.native_hub.set_lease_released_callback(self._on_browser_lease_released)

    @staticmethod
    def pool_for_kind(kind: str) -> str:
        return "login" if kind == "login_session" else "task"

    def _get_lane(self, pool: str = "task") -> _QueueLane:
        key = (pool or "task").strip().lower()
        lane = self._lanes.get(key)
        if lane is None:
            raise QueueError(f"不支持的队列池: {pool}（应为 task 或 login）")
        return lane

    def _sibling_lane(self, pool: str) -> _QueueLane:
        return self._lanes["login" if pool == "task" else "task"]

    def _wake_all_lanes(self) -> None:
        for lane in self._lanes.values():
            lane.wake_event.set()

    def _on_browser_lease_released(self, _lease: Any) -> None:
        self._wake_all_lanes()

    def start(self) -> None:
        self._stopping = False
        for name, lane in self._lanes.items():
            if lane.worker_task is None or lane.worker_task.done():
                lane.worker_task = asyncio.create_task(
                    self._worker_loop(lane),
                    name=f"TaskQueueWorker-{name}",
                )

    async def shutdown(self) -> None:
        self._stopping = True
        await self.stop_current(reason="manager shutdown", pool="all")
        self._wake_all_lanes()
        for lane in self._lanes.values():
            if lane.worker_task is not None:
                lane.worker_task.cancel()
                try:
                    await lane.worker_task
                except asyncio.CancelledError:
                    pass
                lane.worker_task = None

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
        pool_name = self.pool_for_kind(kind)
        lane = self._lanes[pool_name]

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
        lane.waiting.append(task)
        lane.waiting.sort(key=lambda t: (-t.priority, t.created_at))
        position = next((i + 1 for i, t in enumerate(lane.waiting) if t.task_id == task.task_id), len(lane.waiting))

        logger.info(
            "Enqueued task %s [pool=%s] (game=%s, kind=%s, account=%s, source=%s, priority=%d, timeout=%ds, pos=%d)",
            task.task_id,
            pool_name,
            task.game_id,
            task.kind,
            task.account_tag,
            task.source,
            task.priority,
            task.timeout_sec,
            position,
        )
        self._broadcast("task_enqueued", task, {"position": position, "pool": pool_name})
        lane.wake_event.set()
        return {"task": task.to_dict(), "position": position, "pool": pool_name}

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        for pool_name, lane in self._lanes.items():
            if lane.current and lane.current.task_id == task_id:
                d = lane.current.to_dict()
                d["pool"] = pool_name
                return d
            for idx, t in enumerate(lane.waiting):
                if t.task_id == task_id:
                    d = t.to_dict()
                    d["position"] = idx + 1
                    d["pool"] = pool_name
                    return d
        for t in self.history_store.list_recent(limit=200):
            if t.task_id == task_id:
                d = t.to_dict()
                d["pool"] = self.pool_for_kind(t.kind)
                return d
        return None

    def _lane_snapshot(self, lane: _QueueLane) -> dict[str, Any]:
        waiting_list = []
        for idx, t in enumerate(lane.waiting):
            item = t.to_dict()
            item["position"] = idx + 1
            item["pool"] = lane.name
            waiting_list.append(item)
        cur = None
        if lane.current:
            cur = lane.current.to_dict()
            cur["pool"] = lane.name
        return {
            "current": cur,
            "waiting": waiting_list,
            "waiting_count": len(waiting_list),
        }

    def get_snapshot(self, *, history_limit: int = 30) -> dict[str, Any]:
        task_snap = self._lane_snapshot(self._lanes["task"])
        login_snap = self._lane_snapshot(self._lanes["login"])
        return {
            "current": task_snap["current"],
            "waiting": task_snap["waiting"],
            "waiting_count": task_snap["waiting_count"],
            "login_current": login_snap["current"],
            "login_waiting": login_snap["waiting"],
            "login_waiting_count": login_snap["waiting_count"],
            "queues": {
                "task": task_snap,
                "login": login_snap,
            },
            "history": [t.to_dict() for t in self.history_store.list_recent(limit=history_limit)],
        }

    async def complete_login_session(self, task_id: str, *, result: dict[str, Any] | None = None) -> bool:
        """Explicitly complete an active login_session task and release its login browser lease."""
        for lane in (self._lanes["login"], self._lanes["task"]):
            if lane.current and lane.current.task_id == task_id and lane.current.kind == "login_session":
                lane.current.result = result or {"completed": True}
                if lane.login_done_event is not None:
                    lane.login_done_event.set()
                return True
        return False

    async def cancel_task(self, task_id: str, *, reason: str = "cancelled by user") -> dict[str, Any]:
        # Case 1: waiting in either queue
        for pool_name, lane in self._lanes.items():
            for idx, t in enumerate(lane.waiting):
                if t.task_id == task_id:
                    removed = lane.waiting.pop(idx)
                    removed.status = "cancelled"
                    removed.error = reason
                    removed.finished_at = utc_now_iso()
                    self.history_store.append(removed)
                    logger.info("Cancelled waiting task %s [pool=%s] (%s)", task_id, pool_name, reason)
                    self._broadcast("task_cancelled", removed, {"pool": pool_name})
                    return {"cancelled": True, "was_running": False, "pool": pool_name, "task": removed.to_dict()}

        # Case 2: currently running in either queue
        for pool_name, lane in self._lanes.items():
            if lane.current and lane.current.task_id == task_id:
                await self.stop_current(reason=reason, pool=pool_name)
                return {"cancelled": True, "was_running": True, "pool": pool_name, "task_id": task_id}

        raise QueueError(f"未找到可取消的任务: {task_id}")

    async def _stop_lane(self, lane: _QueueLane, *, reason: str) -> dict[str, Any]:
        cur = lane.current
        if cur is None:
            return {"stopped": False, "pool": lane.name, "message": f"队列 [{lane.name}] 当前没有运行中的任务"}
        logger.warning("Stopping active task %s [pool=%s] (game=%s, reason=%s)", cur.task_id, lane.name, cur.game_id, reason)
        cur.error = reason
        if lane.current_stop_event is not None:
            lane.current_stop_event.set()
        if lane.login_done_event is not None:
            lane.login_done_event.set()

        if cur.kind == "login_session":
            # _execute_single()'s finally block owns adapter.release_browser(..., purpose="login")
            # and browser_hub.release_lease(..., stop_browser=True) once woken by the events above,
            # avoiding duplicate simultaneous POST /api/cloudgame/stop requests.
            return {"stopped": True, "pool": lane.name, "task_id": cur.task_id}

        adapter = self.catalog.get(cur.game_id)
        instance = self.instance_store.get(cur.game_id)
        if adapter and instance and self.process_manager.is_running(cur.game_id):
            try:
                base_url, uds_path = self.process_manager.get_upstream_endpoint(cur.game_id)
                transport = httpx.AsyncHTTPTransport(uds=uds_path) if uds_path else None
                async with httpx.AsyncClient(transport=transport, timeout=20.0, trust_env=False) as client:
                    await adapter.abort_running_task(client=client, base_url=base_url, instance=instance)
            except Exception:
                pass
        return {"stopped": True, "pool": lane.name, "task_id": cur.task_id}

    async def stop_current(self, *, reason: str = "stopped by admin", pool: str = "task") -> dict[str, Any]:
        pool_key = (pool or "task").strip().lower()
        if pool_key == "all":
            results = {}
            stopped_any = False
            for name, lane in self._lanes.items():
                res = await self._stop_lane(lane, reason=reason)
                results[name] = res
                stopped_any = stopped_any or bool(res.get("stopped"))
            return {
                "stopped": stopped_any,
                "pool": "all",
                "results": results,
                "message": "已请求停止全部运行中的任务与登录会话" if stopped_any else "当前没有运行中的任务或登录会话",
            }
        lane = self._get_lane(pool_key)
        return await self._stop_lane(lane, reason=reason)

    def clear_waiting(self, *, reason: str = "queue cleared by admin", pool: str = "task") -> int:
        pool_key = (pool or "task").strip().lower()
        lanes = list(self._lanes.values()) if pool_key == "all" else [self._get_lane(pool_key)]
        count = 0
        for lane in lanes:
            while lane.waiting:
                t = lane.waiting.pop(0)
                t.status = "cancelled"
                t.error = reason
                t.finished_at = utc_now_iso()
                self.history_store.append(t)
                self._broadcast("task_cancelled", t, {"pool": lane.name})
                count += 1
        if count:
            logger.warning("Cleared %d waiting tasks [pool=%s] (%s)", count, pool_key, reason)
        return count

    def _is_profile_conflicting_with_sibling(self, lane: _QueueLane, task: QueuedTask) -> bool:
        """Check whether the sibling queue/pool is currently holding the exact same (game_id, account_tag) profile."""
        target_dir = self.browser_hub.config.browser_profile_dir(task.game_id, task.account_tag)
        sibling = self._sibling_lane(lane.name)
        if sibling.current is not None:
            sib_dir = self.browser_hub.config.browser_profile_dir(sibling.current.game_id, sibling.current.account_tag)
            if sib_dir == target_dir:
                return True
        if lane.name == "login" and self.native_hub is not None:
            if self.native_hub.has_active_lease(task.game_id, task.account_tag):
                return True
        return self.browser_hub.is_profile_leased_in_other_pool(lane.name, task.game_id, task.account_tag)

    def _pop_next_eligible(self, lane: _QueueLane) -> QueuedTask | None:
        for idx, candidate in enumerate(lane.waiting):
            if not self._is_profile_conflicting_with_sibling(lane, candidate):
                return lane.waiting.pop(idx)
        return None

    async def _worker_loop(self, lane: _QueueLane) -> None:
        while not self._stopping:
            if not lane.waiting:
                lane.wake_event.clear()
                try:
                    await lane.wake_event.wait()
                except asyncio.CancelledError:
                    break
                continue

            task = self._pop_next_eligible(lane)
            if task is None:
                # All waiting tasks currently target a profile leased in the sibling pool; wait cleanly
                lane.wake_event.clear()
                try:
                    await asyncio.wait_for(lane.wake_event.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass
                except asyncio.CancelledError:
                    break
                continue

            await self._execute_single(lane, task)

    async def _acquire_lease_with_conflict_wait(
        self,
        *,
        lane: _QueueLane,
        task: QueuedTask,
        mode: str,
        viewport: tuple[int, int] | None,
        stop_event: asyncio.Event,
    ):
        deadline = time.monotonic() + float(task.timeout_sec)
        while True:
            if stop_event.is_set():
                raise asyncio.CancelledError("cancelled while waiting for browser profile")
            try:
                return await self.browser_hub.acquire_lease(
                    game_id=task.game_id,
                    account_tag=task.account_tag,
                    purpose="login" if task.kind == "login_session" else "task",
                    mode=mode,
                    ttl_sec=task.timeout_sec + 30,
                    viewport=viewport,
                    pool=lane.name,
                )
            except BrowserBusyError:
                if time.monotonic() >= deadline:
                    raise
                lane.wake_event.clear()
                try:
                    await asyncio.wait_for(lane.wake_event.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass

    async def _acquire_native_lease_with_conflict_wait(
        self,
        *,
        lane: _QueueLane,
        task: QueuedTask,
        stop_event: asyncio.Event,
    ):
        assert self.native_hub is not None
        deadline = time.monotonic() + float(task.timeout_sec)
        while True:
            if stop_event.is_set():
                raise asyncio.CancelledError("cancelled while waiting for account profile conflict")
            if self.browser_hub.is_profile_leased_in_other_pool(lane.name, task.game_id, task.account_tag):
                if time.monotonic() >= deadline:
                    raise BrowserBusyError(
                        f"账号 Profile ({task.game_id}/{task.account_tag}) 正被登录浏览器池占用，等待超时"
                    )
                lane.wake_event.clear()
                try:
                    await asyncio.wait_for(lane.wake_event.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass
                continue
            return await self.native_hub.acquire_lease(
                game_id=task.game_id,
                account_tag=task.account_tag,
                purpose="task",
                ttl_sec=task.timeout_sec + 30,
            )

    @staticmethod
    def _is_unresponsive_backend_error(err: BaseException) -> bool:
        if isinstance(err, CloudPlaytimeExhaustedError):
            return False
        if isinstance(err, (UnresponsiveBackendError, httpx.TimeoutException, httpx.TransportError)):
            return True
        cause = err.__cause__
        if isinstance(cause, (httpx.TimeoutException, httpx.TransportError, httpx.HTTPError)):
            return True
        return False

    @staticmethod
    def _adapter_accepts_on_status(adapter: Any) -> bool:
        try:
            sig = inspect.signature(adapter.execute_queued_task)
        except (TypeError, ValueError):
            return False
        if "on_status" in sig.parameters:
            return True
        return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())

    async def _try_abort_running_task(
        self,
        *,
        adapter: Any,
        client: httpx.AsyncClient,
        base_url: str,
        instance: Any,
    ) -> bool:
        try:
            res = await adapter.abort_running_task(client=client, base_url=base_url, instance=instance)
        except Exception as err:
            logger.warning(
                "abort_running_task failed for %s: %s",
                instance.game_id,
                format_exception_brief(err),
            )
            return False
        return res is not False

    async def _execute_single(self, lane: _QueueLane, task: QueuedTask) -> None:
        lane.current = task
        stop_event = asyncio.Event()
        lane.current_stop_event = stop_event
        lane.login_done_event = asyncio.Event() if task.kind == "login_session" else None
        lease_id = ""
        native_lease_id = ""
        adapter = None
        instance = None
        final_status = "failed"
        needs_process_restart = False
        restart_reason = ""

        task.status = "preparing"
        task.started_at = utc_now_iso()
        self._broadcast("task_preparing", task, {"pool": lane.name})
        logger.info(
            "Starting task %s [pool=%s] (game=%s, kind=%s, account=%s)",
            task.task_id,
            lane.name,
            task.game_id,
            task.kind,
            task.account_tag,
        )

        try:
            adapter = self.catalog.get(task.game_id)
            if adapter is None:
                raise QueueError(f"未找到游戏适配器: {task.game_id}")

            # 1. Ensure target game subprocess is running (auto_wake if enabled)
            instance = await self.process_manager.ensure_running(task.game_id, allow_wake=True)

            # 2. Acquire NativeStreamHub lease (native task), skip browser for pure-HTTP native
            #    login_session (m7a / bgi / zzz Passport QR, oknte Wanmei Passport SMS), or acquire BrowserHub lease.
            use_native = False
            use_native_http_login = (
                instance.transport_mode == "native"
                and task.kind == "login_session"
                and task.game_id in ("m7a", "bgi", "oknte", "zzz")
            )
            if instance.transport_mode == "native" and task.kind != "login_session":
                if self.native_hub is not None and self.native_hub.is_available():
                    use_native = True
                else:
                    logger.warning(
                        "Game %s has transport_mode='native', but cgm-webrtc binary is unavailable; "
                        "falling back to BrowserHub Chromium for task %s",
                        task.game_id,
                        task.task_id,
                    )

            if use_native:
                native_lease = await self._acquire_native_lease_with_conflict_wait(
                    lane=lane,
                    task=task,
                    stop_event=stop_event,
                )
                native_lease_id = native_lease.lease_id
                task.lease_id = native_lease_id
            elif use_native_http_login:
                logger.info(
                    "Game %s using pure-HTTP native login for task %s (skipping BrowserHub Chromium)",
                    task.game_id,
                    task.task_id,
                )
            else:
                lease = await self._acquire_lease_with_conflict_wait(
                    lane=lane,
                    task=task,
                    mode=instance.browser_mode,
                    viewport=adapter.spec.preferred_viewport,
                    stop_event=stop_event,
                )
                lease_id = lease.lease_id
                task.lease_id = lease_id

            # 3. Execute task or hold login session
            task.status = "running"
            self._broadcast("task_running", task, {"pool": lane.name})

            if task.kind == "login_session":
                assert lane.login_done_event is not None
                try:
                    await asyncio.wait_for(lane.login_done_event.wait(), timeout=float(task.timeout_sec))
                    if stop_event.is_set():
                        final_status = "cancelled"
                    else:
                        final_status = "completed"
                        task.result = task.result or {"login_session": "completed"}
                except asyncio.TimeoutError:
                    final_status = "timeout"
                    task.error = f"登录会话超时 ({task.timeout_sec}s)，已自动释放共享登录浏览器"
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

                def _on_task_status(status_data: dict[str, Any]) -> None:
                    quota = status_data.get("cloud_quota")
                    if not isinstance(quota, dict):
                        return
                    quota_copy = copy.deepcopy(quota)
                    prev_result = task.result if isinstance(task.result, dict) else {}
                    if prev_result.get("cloud_quota") == quota_copy:
                        return
                    task.result = {**prev_result, "cloud_quota": quota_copy}
                    self._broadcast("task_progress", task, {"pool": lane.name, "cloud_quota": quota_copy})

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

                        exec_kwargs: dict[str, Any] = {
                            "client": client,
                            "base_url": base_url,
                            "instance": instance,
                            "task": dispatch_task,
                            "stop_event": stop_event,
                        }
                        if self._adapter_accepts_on_status(adapter):
                            exec_kwargs["on_status"] = _on_task_status

                        res = await asyncio.wait_for(
                            adapter.execute_queued_task(**exec_kwargs),
                            timeout=float(task.timeout_sec),
                        )
                        if (
                            isinstance(res, dict)
                            and "cloud_quota" not in res
                            and isinstance(task.result, dict)
                            and "cloud_quota" in task.result
                        ):
                            merged_res: Any = {**res, "cloud_quota": task.result["cloud_quota"]}
                        else:
                            merged_res = res
                        if stop_event.is_set():
                            final_status = "cancelled"
                            task.result = merged_res
                        else:
                            final_status = "completed"
                            task.result = merged_res
                    except asyncio.TimeoutError:
                        stop_event.set()
                        abort_ok = await self._try_abort_running_task(
                            adapter=adapter,
                            client=client,
                            base_url=base_url,
                            instance=instance,
                        )
                        if not abort_ok:
                            needs_process_restart = True
                            restart_reason = f"task {task.task_id} timed out ({task.timeout_sec}s) and abort failed"
                        final_status = "timeout"
                        task.error = f"任务执行超时 ({task.timeout_sec}s)"
                    except CloudPlaytimeExhaustedError as err:
                        # Clean early stop when cloud playtime is exhausted: preserve quota & stop_reason, do NOT restart backend
                        prev_result = task.result if isinstance(task.result, dict) else {}
                        quota = err.cloud_quota or prev_result.get("cloud_quota") or {}
                        task.result = {
                            **prev_result,
                            "stop_reason": err.stop_reason,
                            "last_result": "no_playtime",
                            "cloud_quota": copy.deepcopy(quota) if isinstance(quota, dict) else {},
                        }
                        final_status = "failed"
                        task.error = str(err).strip() or "云游戏可用时长已耗尽"
                        logger.info(
                            "Task %s [pool=%s] stopped early due to exhausted cloud playtime: %s",
                            task.task_id,
                            lane.name,
                            task.error,
                        )
                    except Exception as err:
                        if self._is_unresponsive_backend_error(err):
                            abort_ok = await self._try_abort_running_task(
                                adapter=adapter,
                                client=client,
                                base_url=base_url,
                                instance=instance,
                            )
                            if not abort_ok:
                                needs_process_restart = True
                                restart_reason = (
                                    f"task {task.task_id} lost backend responsiveness "
                                    f"({format_exception_brief(err)}) and abort failed"
                                )
                        raise
                    finally:
                        if applied_snapshots:
                            await adapter.restore_task_config_snapshots(
                                client=client,
                                base_url=base_url,
                                instance=instance,
                                snapshots=applied_snapshots,
                            )
        except asyncio.CancelledError:
            final_status = "cancelled"
            task.error = task.error or "cancelled"
            if self._stopping:
                raise
        except Exception as err:
            err_text = str(err).strip() or type(err).__name__
            if stop_event.is_set():
                final_status = "cancelled"
                task.error = task.error or err_text
            else:
                final_status = "failed"
                task.error = err_text
                logger.exception("Task %s [pool=%s] failed: %s", task.task_id, lane.name, err_text)
        finally:
            if task.kind == "login_session" and adapter is not None and instance is not None:
                if self.process_manager.is_running(task.game_id):
                    try:
                        base_url, uds_path = self.process_manager.get_upstream_endpoint(task.game_id)
                        transport = httpx.AsyncHTTPTransport(uds=uds_path) if uds_path else None
                        async with httpx.AsyncClient(transport=transport, timeout=20.0, trust_env=False) as client:
                            await adapter.release_browser(
                                client=client,
                                base_url=base_url,
                                instance=instance,
                                purpose="login",
                            )
                    except Exception:
                        pass
            if lease_id:
                await self.browser_hub.release_lease(
                    lease_id,
                    stop_browser=True,
                    pool=lane.name,
                )
            if native_lease_id and self.native_hub is not None:
                await self.native_hub.release_lease(native_lease_id)
            if needs_process_restart and not self._stopping and self.process_manager.is_running(task.game_id):
                logger.warning(
                    "Restarting unresponsive game backend %s (%s)",
                    task.game_id,
                    restart_reason or "abort failed",
                )
                try:
                    await self.process_manager.restart(task.game_id)
                except Exception as restart_err:
                    logger.error(
                        "Failed to restart unresponsive game backend %s: %s",
                        task.game_id,
                        format_exception_brief(restart_err),
                    )
            # Only flip to terminal status AFTER config restore + browser detach/teardown + recovery complete
            task.status = final_status
            task.finished_at = utc_now_iso()
            self.history_store.append(task)
            logger.info(
                "Finished task %s [pool=%s] (game=%s, status=%s, error=%s)",
                task.task_id,
                lane.name,
                task.game_id,
                task.status,
                task.error or "none",
            )
            lane.current = None
            lane.current_stop_event = None
            lane.login_done_event = None
            touch_fn = getattr(self.process_manager, "touch_activity", None)
            if callable(touch_fn):
                touch_fn(task.game_id)
            self._broadcast(f"task_{task.status}", task, {"pool": lane.name})
            self._wake_all_lanes()
