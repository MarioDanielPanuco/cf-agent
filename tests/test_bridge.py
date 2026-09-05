"""Unit tests for cf_agent.bridge (no network; httpx.MockTransport + local websockets server)."""

from __future__ import annotations

import base64
import json
import socket
import ssl
import threading
import time

import httpx
import pytest
import websockets.exceptions
import websockets.sync.server

from cf_agent import agent, bridge
from cf_agent.bridge import (
    BridgeClient,
    CloudflareBox,
    CloudflareProvider,
    CloudflarePtyConn,
)
from cf_agent.provider import CapacityError, ExecResult, ProviderError

KEY = "test-bridge-key"


def sse(*events: tuple[str, str]) -> bytes:
    """Encode (event, data) pairs as an SSE body."""
    return "".join(f"event: {ev}\ndata: {data}\n\n" for ev, data in events).encode()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def make_client(handler) -> BridgeClient:
    client = BridgeClient("https://bridge.example", KEY)
    client._c = httpx.Client(
        base_url="https://bridge.example",
        headers={"Authorization": f"Bearer {KEY}"},
        transport=httpx.MockTransport(handler),
    )
    return client


class ChunkedStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks

    def __iter__(self):
        yield from self._chunks


def chunked_response(chunks: list[bytes]) -> httpx.Response:
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=ChunkedStream(chunks)
    )


# --- ExecResult ---------------------------------------------------------------


def test_exec_result_decodes_with_replace_and_ok():
    r = ExecResult(stdout_bytes=b"a\xffb", stderr_bytes=b"\xe9", exit_code=0, error=None)
    assert r.stdout == "a�b"
    assert r.stderr == "�"
    assert r.ok
    assert not ExecResult(exit_code=1).ok
    assert not ExecResult(exit_code=0, error="x").ok
    assert not ExecResult().ok


# --- exec / SSE ----------------------------------------------------------------


def test_exec_multibyte_split_across_chunks_is_byte_accurate():
    # "é" (c3 a9) split across two SSE stdout events *and* across two HTTP chunks.
    body = sse(("stdout", b64(b"caf\xc3")), ("stdout", b64(b"\xa9\n")), ("exit", '{"exit_code":0}'))
    cut = body.index(b"event: stdout", 5) + 3
    chunks = [body[:cut], body[cut:]]
    stream_out: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.method == "POST"
        assert req.url.path == "/v1/sandbox/sb1/exec"
        assert "Session-Id" not in req.headers
        return chunked_response(chunks)

    c = make_client(handler)
    res = c.exec("sb1", ["true"], on_stdout=stream_out.append)
    assert res.stdout_bytes == b"caf\xc3\xa9\n"
    assert res.stdout == "café\n"
    assert res.exit_code == 0
    assert res.ok
    # Incremental decoder: no U+FFFD in the streamed chunks, and they concatenate to the text.
    assert "".join(stream_out) == "café\n"
    assert all("�" not in s for s in stream_out)


def test_exec_stderr_separate_stream_and_session_header():
    body = sse(("stderr", b64(b"warn\n")), ("stdout", b64(b"out\n")), ("exit", '{"exit_code":3}'))
    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["session"] = req.headers.get("Session-Id")
        seen["body"] = json.loads(req.content)
        return chunked_response([body])

    c = make_client(handler)
    errs: list[str] = []
    res = c.exec("sb1", ["x"], cwd="/workspace/repo", session="cf-abc", on_stderr=errs.append)
    assert seen["session"] == "cf-abc"
    assert seen["body"]["cwd"] == "/workspace/repo"
    assert res.stdout_bytes == b"out\n"
    assert res.stderr_bytes == b"warn\n"
    assert errs == ["warn\n"]
    assert res.exit_code == 3
    assert not res.ok


def test_exec_sse_error_event_raises_provider_error():
    body = sse(("error", json.dumps({"error": "boom", "code": "exec_error"})))
    c = make_client(lambda req: chunked_response([body]))
    with pytest.raises(ProviderError) as ei:
        c.exec("sb1", ["x"])
    exc = ei.value
    assert exc.status == 200
    assert exc.code == "exec_error"
    assert exc.message == "boom"
    assert exc.method == "POST"
    assert exc.path == "/v1/sandbox/sb1/exec"


