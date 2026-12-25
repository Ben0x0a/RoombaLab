"""Who may use the web interface, and from which pages: host name, login, cross-site requests, response headers.

Used by: roombalab.server (middleware around every route).
Uses: starlette, roombalab.config (WEB_USER, WEB_PASSWORD, ALLOWED_HOSTS).

The interface drives a robot and gives access to the whole database, so three separate risks are handled:
- another device on the network: login (HTTP Basic), when WEB_PASSWORD is set;
- another web page open in the user's browser, which can send requests to this address with the saved login: a request
  that changes something must be JSON and come from this same site;
- a foreign host name pointed at this address (DNS rebinding), which would make that page "the same site": only
  localhost, plain IP addresses and ALLOWED_HOSTS are answered.
"""

import base64
import binascii
import hmac
import ipaddress
import logging
from urllib.parse import urlsplit

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse

from roombalab import config

_LOG = logging.getLogger(__name__)
HEALTH_PATH = "/api/health"  # no login: read by the container's health check and by outside monitors; holds no robot data
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
RESPONSE_HEADERS = {
    # Scripts from this server only: a value sent by the robot can never run as code in the page.
    "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                               "object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def _host_allowed(host_header: str) -> bool:
    try:
        name = (urlsplit(f"//{host_header}").hostname or "").lower()
    except ValueError:
        return False
    if name == "localhost" or name in config.ALLOWED_HOSTS:
        return True
    try:
        ipaddress.ip_address(name)  # an address cannot be pointed elsewhere, unlike a name
        return True
    except ValueError:
        return False


def _logged_in(authorization: str) -> bool:
    scheme, _, encoded = authorization.partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        given = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return False
    # Compared in constant time, so that response times do not reveal the password letter by letter.
    return hmac.compare_digest(given, f"{config.WEB_USER}:{config.WEB_PASSWORD}".encode())


def _same_site(request: Request) -> bool:
    """Browsers always send Origin with a cross-site POST; a request without one does not come from a web page."""
    origin = request.headers.get("origin")
    if origin is None:
        return True
    return urlsplit(origin).netloc.lower() == request.headers.get("host", "").lower()


def _refusal(request: Request) -> JSONResponse | None:
    if not _host_allowed(request.headers.get("host", "")):
        return JSONResponse({"error": "unknown host name: use the IP address, or add the name to ALLOWED_HOSTS"}, 400)
    authorization = request.headers.get("authorization", "")
    if config.WEB_PASSWORD and request.url.path != HEALTH_PATH and not _logged_in(authorization):
        error = "login required"
        if authorization:
            # The browser only opens its login window again, without a reason: the log and the page behind it give one.
            # Never the user that was typed: people type their password in the wrong field.
            error = "wrong user or password"
            _LOG.warning("Login refused: wrong user or password")
        return JSONResponse({"error": error}, 401, headers={"WWW-Authenticate": 'Basic realm="RoombaLab", charset="UTF-8"'})
    if request.method not in SAFE_METHODS:
        if not _same_site(request):
            return JSONResponse({"error": "request sent from another site"}, 403)
        # A page of another site cannot send this content type without asking this server first, which refuses.
        if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            return JSONResponse({"error": "Content-Type must be application/json"}, 415)
    return None


class AccessControl:
    """ASGI middleware (not BaseHTTPMiddleware, which would sit between long downloads and the client)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(RESPONSE_HEADERS)
            await send(message)

        return await (_refusal(Request(scope)) or self.app)(scope, receive, send_with_headers)
