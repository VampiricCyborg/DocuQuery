"""
Production middleware:
  - SecurityHeadersMiddleware  — adds standard HTTP security headers
  - configure_rate_limiter()   — wires slowapi onto the FastAPI app
"""

from __future__ import annotations

from ipaddress import IPv6Address, ip_address, ip_network

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded

from app.core.config import get_settings


def client_ip(request: Request) -> str:
    """
    The address a request is rate limited under.

    Behind Railway the TCP peer is always the edge proxy, so keying on it puts every
    user in one bucket. The edge reports the real client in X-Real-IP, which is
    believed only when the peer is itself a trusted proxy: a client that reaches the
    app some other way cannot pick its own bucket by sending the header.

    X-Forwarded-For is never read. Clients can send one of their own, and which entry
    to believe depends on how many proxies appended to it.
    """
    peer = request.client.host if request.client else ""
    try:
        address = ip_address(peer)
    except ValueError:
        return peer or "unknown"

    if any(address in network for network in get_settings().trusted_proxy_network_list):
        try:
            address = ip_address(request.headers.get("x-real-ip", "").strip())
        except ValueError:
            pass  # missing or malformed: fall back to the proxy's shared bucket

    if isinstance(address, IPv6Address):
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        # One IPv6 customer controls a whole /64, so limit the network, not the address.
        return str(ip_network((address, 64), strict=False))
    return str(address)


limiter = Limiter(key_func=client_ip)


def _rate_limited(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """429 in the same {"detail": ...} shape as every other API error."""
    return JSONResponse(
        status_code=429,
        content={"detail": "Too many requests. Please wait a moment and try again."},
        headers={"Retry-After": str(exc.limit.limit.get_expiry())},
    )


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        if not response.headers.get("Cache-Control"):
            response.headers["Cache-Control"] = "no-store"
        return response


def configure_rate_limiter(app) -> None:
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limited)
