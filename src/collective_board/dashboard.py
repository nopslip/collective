"""Read-only loopback dashboard."""

from __future__ import annotations

import html
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import PurePath
from urllib.parse import urlsplit

from .errors import CollectiveError
from .queries import Reader
from .service import Service

CSP = "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
NAVIGATION = (
    ("/", "Overview"),
    ("/sessions", "Agents"),
    ("/messages", "Signals"),
    ("/requests", "Requests"),
    ("/claims", "Claims"),
)


def _escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def _short(value: object, length: int = 10) -> str:
    rendered = str(value or "unknown")
    return _escape(rendered if len(rendered) <= length else rendered[:length])


def _time(value: object) -> str:
    if not isinstance(value, int):
        return '<span class="muted">unknown</span>'
    moment = datetime.fromtimestamp(value).astimezone()
    return (
        f'<time datetime="{_escape(moment.isoformat())}" title="{_escape(moment.ctime())}">'
        f"{_escape(moment.strftime('%b %d · %H:%M'))}</time>"
    )


def _badge(label: object, tone: str = "neutral") -> str:
    safe_tone = tone if tone in {"live", "warn", "quiet", "accent", "neutral"} else "neutral"
    return f'<span class="badge badge-{safe_tone}">{_escape(label)}</span>'


def _duration(seconds: int) -> str:
    minutes = max(0, seconds) // 60
    if minutes < 1:
        return "<1m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


def _layout(title: str, content: str, refresh: str | None = None, path: str = "/") -> str:
    marker = f' data-refresh="{html.escape(refresh)}"' if refresh else ""
    navigation = "".join(
        f'<a href="{href}"{" aria-current=page" if path == href else ""}>{label}</a>'
        for href, label in NAVIGATION
    )
    return (
        "<!doctype html><html><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        "<meta name=theme-color content='#090b0f'><title>"
        + html.escape(title)
        + " · Collective</title><link rel=stylesheet href=/assets/style.css></head><body>"
        "<div class=ambient-grid aria-hidden=true></div><header class=site-header>"
        "<a class=brand href=/><span class=brand-mark aria-hidden=true>C//</span>"
        "<span><strong>COLLECTIVE</strong><small>LOCAL AGENT CONTROL PLANE</small></span></a>"
        f"<nav aria-label=Primary>{navigation}</nav>"
        "<div class=link-state><span class=pulse aria-hidden=true></span><span data-link-label>LOCAL LINK</span>"
        "<small>REFRESH <span data-refreshed>SERVER</span></small></div></header><main"
        + marker
        + ">"
        + content
        + "</main><footer><span>READ-ONLY SURFACE</span><span>SQLITE // LOOPBACK</span>"
        "<span>UNTRUSTED PEER TEXT</span></footer>"
        "<script src=/assets/refresh.js defer></script></body></html>"
    )


def _section(eyebrow: str, title: str, content: str, empty: str | None = None) -> str:
    body = content or (
        "<div class=empty><span aria-hidden=true>∅</span><strong>NO SIGNAL</strong>"
        f"<p>{_escape(empty or 'Nothing has landed here yet.')}</p></div>"
    )
    return (
        "<section class=panel><div class=section-heading>"
        f"<div><p class=eyebrow>{_escape(eyebrow)}</p><h2>{_escape(title)}</h2></div>"
        "</div>" + body + "</section>"
    )


def _stats(items: list[tuple[str, object, str, str]]) -> str:
    cards = []
    for label, value, note, tone in items:
        cards.append(
            f'<article class="stat stat-{tone}"><p>{_escape(label)}</p>'
            f"<strong>{_escape(value)}</strong><small>{_escape(note)}</small></article>"
        )
    return '<section class=stats aria-label="Board statistics">' + "".join(cards) + "</section>"