def test_exec_http_error_json_maps_to_provider_error():
    def handler(req):
        return httpx.Response(404, json={"error": "sandbox not found", "code": "not_found"})

    c = make_client(handler)
    with pytest.raises(ProviderError) as ei:
        c.exec("sb1", ["x"])
    assert (ei.value.status, ei.value.code, ei.value.message) == (
        404,
        "not_found",
        "sandbox not found",
    )


def test_capacity_exceeded_maps_to_capacity_error():
    def handler(req):
        return httpx.Response(
            503, json={"error": "instance limit reached", "code": "capacity_exceeded"}
        )

    c = make_client(handler)
    with pytest.raises(CapacityError) as ei:
        c.create()
    assert isinstance(ei.value, ProviderError)
    assert ei.value.status == 503
    # DELETE while full is also 503 capacity_exceeded and must not be swallowed as success.
    with pytest.raises(CapacityError):
        c.destroy("sb1")


def test_non_json_error_body_still_provider_error():
    c = make_client(lambda req: httpx.Response(502, text="<html>bad gateway</html>"))
    with pytest.raises(ProviderError) as ei:
        c.running("sb1")
    assert ei.value.status == 502
    assert ei.value.code is None


def test_secret_never_in_exception():
    def handler(req):
        # Echo argv back in the error so a naive implementation would leak it.
        body = json.loads(req.content)
        return httpx.Response(
            500, json={"error": "failed: " + " ".join(body["argv"]), "code": "exec_error"}
        )

    c = make_client(handler)
    box = CloudflareBox(c, "sb1")
    with pytest.raises(ProviderError) as ei:
        box.run("echo hi", env={"K": "sekret"})
    exc = ei.value
    assert "sekret" not in str(exc)
    assert "sekret" not in repr(exc)
    assert "sekret" not in exc.message
    assert all("sekret" not in str(a) for a in exc.args)


def test_secret_never_in_sse_error_exception():
    def handler(req):
        body = json.loads(req.content)
        return chunked_response(
            [sse(("error", json.dumps({"error": " ".join(body["argv"]), "code": "exec_error"})))]
        )

    c = make_client(handler)
    with pytest.raises(ProviderError) as ei:
        CloudflareBox(c, "sb1").run("true", env={"OPENROUTER_API_KEY": "sekret"})
    assert "sekret" not in str(ei.value) and "sekret" not in repr(ei.value)


# --- lifecycle ----------------------------------------------------------------


def test_destroy_404_is_success_and_2xx_is_success():
    codes = iter([404, 200, 204])
    c = make_client(lambda req: httpx.Response(next(codes), json={"ok": True}))
    assert c.destroy("a") is None
    assert c.destroy("b") is None
    assert c.destroy("c") is None


def test_destroy_500_raises():
    c = make_client(lambda req: httpx.Response(500, json={"error": "x", "code": "internal"}))
    with pytest.raises(ProviderError):
        c.destroy("a")


def test_create_running_pool_stats():
    def handler(req):
        if req.url.path == "/v1/sandbox" and req.method == "POST":
            return httpx.Response(200, json={"id": "sb-new"})
        if req.url.path == "/v1/sandbox/sb-new/running":
            return httpx.Response(200, json={"running": True})
        if req.url.path == "/v1/pool/stats":
            return httpx.Response(200, json={"warm": 0, "assigned": 3})
        return httpx.Response(404, json={"error": "nf", "code": "not_found"})

    c = make_client(handler)
    assert c.create() == "sb-new"
    assert c.running("sb-new") is True
    assert c.pool_stats() == {"warm": 0, "assigned": 3}


# --- sessions ------------------------------------------------------------------


def test_create_session_posts_and_asserts_regex():
    seen: dict = {}

    def handler(req):
        seen["path"] = req.url.path
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"id": seen["body"]["id"]})

    c = make_client(handler)
    assert c.create_session("sb1", "cf-abc.1_x", "/workspace/repo", {"K": "v"}) == "cf-abc.1_x"
    assert seen["path"] == "/v1/sandbox/sb1/session"
    assert seen["body"] == {"id": "cf-abc.1_x", "cwd": "/workspace/repo", "env": {"K": "v"}}
    for bad in ("", "a/b", "x" * 129, "sp ace", "ü"):
        with pytest.raises(ValueError):
            c.create_session("sb1", bad, "/workspace/repo", {})


