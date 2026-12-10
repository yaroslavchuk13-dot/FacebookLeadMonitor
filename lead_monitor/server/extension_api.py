"""Local HTTP API for the Chrome extension.

Listens only on 127.0.0.1. Every /api/* request must carry the shared token
in the X-Extension-Token header. The whole app is started by `python -m lead_monitor`.
"""

import hmac
import json
import logging
import socket
from collections.abc import Awaitable, Callable

from aiohttp import web
from pydantic import ValidationError

from lead_monitor.core.models import ExtensionAlert, FacebookPost
from lead_monitor.core.state import MonitorState
from lead_monitor.scam.rules import ProfileSignals
from lead_monitor.scam.service import ScamChecker

log = logging.getLogger(__name__)

HOST = "127.0.0.1"
TOKEN_HEADER = "X-Extension-Token"
MAX_POSTS_PER_REQUEST = 100
MAX_BODY_BYTES = 2_000_000

# Returns the links of posts whose full text the extension should read on the post's own page.
PostSink = Callable[[list[FacebookPost]], Awaitable[list[str] | None]]
AlertSink = Callable[[ExtensionAlert], Awaitable[None]]

TOKEN_KEY = web.AppKey("token", str)
SINK_KEY = web.AppKey("sink", PostSink)
ALERT_SINK_KEY = web.AppKey("alert_sink", AlertSink)
STATE_KEY = web.AppKey("state", MonitorState)
SCAM_KEY = web.AppKey("scam_checker", object)  # ScamChecker | None


async def log_sink(posts: list[FacebookPost]) -> None:
    for post in posts:
        preview = post.text[:80].replace("\n", " ")
        log.info("Post | group=%s | %s | %s", post.group_id, post.post_url, preview)


async def log_alert_sink(alert: ExtensionAlert) -> None:
    level = logging.INFO if alert.kind in ("started", "stopped") else logging.WARNING
    log.log(
        level,
        "ALERT from extension | %s | group=%s | stopped=%s | %s",
        alert.kind, alert.group_id, alert.stopped, alert.message,
    )


@web.middleware
async def auth_middleware(
    request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
) -> web.StreamResponse:
    if request.path.startswith("/api/"):
        given = request.headers.get(TOKEN_HEADER, "")
        expected = request.app[TOKEN_KEY]
        if not hmac.compare_digest(given.encode(), expected.encode()):
            log.warning("Rejected request to %s: bad or missing token", request.path)
            return web.json_response({"error": "unauthorized"}, status=401)
        request.app[STATE_KEY].touch()  # the extension is alive
    return await handler(request)


async def health(_request: web.Request) -> web.Response:
    return web.json_response({"status": "ok"})


async def control(request: web.Request) -> web.Response:
    """Polled by the extension before every visit: pause flag and the next profile to check."""
    state = request.app[STATE_KEY]
    state.extension_running = True  # it asks -> it is monitoring
    checker = request.app[SCAM_KEY]
    paused = state.is_paused()
    task = None if paused or checker is None else await checker.next_task()
    return web.json_response({"paused": paused, "profile_check": task})


async def receive_profile_result(request: web.Request) -> web.Response:
    checker = request.app[SCAM_KEY]
    if checker is None:
        return web.json_response({"error": "scam check disabled"}, status=404)
    try:
        body = await request.json()
        check_id = int(body["check_id"])
        profile = ProfileSignals.model_validate(body.get("profile") or {})
    except (json.JSONDecodeError, UnicodeDecodeError, KeyError, TypeError, ValueError, ValidationError):
        return web.json_response({"error": "invalid profile result"}, status=400)
    accepted = await checker.complete(check_id, profile)
    return web.json_response({"ok": accepted})


async def receive_posts(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return web.json_response({"error": "invalid JSON"}, status=400)

    items = body.get("posts") if isinstance(body, dict) else None
    if not isinstance(items, list):
        return web.json_response({"error": "'posts' must be a list"}, status=400)
    if len(items) > MAX_POSTS_PER_REQUEST:
        return web.json_response({"error": "too many posts"}, status=400)

    accepted: list[FacebookPost] = []
    rejected = 0
    for index, item in enumerate(items):
        try:
            accepted.append(FacebookPost.model_validate(item))
        except ValidationError as exc:
            rejected += 1
            # Log only field names, not values (they may contain personal data).
            fields = sorted({".".join(map(str, e["loc"])) for e in exc.errors()})
            log.warning("Rejected post #%d: invalid fields %s", index, fields)

    full_text = (await request.app[SINK_KEY](accepted) if accepted else None) or []
    log.info("Received %d posts (%d rejected)", len(accepted), rejected)
    return web.json_response({"accepted": len(accepted), "rejected": rejected, "full_text": full_text})


async def receive_alert(request: web.Request) -> web.Response:
    try:
        alert = ExtensionAlert.model_validate(await request.json())
    except (json.JSONDecodeError, UnicodeDecodeError, ValidationError):
        return web.json_response({"error": "invalid alert"}, status=400)
    await request.app[ALERT_SINK_KEY](alert)
    return web.json_response({"ok": True})


def create_app(
    token: str,
    sink: PostSink = log_sink,
    alert_sink: AlertSink = log_alert_sink,
    state: MonitorState | None = None,
    scam_checker: ScamChecker | None = None,
) -> web.Application:
    if not token:
        raise ValueError("Extension token must not be empty")
    app = web.Application(middlewares=[auth_middleware], client_max_size=MAX_BODY_BYTES)
    app[TOKEN_KEY] = token
    app[SINK_KEY] = sink
    app[ALERT_SINK_KEY] = alert_sink
    app[STATE_KEY] = state if state is not None else MonitorState()
    app[SCAM_KEY] = scam_checker
    app.router.add_get("/health", health)
    app.router.add_get("/api/control", control)
    app.router.add_post("/api/posts", receive_posts)
    app.router.add_post("/api/alert", receive_alert)
    app.router.add_post("/api/profile_result", receive_profile_result)
    return app


def port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((HOST, port))
        except OSError:
            return False
    return True