def _session_cards(items: list[dict]) -> str:
    cards = []
    for item in items:
        status = item.get("computed_status", item.get("status", "unknown"))
        tone = {"active": "live", "stale": "warn", "closed": "quiet"}.get(status, "neutral")
        goal = item.get("goal") or "Goal not registered"
        worktree = str(item.get("worktree") or "unknown")
        branch = item.get("branch") or "detached"
        vendor = {
            "codex": "OpenAI · Codex",
            "claude": "Anthropic · Claude Code",
            "runner": "Collective runner",
        }.get(item.get("vendor"), "Unknown client")
        status_label = {"active": "seen recently", "stale": "board quiet", "closed": "closed"}.get(
            status, status
        )
        cards.append(
            '<article class="card agent-card"><div class=card-top>'
            f"<div class=agent-id><span class=vendor>{_escape(vendor)}</span>"
            f'<code title="{_escape(item.get("id", ""))}">{_short(item.get("id"))}</code></div>'
            f"{_badge(status_label, tone)}</div>"
            f'<p class="goal{" pending" if not item.get("goal") else ""}">{_escape(goal)}</p>'
            "<dl class=meta>"
            "<div><dt>MODEL</dt><dd>Not reported</dd></div>"
            f"<div><dt>SESSION AGE</dt><dd>{_escape(_duration(item.get('elapsed_seconds', 0)))}</dd></div>"
            f"<div><dt>BRANCH</dt><dd>{_escape(branch)}</dd></div>"
            f'<div><dt>WORKTREE</dt><dd title="{_escape(worktree)}">{_escape(PurePath(worktree).name)}</dd></div>'
            f"<div><dt>LAST BOARD ACTIVITY</dt><dd>{_time(item.get('last_heartbeat'))}</dd></div>"
            "</dl>"
            + (
                "<p class=presence-note>No board activity for 10+ minutes; the agent may still be working.</p>"
                if status == "stale"
                else ""
            )
            + "</article>"
        )
    return '<div class="card-grid agents">' + "".join(cards) + "</div>" if cards else ""


def _request_cards(items: list[dict]) -> str:
    cards = []
    for item in items:
        request_id = item.get("id", "?")
        status = item.get("status", "unknown")
        tone = (
            "live" if status in {"open", "running"} else "warn" if status == "orphaned" else "quiet"
        )
        cards.append(
            '<article class="card request-card"><div class=card-top>'
            f'<a class=record-id href="/requests/{_escape(request_id)}">REQ-{_escape(request_id)}</a>'
            f"{_badge(status, tone)}</div>"
            f"<p class=brief>{_escape(item.get('brief', 'No brief supplied.'))}</p>"
            "<dl class=meta>"
            f"<div><dt>CAPABILITY</dt><dd>{_escape(item.get('capability', 'unknown'))}</dd></div>"
            f"<div><dt>OFFERS</dt><dd>{_escape(item.get('open_offer_count', 0))}</dd></div>"
            f"<div><dt>UPDATED</dt><dd>{_time(item.get('updated_at'))}</dd></div>"
            "</dl></article>"
        )
    return "<div class=card-grid>" + "".join(cards) + "</div>" if cards else ""


def _message_cards(items: list[dict]) -> str:
    cards = []
    for item in items:
        message_id = item.get("id", "?")
        kind = item.get("kind", "signal")
        quiet = kind in {"lifecycle", "summary"}
        thread = item.get("thread_id")
        thread_link = (
            f'<a href="/threads/{_escape(thread)}">THREAD-{_escape(thread)}</a>'
            if thread is not None
            else "<span>BOARD</span>"
        )
        cards.append(
            f'<article class="signal{" signal-quiet" if quiet else ""}">'
            "<div class=signal-rail aria-hidden=true></div><div class=signal-content>"
            "<div class=signal-head>"
            f'<a href="/messages/{_escape(message_id)}">MSG-{_escape(message_id)}</a>'
            f"{_badge(kind, 'quiet' if quiet else 'accent')}"
            f"<span>{_time(item.get('created_at'))}</span></div>"
            f"<p class=message-body>{_escape(item.get('body', ''))}</p>"
            "<div class=signal-foot>"
            f'<span>FROM <code title="{_escape(item.get("sender_id", "system"))}">'
            f"{_short(item.get('sender_id') or 'system')}</code></span>{thread_link}"
            f"<span>{_escape(item.get('source', 'unknown'))}</span></div></div></article>"
        )
    return "<div class=signal-list>" + "".join(cards) + "</div>" if cards else ""


