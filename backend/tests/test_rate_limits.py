"""Rate limits on the auth and retrieval routes, and how a client is identified."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from app.api.dependencies import get_current_user, get_db
from app.core.config import get_settings
from app.core.middleware import client_ip
from app.main import app
from app.retrieval.exceptions import NoResultsError

RAILWAY_EDGE = "100.64.0.3"


def _request(peer: str, **headers: str) -> Request:
    raw = [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "client": (peer, 1234), "headers": raw})


@pytest.mark.parametrize(
    ("peer", "headers", "expected"),
    [
        # Through Railway's edge: the real client, whichever edge node connected.
        ("100.64.0.3", {"x_real_ip": "203.0.113.7"}, "203.0.113.7"),
        ("100.64.0.9", {"x_real_ip": "203.0.113.7"}, "203.0.113.7"),
        # X-Forwarded-For is never used, not even from the edge.
        ("100.64.0.3", {"x_real_ip": "203.0.113.7", "x_forwarded_for": "1.2.3.4"}, "203.0.113.7"),
        # Not through the edge: headers are the client's own claim, so ignore them.
        ("198.51.100.4", {"x_real_ip": "203.0.113.7", "x_forwarded_for": "1.2.3.4"}, "198.51.100.4"),
        # Missing or malformed header falls back to the peer.
        ("100.64.0.3", {}, "100.64.0.3"),
        ("100.64.0.3", {"x_real_ip": "not-an-ip"}, "100.64.0.3"),
        # IPv6 is limited per /64; IPv4 written as IPv6 is still IPv4.
        ("100.64.0.3", {"x_real_ip": "2001:db8:1:2:aaaa::1"}, "2001:db8:1:2::/64"),
        ("100.64.0.3", {"x_real_ip": "::ffff:203.0.113.7"}, "203.0.113.7"),
    ],
)
def test_client_ip(peer, headers, expected):
    assert client_ip(_request(peer, **headers)) == expected


@pytest.fixture
def limited_app(monkeypatch):
    """The app with tiny limits, no matching user and no retrieval results."""
    settings = get_settings()
    for name in ("login", "signup", "retrieve"):
        monkeypatch.setattr(settings, f"rate_limit_{name}", "2/minute")
    db = AsyncMock()
    db.scalar.return_value = None
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: SimpleNamespace(id="u1"))
    with patch("app.api.retrieve.run_retrieval_pipeline", side_effect=NoResultsError("none")), \
         patch("app.api.auth.hash_password", side_effect=RuntimeError("reached the handler")):
        yield app


async def _post(path: str, body: dict, ip: str, peer: str = RAILWAY_EDGE):
    transport = ASGITransport(app=app, client=(peer, 1234), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(path, json=body, headers={"x-real-ip": ip})


LOGIN = {"email": "a@example.com", "password": "wrong-password"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "body", "allowed_status"),
    [
        ("/auth/login", LOGIN, 401),
        ("/auth/signup", {**LOGIN, "name": "A"}, 500),
        ("/retrieve", {"query": "leave policy"}, 200),
    ],
)
async def test_route_is_limited_per_client(limited_app, path, body, allowed_status):
    statuses = [(await _post(path, body, "203.0.113.7")).status_code for _ in range(3)]
    assert statuses == [allowed_status, allowed_status, 429]
    # Another user behind the same edge proxy is unaffected.
    assert (await _post(path, body, "203.0.113.8")).status_code == allowed_status


@pytest.mark.asyncio
async def test_rotating_the_header_does_not_help_a_direct_client(limited_app):
    statuses = [
        (await _post("/auth/login", LOGIN, f"203.0.113.{i}", peer="198.51.100.4")).status_code
        for i in range(3)
    ]
    assert statuses == [401, 401, 429]


@pytest.mark.asyncio
async def test_limited_response_has_a_readable_detail(limited_app):
    for _ in range(2):
        await _post("/auth/login", LOGIN, "203.0.113.7")
    response = await _post("/auth/login", LOGIN, "203.0.113.7")
    assert response.json()["detail"].startswith("Too many requests")
    assert response.headers["retry-after"] == "60"