def test_delete_session():
    seen: dict = {}

    def handler(req):
        seen["m"] = (req.method, req.url.path)
        return httpx.Response(200, json={"ok": True})

    make_client(handler).delete_session("sb1", "cf-x")
    assert seen["m"] == ("DELETE", "/v1/sandbox/sb1/session/cf-x")


# --- files ---------------------------------------------------------------------


def test_files_and_session_header():
    seen: dict = {}

    def handler(req):
        seen[req.method] = (req.url.path, req.headers.get("Session-Id"), req.content)
        return httpx.Response(200, content=b"data")

    c = make_client(handler)
    assert c.read_file("sb1", "/workspace/a.txt", session="s1") == b"data"
    c.write_file("sb1", "/workspace/b.bin", b"\x00\x01")
    assert seen["GET"] == ("/v1/sandbox/sb1/file/workspace/a.txt", "s1", b"")
    assert seen["PUT"] == ("/v1/sandbox/sb1/file/workspace/b.bin", None, b"\x00\x01")


# --- CloudflareProvider / CloudflareBox ----------------------------------------


def test_provider_create_returns_box_and_run_uses_bash_lc_inline_export():
    seen: dict = {}

    def handler(req):
        if req.url.path == "/v1/sandbox":
            return httpx.Response(200, json={"id": "sb9"})
        seen["body"] = json.loads(req.content)
        seen["session"] = req.headers.get("Session-Id")
        return chunked_response([sse(("stdout", b64(b"ok\n")), ("exit", '{"exit_code":0}'))])

    c = make_client(handler)
    box = CloudflareProvider(c).create()
    assert box.id == "sb9"
    res = box.run("echo $K", env={"K": "v v"}, timeout=7)
    assert res.ok and res.stdout == "ok\n"
    argv = seen["body"]["argv"]
    assert argv[:2] == ["bash", "-lc"]
    assert argv[2].startswith("export K='v v'; ")
    assert argv[2].endswith("echo $K")
    assert seen["body"]["timeout_ms"] == 7000
    assert seen["session"] is None  # execs never carry Session-Id


def test_box_put_and_destroy():
    calls: list = []

    def handler(req):
        calls.append((req.method, req.url.path))
        return httpx.Response(404 if req.method == "DELETE" else 200, json={})

    box = CloudflareBox(make_client(handler), "sb1")
    box.put("/workspace/.cf-agent/upload.tar", b"tar")
    box.destroy()
    assert calls == [
        ("PUT", "/v1/sandbox/sb1/file/workspace/.cf-agent/upload.tar"),
        ("DELETE", "/v1/sandbox/sb1"),
    ]


def test_box_pty_creates_fresh_session_and_opens_ws(monkeypatch):
    seen: dict = {}

    def handler(req):
        seen["session_body"] = json.loads(req.content)
        return httpx.Response(200, json={"id": seen["session_body"]["id"]})

    c = make_client(handler)
    opened: dict = {}

    class FakeWS:
        def close(self):
            pass

    def fake_connect(url, **kw):
        opened["url"] = url
        opened["kw"] = kw
        return FakeWS()

    monkeypatch.setattr(bridge, "ws_connect", fake_connect)
    box = CloudflareBox(c, "sb1")
    conn = box.pty(100, 40, env={"OPENROUTER_API_KEY": "sekret"})
    sid = seen["session_body"]["id"]
    assert bridge.SESSION_ID_RE.fullmatch(sid) and sid.startswith("cf-")
    assert seen["session_body"]["cwd"] == bridge.REPO_DIR == "/workspace/repo"
    assert seen["session_body"]["env"] == {"OPENROUTER_API_KEY": "sekret"}
    assert (
        opened["url"] == f"wss://bridge.example/v1/sandbox/sb1/pty?cols=100&rows=40&session={sid}"
    )
    assert opened["kw"]["additional_headers"]["Authorization"] == f"Bearer {KEY}"
    assert isinstance(opened["kw"]["ssl"], ssl.SSLContext)
    assert opened["kw"]["ping_interval"] == 20 and opened["kw"]["ping_timeout"] == 20
    assert conn.session_id == sid
    # Second pty → different session id (never reuse).
    conn2 = box.pty(1, 1, env={})
    assert conn2.session_id != sid


