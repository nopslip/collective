from __future__ import annotations

import http.client
import threading
from http.server import ThreadingHTTPServer

from collective_board.dashboard import _render, make_handler
from collective_board.queries import Reader


def test_dashboard_is_read_only_and_rejects_host(service):
    session = service.ensure_interactive("codex", "dashboard", str(service.repository.worktree))
    service.register(
        session["context_token"],
        "codex",
        goal="Review <script>unsafe</script>",
        capabilities=[],
        accepting_work=False,
        operation_id="register-dashboard",
    )
    selected = {"port": 0}
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, lambda: selected["port"]))
    selected["port"] = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
        connection.request("GET", "/", headers={"Host": f"localhost:{server.server_port}"})
        response = connection.getresponse()
        body = response.read()
        assert response.status == 200
        assert b"COLLECTIVE" in body
        assert b"LOCAL AGENT CONTROL PLANE" in body
        assert b"TRANSPORT ONLINE" not in body
        assert b"AGENTS REGISTERED" in body
        assert b"Review &lt;script&gt;unsafe&lt;/script&gt;" in body
        assert b"Review <script>unsafe</script>" not in body
        assert b"<pre>" not in body
        assert b"OpenAI" in body
        assert b"MODEL" in body
        assert response.getheader("Content-Security-Policy")
        assert "Python" not in response.getheader("Server", "")

        connection.request("GET", "/requests", headers={"Host": f"localhost:{server.server_port}"})
        requests = connection.getresponse()
        assert requests.status == 200
        assert b"Work requests" in requests.read()

        connection.request(
            "GET", "/messages/1", headers={"Host": f"localhost:{server.server_port}"}
        )
        message = connection.getresponse()
        assert message.status == 200
        assert b"goal registration pending" in message.read()

        connection.request(
            "POST", "/", body=b"x", headers={"Host": f"localhost:{server.server_port}"}
        )
        assert connection.getresponse().status == 405
        connection.close()

        hostile = http.client.HTTPConnection("127.0.0.1", server.server_port)
        hostile.request("GET", "/", headers={"Host": "attacker.example"})
        assert hostile.getresponse().status == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_dashboard_distinguishes_recent_signals_from_quiet_presence(service, clock):
    session = service.ensure_interactive("claude", "presence", str(service.repository.worktree))
    token = session["context_token"]
    service.register(
        token,
        "claude",
        goal="Inspect",
        capabilities=[],
        accepting_work=False,
        operation_id="register",
    )
    service.post(token, "claude", kind="note", body="Scope announced", operation_id="post")
    reader = Reader(service)
    live, _ = _render(reader, "/")
    assert "RECENT BOARD ACTIVITY" in live
    assert "beacon-live" in live
    clock.advance(600)
    quiet, _ = _render(reader, "/")
    assert "PRESENCE UNCONFIRMED" in quiet
    assert "board quiet" in quiet
    assert "agent may still be working" in quiet
    assert "beacon-live" not in quiet
