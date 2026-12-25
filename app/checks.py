"""Run checks, record what changed, and decide each monitor's state."""

import asyncio
import logging
from datetime import timedelta
from weakref import WeakValueDictionary

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import Check, Contract, Drift, Monitor, Session, now
from app.engine.diff import BREAKING, SEVERITY_RANK, Change, adopt, diff
from app.engine.schema import Shape, infer, merge
from app.events import broker
from app.fetcher import Fetched, FetchError, fetch

log = logging.getLogger("contractpulse")

# A change closes itself only after this many checks in a row without it, so an
# API that flips between two versions during a rollout does not flood the log.
CLEAN_CHECKS_TO_RESOLVE = 2
MAX_BACKOFF = 4

_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()


def monitor_lock(monitor_id: int) -> asyncio.Lock:
    """One lock per monitor, shared by scheduled checks and user actions."""
    lock = _locks.get(monitor_id)
    if lock is None:
        lock = _locks[monitor_id] = asyncio.Lock()
    return lock


async def latest_contract(session: AsyncSession, monitor_id: int) -> Contract | None:
    query = select(Contract).where(Contract.monitor_id == monitor_id)
    return await session.scalar(query.order_by(Contract.major.desc(), Contract.minor.desc()).limit(1))


async def open_drifts(session: AsyncSession, monitor_id: int) -> list[Drift]:
    query = select(Drift).where(Drift.monitor_id == monitor_id, Drift.status == "open")
    return list(await session.scalars(query))


def worst(severities) -> str:
    return max(severities, key=SEVERITY_RANK.__getitem__, default="healthy")


async def _record_changes(session: AsyncSession, monitor: Monitor, changes: list[Change]) -> str:
    existing = {drift.fingerprint: drift for drift in await open_drifts(session, monitor.id)}
    current = {change.fingerprint: change for change in changes}
    still_open = [change.severity for change in current.values()]

    for fingerprint, change in current.items():
        if drift := existing.get(fingerprint):
            drift.times_seen += 1
            drift.clean_checks = 0
            drift.last_seen_at = now()
        else:
            session.add(
                Drift(
                    monitor_id=monitor.id,
                    kind=change.kind,
                    severity=change.severity,
                    path=change.path,
                    message=change.message,
                    before=change.before,
                    after=change.after,
                    fingerprint=fingerprint,
                )
            )
    for fingerprint, drift in existing.items():
        if fingerprint not in current:
            drift.clean_checks += 1
            if drift.clean_checks >= CLEAN_CHECKS_TO_RESOLVE:
                drift.status = "resolved"
            else:
                still_open.append(drift.severity)
    return worst(still_open)


async def _apply(session: AsyncSession, monitor: Monitor, shape: Shape) -> int:
    contract = await latest_contract(session, monitor.id)
    monitor.last_seen = shape
    if monitor.samples_learned < monitor.learning_checks:
        if contract is None:
            session.add(Contract(monitor_id=monitor.id, shape=shape))
        else:
            contract.shape = merge(contract.shape, shape)
        monitor.samples_learned += 1
        monitor.state = "healthy" if monitor.samples_learned == monitor.learning_checks else "learning"
        return 0
    changes = diff(contract.shape, shape)
    monitor.state = await _record_changes(session, monitor, changes)
    return len(changes)


async def run_check(monitor_id: int) -> None:
    async with monitor_lock(monitor_id):
        async with Session() as session:
            monitor = await session.get(Monitor, monitor_id)
        if monitor is None:
            return

        # No session is open here: a slow API must not hold the database.
        result: Fetched | FetchError
        try:
            result = await fetch(monitor.url, monitor.demo_stage)
        except FetchError as error:
            result = error

        async with Session() as session, session.begin():
            monitor = await session.get(Monitor, monitor_id)
            if monitor is None:  # deleted while we were waiting
                return
            check = Check(
                monitor_id=monitor_id,
                ok=isinstance(result, Fetched),
                status_code=result.status_code,
                latency_ms=result.latency_ms,
            )
            if isinstance(result, Fetched):
                check.changes = await _apply(session, monitor, infer(result.payload))
                monitor.failures, monitor.last_error = 0, None
            else:
                check.error = monitor.last_error = str(result)
                monitor.failures += 1
                monitor.state = "down"
            session.add(check)

            backoff = 2 ** min(max(monitor.failures - 1, 0), MAX_BACKOFF)
            monitor.last_checked_at = now()
            monitor.next_check_at = now() + timedelta(seconds=monitor.interval_seconds * backoff)
            await session.flush()

            newest = (
                select(Check.id)
                .where(Check.monitor_id == monitor_id)
                .order_by(Check.id.desc())
                .limit(settings.checks_kept_per_monitor)
            )
            await session.execute(delete(Check).where(Check.monitor_id == monitor_id, Check.id.not_in(newest)))
            user_id, state = monitor.user_id, monitor.state
        broker.publish(user_id, monitor_id=monitor_id, state=state)


async def accept_changes(monitor_id: int) -> bool:
    """Make the last response the new contract. Returns False if nothing is open."""
    async with monitor_lock(monitor_id):
        async with Session() as session, session.begin():
            monitor = await session.get(Monitor, monitor_id)
            contract = await latest_contract(session, monitor_id)
            drifts = await open_drifts(session, monitor_id)
            if monitor is None or contract is None or not drifts:
                return False
            breaking = any(drift.severity == BREAKING for drift in drifts)
            session.add(
                Contract(
                    monitor_id=monitor_id,
                    major=contract.major + breaking,
                    minor=0 if breaking else contract.minor + 1,
                    shape=adopt(contract.shape, monitor.last_seen),
                    note=f"Accepted {len(drifts)} change{'s' if len(drifts) != 1 else ''}",
                )
            )
            for drift in drifts:
                drift.status = "accepted"
            if monitor.state != "down":
                monitor.state = "healthy"
            user_id, state = monitor.user_id, monitor.state
        broker.publish(user_id, monitor_id=monitor_id, state=state)
        return True


async def scheduler() -> None:
    """Start every due check, at most ``max_concurrent_checks`` at a time."""
    slots = asyncio.Semaphore(settings.max_concurrent_checks)
    running: dict[int, asyncio.Task] = {}

    async def guarded(monitor_id: int) -> None:
        async with slots:
            try:
                await run_check(monitor_id)
            except Exception:
                log.exception("Check failed for monitor %s", monitor_id)

    try:
        while True:
            try:
                async with Session() as session:
                    due = select(Monitor.id).where(Monitor.enabled, Monitor.next_check_at <= now())
                    monitor_ids = list(await session.scalars(due))
                for monitor_id in monitor_ids:
                    if monitor_id not in running:
                        task = asyncio.create_task(guarded(monitor_id))
                        running[monitor_id] = task
                        task.add_done_callback(lambda _, key=monitor_id: running.pop(key, None))
            except Exception:
                log.exception("Scheduler could not read due monitors")
            await asyncio.sleep(1)
    finally:
        tasks = list(running.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