# --- CloudflarePtyConn against a local websockets server --------------------------


class LocalWS:
    """Threaded local websockets server; handler receives (ws) and the collected inbound list."""

    def __init__(self, handler):
        self.inbound: list = []
        self._handler = handler
        self._server = websockets.sync.server.serve(self._run, "127.0.0.1", 0)
        self.port = self._server.socket.getsockname()[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def _run(self, ws):
        self._handler(ws, self.inbound)

    @property
    def url(self):
        return f"ws://127.0.0.1:{self.port}/v1/sandbox/x/pty?cols=80&rows=24&session=s"

    def close(self):
        self._server.shutdown()


def test_ptyconn_frame_routing_and_close_code():
    def handler(ws, inbound):
        ws.send(json.dumps({"type": "ready"}))
        ws.send(b"$ ")
        ws.send(json.dumps({"type": "error", "message": "bad control"}))
        ws.send(b"more")
        # Wait for client input: one binary and one resize TEXT.
        for _ in range(2):
            inbound.append(ws.recv())
        ws.close(code=1011, reason="shell exited")

    srv = LocalWS(handler)
    try:
        conn = CloudflarePtyConn(bridge.ws_connect(srv.url), session_id="s")
        assert conn.ready is False
        assert conn.recv() == b""  # ready
        assert conn.ready is True
        assert conn.recv() == b"$ "
        # The error TEXT is stored and surfaces only as an empty wake frame.
        assert conn.recv() == b""
        assert conn.last_error == "bad control"
        assert conn.recv() == b"more"
        assert conn.last_error == "bad control"
        conn.send(b"ls\n")
        conn.resize(120, 30)
        assert conn.recv() is None
        assert conn.close_code == 1011
        assert conn.recv() is None  # stays None after close
        conn.close()  # idempotent
    finally:
        srv.close()
    assert srv.inbound[0] == b"ls\n"
    assert json.loads(srv.inbound[1]) == {"type": "resize", "cols": 120, "rows": 30}


def test_ptyconn_abnormal_close_reports_1006():
    def handler(ws, inbound):
        ws.send(json.dumps({"type": "ready"}))
        # Drop the TCP connection without a close frame (shutdown sends FIN immediately;
        # a bare close() from this thread would not while the reader thread holds the fd).
        ws.socket.shutdown(socket.SHUT_RDWR)
        time.sleep(0.2)

    srv = LocalWS(handler)
    try:
        conn = CloudflarePtyConn(bridge.ws_connect(srv.url), session_id="s")
        assert conn.recv() == b""
        assert conn.recv() is None
        assert conn.close_code == 1006
    finally:
        srv.close()


# --- agent constants -----------------------------------------------------------


def test_agent_constants():
    wrap = f"python3 {agent.TTY_WRAPPER_PATH}"
    assert agent.AGENT_LAUNCH == f"clear && {wrap} opencode; exit\n"
    assert agent.AGENT_RECONNECT == f"clear && {wrap} opencode -c; exit\n"
    assert agent.TTY_WRAPPER_PATH.startswith("/workspace/.cf-agent/")
    compile(agent.TTY_WRAPPER, "tty.py", "exec")  # the uploaded wrapper must at least parse
    assert agent.AGENT_CONFIG_FILE == "opencode.json"
    assert agent.HERDR_AGENT == "opencode"


# --- review fixes: secrets in create_session, transport errors, handshake errors ------


def test_create_session_secret_never_in_exception():
    """A 400 that echoes the request body must not put the env value in the exception."""

    def handler(req):
        return httpx.Response(400, json={"error": "bad body: " + req.content.decode()})

    box = CloudflareBox(make_client(handler), "sb1")
    with pytest.raises(ProviderError) as ei:
        box.pty(80, 24, env={"K": "sekret"})
    exc = ei.value
    assert exc.status == 400 and exc.path == "/v1/sandbox/sb1/session"
    assert "sekret" not in str(exc) and "sekret" not in repr(exc)
    assert all("sekret" not in str(a) for a in exc.args)


@pytest.mark.parametrize(
    "exc_cls",
    [httpx.ConnectError, httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError],
)
def test_httpx_transport_errors_become_provider_error(exc_cls):
    def handler(req):
        raise exc_cls("boom", request=req)

    c = make_client(handler)
    cases = [
        (lambda: c.create(), "POST", "/v1/sandbox"),
        (lambda: c.destroy("sb1"), "DELETE", "/v1/sandbox/sb1"),
        (lambda: c.running("sb1"), "GET", "/v1/sandbox/sb1/running"),
        (lambda: c.pool_stats(), "GET", "/v1/pool/stats"),
        (lambda: c.create_session("sb1", "s", "/w", {}), "POST", "/v1/sandbox/sb1/session"),
        (lambda: c.delete_session("sb1", "s"), "DELETE", "/v1/sandbox/sb1/session/s"),
        (lambda: c.exec("sb1", ["x"]), "POST", "/v1/sandbox/sb1/exec"),
        (lambda: c.read_file("sb1", "/a"), "GET", "/v1/sandbox/sb1/file/a"),
        (lambda: c.write_file("sb1", "/a", b"x"), "PUT", "/v1/sandbox/sb1/file/a"),
        (lambda: c.persist("sb1"), "POST", "/v1/sandbox/sb1/persist"),
    ]
    for fn, method, path in cases:
        with pytest.raises(ProviderError) as ei:
            fn()
        e = ei.value
        assert (e.status, e.code, e.message, e.method, e.path) == (
            0,
            "transport",
            exc_cls.__name__,
            method,
            path,
        ), (method, path)


def test_os_error_from_transport_becomes_provider_error():
    def handler(req):
        raise OSError("socket died")

    with pytest.raises(ProviderError) as ei:
        make_client(handler).create()
    assert (ei.value.status, ei.value.code, ei.value.message) == (0, "transport", "OSError")


def test_exec_sse_iteration_transport_error_becomes_provider_error():
    class Broken(httpx.SyncByteStream):
        def __iter__(self):
            yield sse(("stdout", b64(b"partial")))
            raise httpx.ReadTimeout("stalled")

    def handler(req):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Broken())

    with pytest.raises(ProviderError) as ei:
        make_client(handler).exec("sb1", ["x"])
    e = ei.value
    assert (e.status, e.code, e.message, e.method) == (0, "transport", "ReadTimeout", "POST")
    assert e.path == "/v1/sandbox/sb1/exec"