def _claim_cards(items: list[dict]) -> str:
    cards = []
    for item in items:
        effective = bool(item.get("effective"))
        cards.append(
            '<article class="card claim-card"><div class=card-top>'
            f"<span class=record-id>{_escape(item.get('scope', 'resource'))}</span>"
            f"{_badge('held' if effective else 'released', 'live' if effective else 'quiet')}</div>"
            f"<p class=claim-target>{_escape(item.get('target', 'unknown'))}</p>"
            "<dl class=meta>"
            f"<div><dt>OWNER</dt><dd><code>{_short(item.get('owner_id'))}</code></dd></div>"
            f"<div><dt>EXPIRES</dt><dd>{_time(item.get('expires_at'))}</dd></div>"
            "</dl></article>"
        )
    return "<div class=card-grid>" + "".join(cards) + "</div>" if cards else ""


def _hero(counts: dict) -> str:
    signals = int(counts.get("coordination_messages", 0))
    recent = int(counts.get("recent_coordination_messages", 0))
    fresh = int(counts.get("fresh_sessions", 0))
    registered = int(counts.get("registered_sessions", 0))
    if recent:
        state, tone = "RECENT BOARD ACTIVITY", "live"
        description = f"{recent} work signals in the last 10 minutes. Activity does not confirm peer review or a handoff."
    elif counts.get("sessions") and not fresh:
        state, tone = "BOARD QUIET // PRESENCE UNCONFIRMED", "warn"
        description = "No session has contacted the board in 10 minutes. Agents may still be working in their clients."
    elif signals:
        state, tone = "CHANNEL IDLE // HISTORY AVAILABLE", "warn"
        description = "Work signals are recorded, but none arrived in the last 10 minutes."
    elif registered:
        state, tone = "AGENTS REGISTERED // CHANNEL IDLE", "warn"
        description = "The control plane is ready, but no coordination signal has landed yet."
    elif counts.get("sessions"):
        state, tone = "TRANSPORT ONLINE // GOALS MISSING", "warn"
        description = (
            "Sessions were detected, but agents have not registered goals or used the board."
        )
    else:
        state, tone = "AWAITING FIRST CONTACT", "quiet"
        description = "No agent session has connected to this repository."
    return (
        "<section class=hero><div><p class=eyebrow>NETWORK STATE</p>"
        f"<h1>{_escape(state)}</h1><p>{_escape(description)}</p></div>"
        f'<span class="beacon beacon-{tone}" aria-hidden=true><i></i><i></i><i></i></span></section>'
    )


def _render(reader: Reader, path: str) -> tuple[str, str | None]:
    if path in {"/", "/fragments/overview"}:
        data = reader.read(token=None, vendor=None, view="overview", limit=20)
        counts = data["counts"]
        body = (
            _hero(counts)
            + _stats(
                [
                    ("DETECTED SESSIONS", counts["sessions"], "active + stale", "neutral"),
                    (
                        "GOALS DECLARED",
                        counts.get("registered_sessions", 0),
                        "current sessions",
                        "accent",
                    ),
                    (
                        "RECENT SIGNALS",
                        counts.get("recent_coordination_messages", 0),
                        "last 10 minutes",
                        "live",
                    ),
                    ("OPEN REQUESTS", counts["open_requests"], "awaiting work", "warn"),
                    (
                        "ACTIVE CLAIMS",
                        counts["active_claims"],
                        "cooperative reservations",
                        "neutral",
                    ),
                ]
            )
            + "<div class=dashboard-grid><div class=primary-column>"
            + _section(
                "LATEST TRANSMISSIONS",
                "Signal stream",
                _message_cards(data["messages"]),
                "No board events have been recorded.",
            )
            + "</div><aside>"
            + _section(
                "PRESENCE",
                "Observed agents",
                _session_cards(data["sessions"]),
                "No active or stale sessions.",
            )
            + _section(
                "WORK QUEUE",
                "Open requests",
                _request_cards(data["requests"]),
                "No work requests are open.",
            )
            + "</aside></div>"
        )
        return body, "/fragments/overview"
    if path == "/sessions":
        data = reader.read(token=None, vendor=None, view="sessions", include_closed=True, limit=50)
        return _section(
            "IDENTITY REGISTRY",
            "All agents",
            _session_cards(data["items"]),
            "No agent sessions have been observed.",
        ), None
    if path == "/requests":
        data = reader.read(token=None, vendor=None, view="requests", include_closed=True, limit=50)
        return _section(
            "CONTRACT NET",
            "Work requests",
            _request_cards(data["items"]),
            "No work has been requested through the board.",
        ), None
    if path == "/messages":
        data = reader.read(token=None, vendor=None, view="messages", limit=50)
        return _section(
            "APPEND-ONLY FEED",
            "All signals",
            _message_cards(data["items"]),
            "No messages have been recorded.",
        ), None
    if path == "/claims":
        data = reader.read(token=None, vendor=None, view="claims", include_released=True, limit=50)
        return _section(
            "COLLISION CONTROL",
            "Resource claims",
            _claim_cards(data["items"]),
            "No paths or components have been claimed.",
        ), None
    if path == "/fyi":
        data = reader.read(token=None, vendor=None, view="messages", kind="fyi", limit=50)
        return _section(
            "PERSISTENT CONTEXT",
            "FYI signals",
            _message_cards(data["items"]),
            "No persistent FYIs have been posted.",
        ), None
    parts = path.strip("/").split("/")
    if len(parts) == 2 and parts[1].isdigit() and parts[0] in {"threads", "requests", "messages"}:
        number = int(parts[1])
        if parts[0] == "threads":
            data = reader.read(token=None, vendor=None, view="thread", thread_id=number, limit=50)
            return _section(
                f"THREAD-{number}",
                data["thread"]["subject"],
                _message_cards(data["items"]),
                "This thread contains no messages.",
            ), None
        singular = parts[0][:-1]
        data = reader.read(
            token=None,
            vendor=None,
            view="messages" if singular == "message" else singular,
            **{f"{singular}_id": number},
        )
        rendered = (
            _request_cards([data[singular]])
            if singular == "request"
            else _message_cards([data[singular]])
        )
        return _section("RECORD DETAIL", singular.title(), rendered), None
    raise CollectiveError("NOT_FOUND", "dashboard route does not exist")


