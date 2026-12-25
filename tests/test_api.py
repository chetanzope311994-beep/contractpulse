import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app import checks, fetcher
from app.auth import limiter
from app.db import Check, Contract, Monitor, Session, now
from app.fetcher import Fetched, FetchError

URL = "https://api.example.com/things"


def add(client, url=URL, learning=1):
    response = client.post("/api/monitors", json={"name": "Orders API", "url": url, "learning_checks": learning})
    assert response.status_code == 201, response.text
    return response.json()["id"]


@pytest.fixture
def api(monkeypatch):
    """Replace the network with a payload each test controls."""
    state = {"payload": {"id": 1, "name": "x"}}

    async def fake_fetch(url, demo_stage=0):
        if isinstance(state["payload"], Exception):
            raise state["payload"]
        return Fetched(state["payload"], 200, 12)

    monkeypatch.setattr(checks, "fetch", fake_fetch)
    return state


def check(client, monitor_id):
    response = client.post(f"/api/monitors/{monitor_id}/check")
    assert response.status_code == 200, response.text
    return response.json()


def open_kinds(detail):
    return {(d["kind"], d["path"]) for d in detail["drifts"] if d["status"] == "open"}


# --- accounts ---------------------------------------------------------------


def test_login_flow(client):
    email = client.get("/api/auth/me").json()["email"]
    assert client.post("/api/auth/logout").status_code == 204
    assert client.get("/api/auth/me").status_code == 401
    wrong = client.post("/api/auth/login", json={"email": email, "password": "wrong password"})
    assert wrong.status_code == 401
    right = client.post("/api/auth/login", json={"email": email.upper(), "password": "correct horse"})
    assert right.status_code == 200
    cookie = right.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie


def test_duplicate_email_is_rejected(client):
    email = client.get("/api/auth/me").json()["email"]
    again = client.post("/api/auth/register", json={"email": email, "password": "correct horse"})
    assert again.status_code == 409


def test_repeated_failed_logins_are_blocked(client):
    body = {"email": "target@example.com", "password": "wrong password"}
    codes = [client.post("/api/auth/login", json=body).status_code for _ in range(limiter.limit + 1)]
    assert codes == [401] * limiter.limit + [429]


def test_tampered_session_is_rejected(client):
    client.cookies.clear()
    client.cookies.set("pulse_session", "not.a.token")
    assert client.get("/api/monitors").status_code == 401


def test_users_cannot_see_each_others_monitors(client):
    monitor_id = add(client)
    client.cookies.clear()
    client.post("/api/auth/register", json={"email": "other@example.com", "password": "correct horse"})
    assert client.get("/api/monitors").json() == []
    for method, path in [
        ("GET", ""), ("DELETE", ""), ("POST", "/check"), ("POST", "/accept"),
        ("POST", "/demo-release"), ("GET", "/export/pydantic"),
    ]:
        assert client.request(method, f"/api/monitors/{monitor_id}{path}").status_code == 404
    assert client.patch(f"/api/monitors/{monitor_id}", json={"enabled": False}).status_code == 404


# --- monitoring -------------------------------------------------------------


def test_learns_first_then_reports_and_accepts(client, api):
    monitor_id = add(client, learning=2)
    assert check(client, monitor_id)["state"] == "learning"
    api["payload"] = {"id": 2}
    learned = check(client, monitor_id)
    assert learned["state"] == "healthy"
    assert learned["shape"]["props"]["name"]["required"] is False

    api["payload"] = {"id": "2"}
    drifted = check(client, monitor_id)
    assert drifted["state"] == "breaking"
    assert open_kinds(drifted) == {("type_changed", "id")}

    accepted = client.post(f"/api/monitors/{monitor_id}/accept").json()
    assert accepted["state"] == "healthy"
    assert (accepted["contracts"][0]["major"], accepted["contracts"][0]["minor"]) == (2, 0)
    assert check(client, monitor_id)["state"] == "healthy"
    assert client.post(f"/api/monitors/{monitor_id}/accept").status_code == 409


def test_same_change_is_recorded_once_and_closes_itself(client, api):
    original = api["payload"]
    monitor_id = add(client)
    check(client, monitor_id)
    api["payload"] = {"id": 1}
    check(client, monitor_id)
    drifts = check(client, monitor_id)["drifts"]
    assert [(d["times_seen"], d["status"]) for d in drifts] == [(2, "open")]

    api["payload"] = original
    assert check(client, monitor_id)["state"] == "breaking"  # one clean check is not proof
    recovered = check(client, monitor_id)
    assert recovered["state"] == "healthy"
    assert recovered["drifts"][0]["status"] == "resolved"


def test_outage_is_not_a_contract_change(client, api):
    monitor_id = add(client)
    check(client, monitor_id)
    api["payload"] = FetchError("The API answered with HTTP 503", 503, 5)
    down = check(client, monitor_id)
    assert (down["state"], down["last_error"], down["drifts"]) == ("down", "The API answered with HTTP 503", [])
    api["payload"] = {"id": 1, "name": "x"}
    assert check(client, monitor_id)["state"] == "healthy"