def test_write_file_timeout_scales_with_payload():
    seen: dict = {}

    def handler(req):
        seen["timeout"] = req.extensions["timeout"]
        return httpx.Response(200)

    c = make_client(handler)
    c.write_file("sb1", "/a", b"x")
    small = seen["timeout"]["write"]
    c.write_file("sb1", "/a", bytes(bridge.MAX_UPLOAD_BYTES))
    big = seen["timeout"]["write"]
    assert small == pytest.approx(30.0 + 1 / (256 * 1024))
    assert big == pytest.approx(30.0 + 128.0)


def test_websockets_client_logger_is_quiet_after_open_pty(monkeypatch):
    import logging

    class FakeWS:
        pass

    monkeypatch.setattr(bridge, "ws_connect", lambda url, **kw: FakeWS())
    lg = logging.getLogger("websockets.client")
    monkeypatch.setattr(lg, "level", logging.NOTSET)
    make_client(lambda req: httpx.Response(200)).open_pty("sb1", 1, 1, "s")
    assert lg.getEffectiveLevel() >= logging.WARNING


def _ws_status(code: int):
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    return InvalidStatus(Response(code, "nope", Headers()))


@pytest.mark.parametrize(
    "raised,status",
    [
        (_ws_status(401), 401),
        (_ws_status(503), 503),
        (websockets.exceptions.InvalidHandshake("garbled"), 0),
        (TimeoutError("timed out during opening handshake"), 0),
        (OSError("connection refused"), 0),
    ],
)
def test_open_pty_handshake_failure_becomes_provider_error(monkeypatch, raised, status):
    def fake_connect(url, **kw):
        raise raised

    monkeypatch.setattr(bridge, "ws_connect", fake_connect)
    c = make_client(lambda req: httpx.Response(200))
    with pytest.raises(ProviderError) as ei:
        c.open_pty("sb1", 80, 24, "cf-s")
    e = ei.value
    assert e.status == status
    assert e.method == "GET"
    assert e.path == "/v1/sandbox/sb1/pty"
    assert type(raised).__name__ in e.message
    assert KEY not in str(e) and KEY not in repr(e)
