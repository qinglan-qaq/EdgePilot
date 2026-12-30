"""Vision 任务轮询器（Task 14）：固定间隔扫描 + 指数退避 + 超时 + 启动恢复。

职责（全部在后台，不参与请求链路）：

* 每 ``vision_poll_interval_s`` 秒扫描 ``status in (pending, running)`` 的任务；
* 单任务失败计数 ``poll_failures``，下次轮询延迟
  ``min(interval * 2**failures, backoff_max)``，成功即清零；
* 连续网络失败达到 ``vision_poll_max_failures`` → ``failed(vision_service_unavailable)``；
  连续 404 达到 3 次 → ``failed(vision_job_lost)``；
* 任务创建超过 ``vision_task_timeout_s`` 仍未终态 → 请求远端取消并落 ``failed(timeout)``；
* 远端 ``completed`` → 交给 ``VisionResultService.ingest``（内部按
  「结果 → 事件 → 完成」提交并触发联动）；``failed/cancelled`` 复制错误码；
* 启动时为 ``pending && dispatch_attempts == 0`` 的任务补派发，失败只记日志；
* 派发发起但未确认成功（``dispatch_pending``）的任务按退避与
  ``vision_max_retries`` 上限恢复，避免进程崩溃后永久停在 pending。

并发约定：处理单个任务前先在数据库写入 ``claim_token/claimed_at`` 声明
（配合 ``FOR UPDATE SKIP LOCKED``），后续写回都要求 token 匹配；多 poller
不会重复调度同一任务，过期声明可被接管，旧 poller 的迟到写入成为 no-op。

事务约定：扫描与每个任务各自使用独立会话并独立提交（启动补派发在同一会话内
按任务提交）；本模块**绝不**调用 ``session.rollback()``
（共享事务的调用方不能被轮询器回滚）。单任务意外异常只丢弃该任务的会话并
记录日志，本轮其余任务继续推进。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import update

from app.core.exceptions import AppError
from app.core.tenancy import reset_tenant_id, set_tenant_id
from app.models.vision import VisionTask
from app.repositories.vision_repo import VisionRepo
from app.services.vision_client import (
    VisionJobNotFound,
    VisionServiceError,
)
from app.services.vision_result_service import VisionResultService
from app.services.vision_storage import VisionStorage

logger = logging.getLogger(__name__)

# 远端状态 → 任务状态。未列出的非终态一律保持原状态。
_RUNNING_REMOTE = frozenset({"running", "processing"})
_TERMINAL_REMOTE = frozenset({"failed", "cancelled"})
_JOB_LOST_MISSES = 3
_ERROR_MESSAGE_LIMIT = 512
_DEFAULT_INTERVAL_S = 2.0
_DEFAULT_CLAIM_TTL_S = 30.0


class VisionSyncPoller:
    """vision-service 任务对账轮询器。

    Args:
        session_factory: ``async_sessionmaker``；每轮扫描/每任务各自独立会话。
        client: 具备 ``get_job / create_job / cancel_job`` 的客户端（测试用替身）。
        settings: 轮询间隔、退避上限、超时等配置。
    """

    def __init__(self, session_factory: Any, client: Any, settings: Any) -> None:
        self.session_factory = session_factory
        self.client = client
        self.settings = settings
        self._task: asyncio.Task[None] | None = None
        self._stop: asyncio.Event | None = None

    # ------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        """补派发未派发任务并启动后台循环；任何失败都不抛给调用方。"""
        if self._task is not None:
            return
        try:
            await self._redispatch_pending()
        except Exception:  # noqa: BLE001 - 启动失败不得阻断 API
            logger.exception("vision 轮询器启动补派发失败，交由后续轮询/超时处理")
        try:
            self._stop = asyncio.Event()
            self._task = asyncio.create_task(self._run(), name="vision-sync-poller")
        except Exception:  # noqa: BLE001 - 创建后台任务失败同样不得阻断 API
            logger.exception("vision 轮询器后台循环启动失败")
            self._stop = None
            self._task = None

    async def stop(self) -> None:
        """取消后台循环并等待其退出；可重复调用。"""
        task = self._task
        self._task = None
        stop = self._stop
        self._stop = None
        if stop is not None:
            stop.set()
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001 - 停止失败只记录，不影响关停流程
            logger.exception("vision 轮询器停止异常")

    async def _run(self) -> None:
        """周期循环：等待间隔或被要求停止，然后执行一次 ``tick``。"""
        stop = self._stop
        if stop is None:
            return
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._interval())
            except asyncio.TimeoutError:
                pass
            if stop.is_set():
                return
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 单轮异常不能杀掉轮询循环
                logger.exception("vision 轮询周期异常，等待下一轮")

    def _interval(self) -> float:
        try:
            interval = float(self.settings.vision_poll_interval_s)
        except (TypeError, ValueError):
            return _DEFAULT_INTERVAL_S
        return interval if interval > 0 else _DEFAULT_INTERVAL_S

    def _claim_ttl_s(self) -> float:
        try:
            ttl = float(getattr(self.settings, "vision_claim_ttl_s", _DEFAULT_CLAIM_TTL_S))
        except (TypeError, ValueError):
            return _DEFAULT_CLAIM_TTL_S
        return ttl if ttl > 0 else _DEFAULT_CLAIM_TTL_S

    # ------------------------------------------------------------------ claim
    def _claim_fresh(self, task: VisionTask, now: datetime) -> bool:
        if not task.claim_token or task.claimed_at is None:
            return False
        age = (now - _aware(task.claimed_at)).total_seconds()
        return age < self._claim_ttl_s()

    def _issue_claim(self, task: VisionTask, now: datetime) -> str:
        token = uuid.uuid4().hex
        task.claim_token = token
        task.claimed_at = now
        return token

    async def _apply_claim(
        self,
        session: Any,
        task: VisionTask,
        token: str,
        values: dict[str, Any],
        *,
        release: bool = True,
    ) -> bool:
        """仅当 claim_token 仍匹配时写回任务字段；不匹配时返回 False（no-op）。"""
        payload = dict(values)
        if release:
            payload["claim_token"] = None
            payload["claimed_at"] = None
        result = await session.execute(
            update(VisionTask)
            .where(VisionTask.id == task.id, VisionTask.claim_token == token)
            .values(**payload)
            .execution_options(synchronize_session=False)
        )
        await session.commit()
        if result.rowcount == 1:
            await session.refresh(task)
            return True
        return False

    async def _release_claim(self, session: Any, task_id: int, token: str) -> bool:
        result = await session.execute(
            update(VisionTask)
            .where(VisionTask.id == task_id, VisionTask.claim_token == token)
            .values(claim_token=None, claimed_at=None)
            .execution_options(synchronize_session=False)
        )
        await session.commit()
        return result.rowcount == 1

    # ------------------------------------------------------------------ tick
    async def tick(self) -> None:
        """扫描一次活动任务：每任务独立会话，单任务异常不影响其余任务。

        扫描阶段只取 ``(tenant_id, id, task_uid)`` 三元组；随后为每个任务打开
        新的 ``session_factory()`` 会话并加行锁重新加载，再写入本轮 claim_token。
        已有未过期 claim 的任务直接跳过，避免多 poller 重复请求远端。
        """
        await self._recover_dispatches()
        async with self.session_factory() as scan_session:
            rows = await VisionRepo(scan_session).list_active()
            targets = [(row.tenant_id, row.id, row.task_uid) for row in rows]

        for tenant_id, task_id, task_uid in targets:
            token = set_tenant_id(tenant_id)
            try:
                now = datetime.now(timezone.utc)
                async with self.session_factory() as session:
                    task = await VisionRepo(session).get_task_for_claim(
                        tenant_id, task_id
                    )
                    if task is None or task.status not in ("pending", "running"):
                        continue
                    if task.dispatch_pending:
                        # 未确认派发的任务由 _recover_dispatches 处理，先不 get_job。
                        continue
                    if self._claim_fresh(task, now):
                        continue
                    if self._timed_out(task, now):
                        claim_token = self._issue_claim(task, now)
                        task.last_polled_at = now
                        await session.commit()
                        await self._timeout(session, task, claim_token, now)
                        continue
                    if self._not_due(task, now):
                        continue
                    claim_token = self._issue_claim(task, now)
                    task.last_polled_at = now
                    await session.commit()
                    await self._sync_one(session, task, now, claim_token)
            except Exception:  # noqa: BLE001 - 单任务失败只丢弃本任务会话
                logger.exception(
                    "vision 轮询单任务异常 tenant_id=%s task_uid=%s",
                    tenant_id,
                    task_uid,
                )
            finally:
                reset_tenant_id(token)

    def delay_for(self, task: VisionTask) -> int:
        """下次轮询延迟（秒）：``min(interval * 2**failures, backoff_max)``。"""
        failures = int(task.poll_failures or 0)
        if failures < 0:
            failures = 0
        delay = self._interval() * (2**failures)
        return int(min(delay, float(self.settings.vision_poll_backoff_max_s)))

    def _timed_out(self, task: VisionTask, now: datetime) -> bool:
        # 以最近一次派发为超时起点：retry 会清 started_at 并刷新 dispatched_at，
        # 若仍用 created_at，创建超过 1800s 的旧任务会在重试后立刻被判超时。
        base = task.dispatched_at or task.created_at
        if base is None:
            return False
        return now - _aware(base) > timedelta(
            seconds=float(self.settings.vision_task_timeout_s)
        )

    def _not_due(self, task: VisionTask, now: datetime) -> bool:
        last = task.last_polled_at
        if last is None:
            return False
        return now < _aware(last) + timedelta(seconds=self.delay_for(task))

    # -------------------------------------------------------------- one task
    async def _sync_one(
        self, session: Any, task: VisionTask, now: datetime, claim_token: str
    ) -> None:
        """按远端状态更新单个任务；所有写回都绑定 claim_token。"""
        try:
            state = await self.client.get_job(task.task_uid)
        except VisionJobNotFound:
            await self._on_miss(session, task, claim_token, now)
            return
        except VisionServiceError as exc:
            await self._on_unreachable(session, task, exc, claim_token, now)
            return

        status = str(state.get("status") or "").strip().lower()
        if status == "completed":
            owned = await self._apply_claim(
                session,
                task,
                claim_token,
                {"poll_failures": 0, "poll_misses": 0},
                release=False,
            )
            if not owned:
                return
            await self._ingest(session, task, state, claim_token)
            return
        if status in _TERMINAL_REMOTE:
            values = self._remote_terminal_values(task, state, status, now)
            await self._apply_claim(session, task, claim_token, values)
            return

        # pending / running / queued：远端仍活跃，退避计数清零。
        values: dict[str, Any] = {
            "poll_failures": 0,
            "poll_misses": 0,
            "progress": _int_or_none(state.get("progress")) or 0,
            "error_code": None,
            "error_message": None,
        }
        if status in _RUNNING_REMOTE:
            values["status"] = "running"
            if task.started_at is None:
                values["started_at"] = now
        await self._apply_claim(session, task, claim_token, values)

    async def _on_miss(
        self,
        session: Any,
        task: VisionTask,
        claim_token: str,
        now: datetime,
    ) -> None:
        """远端 404：累计 poll_misses，连续 3 次判定任务丢失。"""
        misses = int(task.poll_misses or 0) + 1
        values: dict[str, Any] = {"poll_misses": misses}
        if misses >= _JOB_LOST_MISSES:
            logger.warning(
                "vision 任务连续 %s 次 404，标记丢失 task_uid=%s",
                misses,
                task.task_uid,
            )
            values.update(
                self._failed_values("vision_job_lost", "推理服务任务不存在", now)
            )
        await self._apply_claim(session, task, claim_token, values)

    async def _on_unreachable(
        self,
        session: Any,
        task: VisionTask,
        exc: VisionServiceError,
        claim_token: str,
        now: datetime,
    ) -> None:
        """网络/服务错误：累计 poll_failures，达到上限标记服务不可用。"""
        failures = int(task.poll_failures or 0) + 1
        values: dict[str, Any] = {"poll_failures": failures}
        limit = int(self.settings.vision_poll_max_failures)
        if failures >= limit:
            logger.warning(
                "vision 连续 %s 次不可达，标记服务不可用 task_uid=%s",
                failures,
                task.task_uid,
            )
            values.update(
                self._failed_values(
                    "vision_service_unavailable",
                    exc.message or "推理服务不可达",
                    now,
                )
            )
        await self._apply_claim(session, task, claim_token, values)

    async def _ingest(
        self,
        session: Any,
        task: VisionTask,
        state: dict[str, Any],
        claim_token: str,
    ) -> None:
        """远端 completed → 结果入库（内部提交并触发联动），最后释放声明。"""
        task_id = task.id
        try:
            await VisionResultService(session).ingest(task, state)
        except AppError as exc:
            # artifact 校验失败时 ingest 已把任务落 failed 并提交，这里只记录。
            logger.warning(
                "vision 结果入库失败 task_uid=%s error=%s",
                task.task_uid,
                type(exc).__name__,
            )
        finally:
            await self._release_claim(session, task_id, claim_token)

    # ---------------------------------------------------------------- 终态
    async def _timeout(
        self,
        session: Any,
        task: VisionTask,
        claim_token: str,
        now: datetime,
    ) -> None:
        """超时：先请求远端取消（失败只记日志），再落 failed(timeout)。"""
        try:
            await self.client.cancel_job(task.task_uid)
        except VisionServiceError as exc:
            logger.warning(
                "vision 超时取消请求失败 task_uid=%s error=%s",
                task.task_uid,
                type(exc).__name__,
            )
        logger.warning("vision 任务超时未完成 task_uid=%s", task.task_uid)
        await self._apply_claim(
            session,
            task,
            claim_token,
            self._failed_values("timeout", "任务超时未完成", now),
        )

    def _remote_terminal_values(
        self,
        task: VisionTask,
        state: dict[str, Any],
        status: str,
        now: datetime,
    ) -> dict[str, Any]:
        """复制远端 ``failed/cancelled`` 的错误码与消息。"""
        default_code = "cancelled" if status == "cancelled" else "vision_failed"
        code = state.get("error_code") or default_code
        message = state.get("error_message") or (
            "推理服务任务已取消" if status == "cancelled" else "推理服务任务失败"
        )
        return self._failed_values(str(code), str(message), now)

    @staticmethod
    def _failed_values(
        code: str,
        message: str | None,
        now: datetime,
    ) -> dict[str, Any]:
        text = (message or code).strip() or code
        return {
            "status": "failed",
            "error_code": code[:64],
            "error_message": text[:_ERROR_MESSAGE_LIMIT],
            "finished_at": now,
        }

    @staticmethod
    def _mark_failed(
        task: VisionTask,
        code: str,
        message: str | None,
        *,
        now: datetime | None = None,
    ) -> None:
        """兼容旧调用方：把失败字段直接写到 ORM 对象上。"""
        values = VisionSyncPoller._failed_values(
            code, message, now or datetime.now(timezone.utc)
        )
        for key, value in values.items():
            setattr(task, key, value)

    # ------------------------------------------------------------ 启动补派发
    async def _redispatch_pending(self) -> None:
        """``pending && dispatch_attempts == 0`` 的任务立即派发。

        每个任务独立会话并先写入 claim_token，多个 poller 同时启动也只有一个
        能真正调用 ``create_job``。
        """
        async with self.session_factory() as session:
            rows = await VisionRepo(session).pending_never_dispatched()
            pending = [(task.id, task.tenant_id, task.task_uid) for task in rows]
        for task_id, tenant_id, task_uid in pending:
            token = set_tenant_id(tenant_id)
            try:
                now = datetime.now(timezone.utc)
                async with self.session_factory() as session:
                    task = await VisionRepo(session).get_task_for_claim(
                        tenant_id, task_id
                    )
                    if (
                        task is None
                        or task.status != "pending"
                        or int(task.dispatch_attempts or 0) != 0
                        or task.dispatch_pending
                    ):
                        continue
                    if self._claim_fresh(task, now):
                        continue
                    claim_token = self._issue_claim(task, now)
                    await session.commit()
                    await self._dispatch(session, task, claim_token, now)
            except Exception:  # noqa: BLE001 - 单任务异常不阻断其余补派发
                logger.exception("vision 启动补派发异常 task_uid=%s", task_uid)
            finally:
                reset_tenant_id(token)

    # ------------------------------------------------------------ 派发恢复
    async def _recover_dispatches(self, now: datetime | None = None) -> None:
        """恢复 ``dispatch_pending`` 的任务：按退避重试，超过上限收敛失败。"""
        now = now or datetime.now(timezone.utc)
        async with self.session_factory() as session:
            rows = await VisionRepo(session).list_pending_dispatch()
            targets = [(task.tenant_id, task.id, task.task_uid) for task in rows]
        for tenant_id, task_id, task_uid in targets:
            token = set_tenant_id(tenant_id)
            try:
                async with self.session_factory() as session:
                    task = await VisionRepo(session).get_task_for_claim(
                        tenant_id, task_id
                    )
                    if (
                        task is None
                        or task.status != "pending"
                        or not task.dispatch_pending
                    ):
                        continue
                    if self._claim_fresh(task, now):
                        continue
                    attempts = int(task.dispatch_attempts or 0)
                    max_retries = int(getattr(self.settings, "vision_max_retries", 3))
                    if attempts >= max_retries:
                        claim_token = self._issue_claim(task, now)
                        await session.commit()
                        values = self._failed_values(
                            "vision_service_unavailable",
                            "派发重试已达上限",
                            now,
                        )
                        values["dispatch_pending"] = False
                        await self._apply_claim(session, task, claim_token, values)
                        continue
                    if not self._dispatch_due(task, now, attempts):
                        continue
                    claim_token = self._issue_claim(task, now)
                    await session.commit()
                    await self._dispatch(session, task, claim_token, now)
            except Exception:  # noqa: BLE001 - 单任务异常不阻断其余派发恢复
                logger.exception("vision 派发恢复异常 task_uid=%s", task_uid)
            finally:
                reset_tenant_id(token)

    def _dispatch_backoff_s(self, attempts: int) -> float:
        base = self._interval() * (2 ** max(0, attempts - 1))
        return float(min(base, float(self.settings.vision_poll_backoff_max_s)))

    def _dispatch_due(self, task: VisionTask, now: datetime, attempts: int) -> bool:
        if attempts <= 0 or task.dispatched_at is None:
            return True
        return now >= _aware(task.dispatched_at) + timedelta(
            seconds=self._dispatch_backoff_s(attempts)
        )

    async def _dispatch(
        self, session: Any, task: VisionTask, claim_token: str, now: datetime
    ) -> None:
        """调用 vision-service 创建任务；失败保留 dispatch_pending 等待退避重试。"""
        storage = VisionStorage(
            self.settings.vision_storage_root,
            max_upload_mb=self.settings.vision_max_upload_mb,
        )
        try:
            # DB 里是相对存储根的路径，派发前解析为绝对路径并校验仍在根内。
            video_path = str(storage.resolve(task.video_path))
        except (OSError, ValueError) as exc:
            logger.warning(
                "vision 补派发视频路径非法 task_uid=%s error=%s",
                task.task_uid,
                type(exc).__name__,
            )
            await self._release_claim(session, task.id, claim_token)
            return

        attempts = int(task.dispatch_attempts or 0) + 1
        owned = await self._apply_claim(
            session,
            task,
            claim_token,
            {
                "dispatch_pending": True,
                "dispatch_attempts": attempts,
                "dispatched_at": now,
            },
            release=False,
        )
        if not owned:
            return
        try:
            await self.client.create_job(
                task.task_uid,
                video_path,
                task.video_filename,
                task.video_sha256,
                float(task.conf_threshold),
                int(task.target_samples),
                int(task.frame_stride),
            )
        except VisionServiceError as exc:
            logger.warning(
                "vision 启动补派发失败 task_uid=%s error=%s",
                task.task_uid,
                type(exc).__name__,
            )
            max_retries = int(getattr(self.settings, "vision_max_retries", 3))
            values: dict[str, Any] = {"dispatch_pending": attempts < max_retries}
            if attempts >= max_retries:
                values.update(
                    self._failed_values(
                        "vision_service_unavailable",
                        exc.message or "推理服务不可达",
                        now,
                    )
                )
            await self._apply_claim(session, task, claim_token, values)
            return
        await self._apply_claim(
            session,
            task,
            claim_token,
            {
                "status": "pending",
                "dispatch_pending": False,
                "error_code": None,
                "error_message": None,
                "finished_at": None,
            },
        )


def _aware(value: datetime) -> datetime:
    """DB 读出的时间戳一律按 UTC 处理，避免 naive/aware 比较报错。"""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


__all__ = ["VisionSyncPoller"]