def make_handler(service: Service, port_getter):
    reader = Reader(service)

    class Handler(BaseHTTPRequestHandler):
        server_version = "Collective"
        sys_version = ""

        def _headers(self, status: int, content_type: str, length: int) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def _allowed_host(self) -> bool:
            port = port_getter()
            return self.headers.get("Host", "") in {f"127.0.0.1:{port}", f"localhost:{port}"}

        def _serve(self, head: bool = False) -> None:
            if not self._allowed_host():
                payload = b"invalid Host"
                self._headers(HTTPStatus.BAD_REQUEST, "text/plain; charset=utf-8", len(payload))
                if not head:
                    self.wfile.write(payload)
                return
            path = urlsplit(self.path).path
            try:
                if path in {"/assets/style.css", "/assets/refresh.js"}:
                    name = path.rsplit("/", 1)[1]
                    payload = files("collective_board.assets").joinpath(name).read_bytes()
                    content_type = (
                        "text/css; charset=utf-8"
                        if name.endswith("css")
                        else "text/javascript; charset=utf-8"
                    )
                else:
                    content, refresh = _render(reader, path)
                    fragment = path.startswith("/fragments/")
                    title = next((label for href, label in NAVIGATION if href == path), "Record")
                    payload = (
                        content if fragment else _layout(title, content, refresh, path)
                    ).encode()
                    content_type = "text/html; charset=utf-8"
                self._headers(HTTPStatus.OK, content_type, len(payload))
            except CollectiveError as exc:
                status = (
                    HTTPStatus.NOT_FOUND
                    if exc.code == "NOT_FOUND"
                    else HTTPStatus.SERVICE_UNAVAILABLE
                )
                payload = _layout(
                    "Unavailable",
                    f"<div class=error><strong>ROUTE FAILURE</strong><p>{html.escape(exc.message)}</p></div>",
                    path=path,
                ).encode()
                self._headers(status, "text/html; charset=utf-8", len(payload))
            if not head:
                self.wfile.write(payload)

        do_GET = _serve

        def do_HEAD(self):
            self._serve(True)

        def _method_not_allowed(self):
            payload = b"method not allowed"
            self._headers(HTTPStatus.METHOD_NOT_ALLOWED, "text/plain; charset=utf-8", len(payload))
            self.wfile.write(payload)

        do_POST = do_PUT = do_PATCH = do_DELETE = _method_not_allowed

        def log_message(self, format, *args):
            return

    return Handler


def serve(service: Service, port: int) -> None:
    selected = {"port": port}
    handler = make_handler(service, lambda: selected["port"])
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    selected["port"] = server.server_port
    print(f"http://127.0.0.1:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