def test_demo_walks_through_every_severity(client):
    monitor_id = add(client, url="demo://orders", learning=2)
    check(client, monitor_id)
    assert check(client, monitor_id)["state"] == "healthy"
    states = [client.post(f"/api/monitors/{monitor_id}/demo-release").json() for _ in range(3)]
    assert [s["state"] for s in states] == ["safe", "risky", "breaking"]
    assert ("field_renamed", "orders[].customer.email") in open_kinds(states[-1])


def test_exports(client, api):
    monitor_id = add(client)
    assert client.get(f"/api/monitors/{monitor_id}/export/pydantic").status_code == 409
    check(client, monitor_id)
    assert "class OrdersAPI(BaseModel)" in client.get(f"/api/monitors/{monitor_id}/export/pydantic").text
    assert client.get(f"/api/monitors/{monitor_id}/export/json-schema").json()["required"] == ["id", "name"]


def test_delete_removes_history(client, api):
    monitor_id = add(client)
    check(client, monitor_id)
    assert client.delete(f"/api/monitors/{monitor_id}").status_code == 204

    async def rows():
        async with Session() as session:
            return [
                await session.scalar(select(func.count()).select_from(t).where(t.monitor_id == monitor_id))
                for t in (Check, Contract)
            ]

    assert client.portal.call(rows) == [0, 0]


def test_scheduler_runs_due_checks_together(client, api):
    ids = [add(client) for _ in range(12)]
    paused = ids.pop()
    client.patch(f"/api/monitors/{paused}", json={"enabled": False})

    async def run():
        task = asyncio.create_task(checks.scheduler())
        try:
            async with asyncio.timeout(10):
                while True:
                    async with Session() as session:
                        found = {m.id: m for m in await session.scalars(select(Monitor).where(Monitor.id.in_(ids)))}
                    if all(m.last_checked_at for m in found.values()):
                        break
                    await asyncio.sleep(0.05)
        finally:
            task.cancel()
        async with Session() as session:
            return found, await session.get(Monitor, paused)

    found, skipped = client.portal.call(run)
    assert all(m.next_check_at > now() + timedelta(minutes=4) for m in found.values())
    assert skipped.last_checked_at is None


# --- fetching ---------------------------------------------------------------


@pytest.mark.parametrize("url", ["ftp://example.com", "example.com", "http://", "https://user:pw@example.com", "file:///x"])
def test_bad_urls_are_rejected(client, url):
    assert client.post("/api/monitors", json={"name": "x", "url": url}).status_code == 422


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "0.0.0.0", "::1", "fd00::1", "::ffff:127.0.0.1"],
)
def test_private_addresses_are_blocked(address):
    assert not fetcher.is_public(address)


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://localhost/", "http://2130706433/", "http://[::1]/"])
def test_private_hosts_are_never_contacted(url, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("tried to connect")

    monkeypatch.setattr(fetcher.httpx, "AsyncClient", no_network)
    with pytest.raises(FetchError):
        asyncio.run(fetcher.fetch(url))


def test_host_with_any_private_address_is_blocked(monkeypatch):
    async def run():
        async def resolve(*args, **kwargs):
            return [(0, 0, 0, "", ("93.184.216.34", 443)), (0, 0, 0, "", ("10.0.0.1", 443))]

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
        await fetcher.resolve_public("mixed.example", 443)

    with pytest.raises(FetchError, match="private network"):
        asyncio.run(run())


def test_oversized_and_redirecting_responses_fail(monkeypatch):
    async def public(host, port):
        return "93.184.216.34"

    def answer(request):
        assert request.url.host == "93.184.216.34"
        assert request.headers["host"] == "api.example.com"
        if request.url.path == "/big":
            return fetcher.httpx.Response(200, content=b"x" * (fetcher.settings.max_response_bytes + 1))
        if request.url.path == "/moved":
            return fetcher.httpx.Response(302, headers={"location": "http://127.0.0.1/"})
        return fetcher.httpx.Response(200, json={"ok": True})

    real = fetcher.httpx.AsyncClient
    monkeypatch.setattr(fetcher, "resolve_public", public)
    monkeypatch.setattr(
        fetcher.httpx, "AsyncClient", lambda **kw: real(transport=fetcher.httpx.MockTransport(answer), **kw)
    )
    assert asyncio.run(fetcher.fetch("https://api.example.com/ok")).payload == {"ok": True}
    with pytest.raises(FetchError, match="too large"):
        asyncio.run(fetcher.fetch("https://api.example.com/big"))
    with pytest.raises(FetchError, match="redirects"):
        asyncio.run(fetcher.fetch("https://api.example.com/moved"))


def test_event_stream_delivers_only_to_its_user():
    async def run():
        broker = checks.broker.__class__()
        stream = broker.stream(1)
        await anext(stream)
        broker.publish(2, monitor_id=20)
        broker.publish(1, monitor_id=10)
        message = await anext(stream)
        await stream.aclose()
        return message, dict(broker.subscribers)

    message, left = asyncio.run(run())
    assert '"monitor_id": 10' in message
    assert left == {}
