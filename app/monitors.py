from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import CurrentUser
from app.checks import accept_changes, latest_contract, monitor_lock, run_check
from app.config import settings
from app.db import Check, Contract, Drift, Monitor, Session, now
from app.engine.codegen import to_pydantic
from app.engine.schema import to_json_schema
from app.events import broker
from app.fetcher import DEMO_RELEASES, DEMO_URL, validate_url

router = APIRouter(prefix="/api", tags=["monitors"])


class MonitorIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=80)
    url: Annotated[str, Field(max_length=2000), AfterValidator(validate_url)]
    interval_seconds: int = Field(default=300, ge=30, le=86_400)
    learning_checks: int = Field(default=3, ge=1, le=20)


class MonitorPatch(BaseModel):
    enabled: bool


class Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class MonitorOut(Out):
    id: int
    name: str
    url: str
    interval_seconds: int
    learning_checks: int
    samples_learned: int
    enabled: bool
    state: Literal["learning", "healthy", "safe", "risky", "breaking", "down"]
    last_error: str | None
    last_checked_at: datetime | None


class DriftOut(Out):
    id: int
    kind: str
    severity: str
    path: str
    message: str
    before: str
    after: str
    status: str
    times_seen: int
    first_seen_at: datetime
    last_seen_at: datetime


class CheckOut(Out):
    id: int
    ok: bool
    status_code: int | None
    latency_ms: int | None
    changes: int
    error: str | None
    created_at: datetime


class ContractOut(Out):
    major: int
    minor: int
    note: str
    created_at: datetime


class MonitorDetail(MonitorOut):
    demo_release: str | None
    shape: dict[str, Any] | None
    contracts: list[ContractOut]
    drifts: list[DriftOut]
    checks: list[CheckOut]


async def owned(session: AsyncSession, user: CurrentUser, monitor_id: int) -> Monitor:
    monitor = await session.get(Monitor, monitor_id)
    # 404 rather than 403, so ids that belong to other people stay unknown.
    if monitor is None or monitor.user_id != user.id:
        raise HTTPException(404, "Monitor not found")
    return monitor


async def _detail(session: AsyncSession, monitor: Monitor) -> MonitorDetail:
    async def newest(model, limit: int):
        query = select(model).where(model.monitor_id == monitor.id).order_by(model.id.desc()).limit(limit)
        return list(await session.scalars(query))

    contract = await latest_contract(session, monitor.id)
    open_first = (
        select(Drift)
        .where(Drift.monitor_id == monitor.id)
        .order_by((Drift.status == "open").desc(), Drift.id.desc())
        .limit(100)
    )
    return MonitorDetail(
        **MonitorOut.model_validate(monitor).model_dump(),
        demo_release=DEMO_RELEASES[monitor.demo_stage] if monitor.url == DEMO_URL else None,
        shape=contract.shape if contract else None,
        contracts=[ContractOut.model_validate(c) for c in await newest(Contract, 20)],
        drifts=[DriftOut.model_validate(d) for d in await session.scalars(open_first)],
        checks=[CheckOut.model_validate(c) for c in await newest(Check, 60)],
    )


@router.get("/monitors")
async def list_monitors(user: CurrentUser) -> list[MonitorOut]:
    async with Session() as session:
        found = await session.scalars(select(Monitor).where(Monitor.user_id == user.id).order_by(Monitor.id))
        return [MonitorOut.model_validate(monitor) for monitor in found]


@router.post("/monitors", status_code=201)
async def create_monitor(body: MonitorIn, user: CurrentUser) -> MonitorOut:
    async with Session() as session, session.begin():
        count = await session.scalar(select(func.count()).select_from(Monitor).where(Monitor.user_id == user.id))
        if count >= settings.max_monitors_per_user:
            raise HTTPException(409, f"You can have up to {settings.max_monitors_per_user} monitors")
        monitor = Monitor(user_id=user.id, **body.model_dump())
        session.add(monitor)
        await session.flush()
        return MonitorOut.model_validate(monitor)


@router.get("/monitors/{monitor_id}")
async def get_monitor(monitor_id: int, user: CurrentUser) -> MonitorDetail:
    async with Session() as session:
        return await _detail(session, await owned(session, user, monitor_id))


@router.patch("/monitors/{monitor_id}")
async def update_monitor(monitor_id: int, body: MonitorPatch, user: CurrentUser) -> MonitorOut:
    async with Session() as session, session.begin():
        monitor = await owned(session, user, monitor_id)
        monitor.enabled = body.enabled
        if body.enabled:
            monitor.next_check_at = now()
        return MonitorOut.model_validate(monitor)


@router.delete("/monitors/{monitor_id}", status_code=204)
async def delete_monitor(monitor_id: int, user: CurrentUser) -> None:
    async with Session() as session, session.begin():
        await owned(session, user, monitor_id)
        await session.execute(delete(Monitor).where(Monitor.id == monitor_id))


@router.post("/monitors/{monitor_id}/check")
async def check_now(monitor_id: int, user: CurrentUser) -> MonitorDetail:
    async with Session() as session:
        await owned(session, user, monitor_id)
    if monitor_lock(monitor_id).locked():
        raise HTTPException(409, "A check is already running")
    await run_check(monitor_id)
    return await get_monitor(monitor_id, user)


@router.post("/monitors/{monitor_id}/accept")
async def accept(monitor_id: int, user: CurrentUser) -> MonitorDetail:
    async with Session() as session:
        await owned(session, user, monitor_id)
    if not await accept_changes(monitor_id):
        raise HTTPException(409, "There are no open changes to accept")
    return await get_monitor(monitor_id, user)


@router.post("/monitors/{monitor_id}/demo-release")
async def demo_release(monitor_id: int, user: CurrentUser) -> MonitorDetail:
    """Move the built-in demo API to its next release, then check it."""
    async with Session() as session, session.begin():
        monitor = await owned(session, user, monitor_id)
        if monitor.url != DEMO_URL:
            raise HTTPException(409, "Only the demo API can do this")
        monitor.demo_stage = (monitor.demo_stage + 1) % len(DEMO_RELEASES)
    await run_check(monitor_id)
    return await get_monitor(monitor_id, user)


@router.get("/monitors/{monitor_id}/export/{kind}")
async def export(monitor_id: int, kind: Literal["pydantic", "json-schema"], user: CurrentUser):
    async with Session() as session:
        monitor = await owned(session, user, monitor_id)
        contract = await latest_contract(session, monitor_id)
    if contract is None:
        raise HTTPException(409, "Nothing learned yet. Wait for the first successful check.")
    if kind == "pydantic":
        return PlainTextResponse(to_pydantic(contract.shape, monitor.name))
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": monitor.name,
        **to_json_schema(contract.shape),
    }


@router.get("/events")
async def events(user: CurrentUser) -> StreamingResponse:
    return StreamingResponse(
        broker.stream(user.id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
