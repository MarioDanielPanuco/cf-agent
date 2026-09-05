"""Cloudflare Sandbox Bridge implementation of the provider seam.

API reference: https://developers.cloudflare.com/sandbox/bridge/http-api/
All /v1/* routes take `Authorization: Bearer <SANDBOX_API_KEY>`.
`exec` returns an SSE stream with events stdout / stderr (base64 data), exit, error.
The PTY is a WebSocket: TEXT `{"type":"ready"}` then BINARY pty bytes; TEXT
`{"type":"error","message"}` on bad control input; shell exit is signalled by WS close.

Cloudflare-specific constants (`REPO_DIR`, upload path, size cap) live here, not in mirror.py.
"""

from __future__ import annotations

import base64
import codecs
import contextlib
import json
import logging
import re
import shlex
import ssl
import uuid
from collections.abc import Callable, Iterable, Iterator
from typing import Any

import certifi
import httpx
import websockets
import websockets.sync.client

from .provider import CapacityError, ExecResult, ProviderError

REPO_DIR = "/workspace/repo"
UPLOAD_PATH = "/workspace/.cf-agent/upload.tar"
MAX_UPLOAD_BYTES = 32 * 1024 * 1024
SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9._-]{1,128}$")

Event = tuple[str, str]  # (event name, raw data)


def parse_sse(lines: Iterable[str]) -> Iterator[Event]:
    """Yield (event, data) pairs from SSE text lines. Multi-line data is joined with newlines."""
    event, data = None, []
    for line in lines:
        line = line.rstrip("\r")
        if line == "":
            if data:
                yield (event or "message", "\n".join(data))
            event, data = None, []
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
    if data:
        yield (event or "message", "\n".join(data))


def _error_fields(status: int, text: str) -> tuple[str | None, str]:
    """(code, message) from a bridge error body `{"error","code"}`; tolerate non-JSON."""
    try:
        obj = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        obj = None
    if isinstance(obj, dict):
        message = obj.get("error") or obj.get("message") or f"HTTP {status}"
        return obj.get("code"), str(message)
    return None, (text.strip() or f"HTTP {status}")[:500]


def _redact(message: str, secrets: Iterable[str]) -> str:
    """Remove verbatim occurrences of client-known sensitive strings (argv elements, env
    values) that the server may have echoed into its error message."""
    for s in sorted({x for x in secrets if x}, key=len, reverse=True):
        message = message.replace(s, "[redacted]")
    return message


def _raise(
    status: int,
    code: str | None,
    message: str,
    method: str,
    path: str,
    *,
    secrets: Iterable[str] = (),
) -> None:
    cls = CapacityError if code == "capacity_exceeded" else ProviderError
    raise cls(status, code, _redact(message, secrets), method, path)


@contextlib.contextmanager
def _transport(method: str, path: str) -> Iterator[None]:
    """Translate httpx transport failures (connect/read/write timeouts, protocol errors,
    socket errors) into `ProviderError(0, "transport", <exception type>, method, path)` so
    callers only ever have to catch ProviderError. The message is the type name only: httpx
    messages can embed the URL or request details, never anything we want in a log line."""
    try:
        yield
    except ProviderError:
        raise
    except (httpx.HTTPError, OSError) as e:
        raise ProviderError(0, "transport", type(e).__name__, method, path) from None


def _write_timeout(nbytes: int) -> httpx.Timeout:
    """Write budget proportional to payload: 30 s + 1 s per 256 KiB (a 32 MiB tar gets 158 s)."""
    return httpx.Timeout(30.0, write=30.0 + nbytes / (256 * 1024))


def ws_connect(url: str, **kw: Any):
    """Module-level indirection over `websockets.sync.client.connect` (monkeypatched in tests).
    `legacy=True`: we drive the connection manually rather than as a context manager."""
    kw.setdefault("legacy", True)
    return websockets.sync.client.connect(url, **kw)


class BridgeClient:
    def __init__(self, base_url: str, api_key: str, *, timeout: float = 60.0):
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._c = httpx.Client(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )

    # --- internals ---------------------------------------------------------
    def _check(
        self, r: httpx.Response, method: str, path: str, *, secrets: Iterable[str] = ()
    ) -> httpx.Response:
        if 200 <= r.status_code < 300:
            return r
        code, message = _error_fields(r.status_code, r.text)
        _raise(r.status_code, code, message, method, path, secrets=secrets)
        raise AssertionError("unreachable")

    @staticmethod
    def _session_headers(session: str | None) -> dict[str, str]:
        return {"Session-Id": session} if session else {}

    # --- lifecycle -------------------------------------------------------
    def health(self) -> bool:
        with _transport("GET", "/health"):
            return self._c.get("/health").json().get("ok", False)

    def create(self) -> str:
        path = "/v1/sandbox"
        with _transport("POST", path):
            return self._check(self._c.post(path), "POST", path).json()["id"]

    def destroy(self, sandbox_id: str) -> None:
        """2xx and 404 are success; anything else (including 503 capacity_exceeded) raises."""
        path = f"/v1/sandbox/{sandbox_id}"
        with _transport("DELETE", path):
            r = self._c.delete(path)
            if r.status_code == 404:
                return
            self._check(r, "DELETE", path)

    def running(self, sandbox_id: str) -> bool:
        path = f"/v1/sandbox/{sandbox_id}/running"
        with _transport("GET", path):
            return bool(self._check(self._c.get(path), "GET", path).json()["running"])

    def pool_stats(self) -> dict:
        path = "/v1/pool/stats"
        with _transport("GET", path):
            return self._check(self._c.get(path), "GET", path).json()

    # --- sessions --------------------------------------------------------
    def create_session(
        self, sandbox_id: str, session_id: str, cwd: str, env: dict[str, str] | None
    ) -> str:
        """Create a shell session whose env carries `env`. Rejected ids would silently
        yield a session-less PTY, so the regex is enforced client-side."""
        if not SESSION_ID_RE.fullmatch(session_id):
            raise ValueError("session id must match ^[a-zA-Z0-9._-]{1,128}$")
        path = f"/v1/sandbox/{sandbox_id}/session"
        body = {"id": session_id, "cwd": cwd, "env": env or {}}
        # The body carries secrets (OPENROUTER_API_KEY); a validation error that echoes it
        # must not reach the exception. Redact every env value.
        with _transport("POST", path):
            r = self._check(
                self._c.post(path, json=body), "POST", path, secrets=body["env"].values()
            )
            return r.json().get("id", session_id)

    def delete_session(self, sandbox_id: str, session_id: str) -> None:
        path = f"/v1/sandbox/{sandbox_id}/session/{session_id}"
        with _transport("DELETE", path):
            self._check(self._c.delete(path), "DELETE", path)

    # --- exec ------------------------------------------------------------
    def exec(
        self,
        sandbox_id: str,
        argv: list[str],
        *,
        cwd: str | None = None,
        timeout_ms: int = 600_000,
        session: str | None = None,
        on_stdout: Callable[[str], None] | None = None,
        on_stderr: Callable[[str], None] | None = None,
    ) -> ExecResult:
        """Run argv in the sandbox. Raw bytes are accumulated per stream (SSE chunks are
        byte-aligned, not codepoint-aligned); callbacks receive text from per-stream
        incremental decoders. Non-2xx and SSE `error` events raise ProviderError."""
        path = f"/v1/sandbox/{sandbox_id}/exec"
        body: dict = {"argv": argv, "timeout_ms": timeout_ms}
        if cwd:
            body["cwd"] = cwd
        out, err = bytearray(), bytearray()
        dec_out = codecs.getincrementaldecoder("utf-8")("replace")
        dec_err = codecs.getincrementaldecoder("utf-8")("replace")
        exit_code: int | None = None
        # HTTP timeout must outlast the command; add slack for container cold start.
        http_timeout = httpx.Timeout(30.0, read=timeout_ms / 1000 + 60)
        with (
            _transport("POST", path),
            self._c.stream(
                "POST",
                path,
                json=body,
                headers=self._session_headers(session),
                timeout=http_timeout,
            ) as r,
        ):
            if not 200 <= r.status_code < 300:
                r.read()
                self._check(r, "POST", path)
            for ev, data in parse_sse(r.iter_lines()):
                if ev == "stdout":
                    chunk = base64.b64decode(data)
                    out += chunk
                    if on_stdout:
                        text = dec_out.decode(chunk)
                        if text:
                            on_stdout(text)
                elif ev == "stderr":
                    chunk = base64.b64decode(data)
                    err += chunk
                    if on_stderr:
                        text = dec_err.decode(chunk)
                        if text:
                            on_stderr(text)
                elif ev == "exit":
                    exit_code = json.loads(data).get("exit_code")
                elif ev == "error":
                    code, message = _error_fields(r.status_code, data)
                    _raise(r.status_code, code, message, "POST", path)
        if on_stdout:
            tail = dec_out.decode(b"", final=True)
            if tail:
                on_stdout(tail)
        if on_stderr:
            tail = dec_err.decode(b"", final=True)
            if tail:
                on_stderr(tail)
        return ExecResult(stdout_bytes=bytes(out), stderr_bytes=bytes(err), exit_code=exit_code)

    def sh(
        self,
        sandbox_id: str,
        script: str,
        *,
        env: dict[str, str] | None = None,
        **kw,
    ) -> ExecResult:
        """Run a bash script. `env` is exported inline so secrets never touch the sandbox disk."""
        env = env or {}
        prefix = "".join(f"export {k}={shlex.quote(v)}; " for k, v in env.items())
        cmd = prefix + script
        try:
            return self.exec(sandbox_id, ["bash", "-lc", cmd], **kw)
        except ProviderError as e:
            # The server may echo the command into its message; strip the whole inline
            # script and each bare env value (covers re-quoting or truncation).
            message = _redact(e.message, [cmd, *env.values()])
            if message == e.message:
                raise
            raise type(e)(e.status, e.code, message, e.method, e.path) from None

    # --- files -----------------------------------------------------------
    def read_file(self, sandbox_id: str, path: str, *, session: str | None = None) -> bytes:
        p = f"/v1/sandbox/{sandbox_id}/file/{path.lstrip('/')}"
        with _transport("GET", p):
            r = self._c.get(p, headers=self._session_headers(session))
            return self._check(r, "GET", p).content

    def write_file(
        self, sandbox_id: str, path: str, data: bytes, *, session: str | None = None
    ) -> None:
        p = f"/v1/sandbox/{sandbox_id}/file/{path.lstrip('/')}"
        headers = {"content-type": "application/octet-stream", **self._session_headers(session)}
        with _transport("PUT", p):
            r = self._c.put(p, content=data, headers=headers, timeout=_write_timeout(len(data)))
            self._check(r, "PUT", p)

    def persist(self, sandbox_id: str, excludes: str | None = None) -> bytes:
        """Tar of /workspace."""
        p = f"/v1/sandbox/{sandbox_id}/persist"
        params = {"excludes": excludes} if excludes else None
        with _transport("POST", p):
            r = self._c.post(p, params=params, timeout=300)
            return self._check(r, "POST", p).content

    # --- pty -------------------------------------------------------------
    def pty_url(self, sandbox_id: str, cols: int, rows: int, session: str) -> str:
        scheme = "wss" if self.base_url.startswith("https") else "ws"
        host = self.base_url.split("://", 1)[1]
        return f"{scheme}://{host}/v1/sandbox/{sandbox_id}/pty?cols={cols}&rows={rows}&session={session}"

    def open_pty(self, sandbox_id: str, cols: int, rows: int, session: str) -> CloudflarePtyConn:
        """Handshake failures (HTTP rejection, garbled upgrade, open_timeout, socket errors)
        become `ProviderError(<http status or 0>, None, <type>: <msg>, "GET", <pty path>)`."""
        url = self.pty_url(sandbox_id, cols, rows, session)
        path = f"/v1/sandbox/{sandbox_id}/pty"
        ctx = ssl.create_default_context(cafile=certifi.where()) if url.startswith("wss") else None
        # websockets logs every request header at DEBUG on "websockets.client", including
        # `Authorization: Bearer <bridge key>`. Pin the logger at WARNING so a future
        # `logging.basicConfig(level=DEBUG)` anywhere in the process cannot print the key.
        ws_logger = logging.getLogger("websockets.client")
        if ws_logger.getEffectiveLevel() < logging.WARNING:
            ws_logger.setLevel(logging.WARNING)
        try:
            ws = ws_connect(
                url,
                additional_headers={"Authorization": f"Bearer {self._api_key}"},
                ssl=ctx,
                max_size=None,
                ping_interval=20,
                ping_timeout=20,
                open_timeout=60,
                logger=ws_logger,
            )
        except websockets.exceptions.InvalidStatus as e:
            status = e.response.status_code
            raise ProviderError(
                status, None, f"InvalidStatus: HTTP {status}", "GET", path
            ) from None
        except (websockets.exceptions.WebSocketException, TimeoutError, OSError) as e:
            # str(e) never contains the header; reason phrases / errno text only.
            raise ProviderError(0, None, f"{type(e).__name__}: {e}", "GET", path) from None
        return CloudflarePtyConn(ws, session_id=session)

    def close(self) -> None:
        self._c.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class CloudflarePtyConn:
    """PtyConn over the bridge WebSocket (websockets sync client).

    recv(): `ready` TEXT -> b"" once (sets .ready); `error` TEXT -> stored in .last_error,
    then returned as an empty b"" wake frame once ready (before ready it is skipped) so the
    bridge loop can react to it; BINARY -> returned; close -> None (sets .close_code; 1006
    when no close frame).
    """

    def __init__(self, ws, *, session_id: str | None = None):
        self._ws = ws
        self.session_id = session_id
        self.ready = False
        self.close_code: int | None = None
        self.last_error: str | None = None
        # Why the link ended when no close frame carried a reason (diagnostics only).
        self.close_detail: str | None = None
        self._closed = False

    def send(self, data: bytes) -> None:
        self._ws.send(data)

    def resize(self, cols: int, rows: int) -> None:
        self._ws.send(json.dumps({"type": "resize", "cols": cols, "rows": rows}))

    def recv(self) -> bytes | None:
        while not self._closed:
            try:
                msg = self._ws.recv()
            except websockets.ConnectionClosed as e:
                self._mark_closed(e.rcvd.code if e.rcvd else 1006)
                if e.rcvd is None:
                    self.close_detail = f"closed without a close frame ({type(e).__name__})"
                return None
            except (OSError, ssl.SSLError, EOFError) as e:
                self._mark_closed(1006)
                self.close_detail = f"transport: {type(e).__name__}"
                return None
            if isinstance(msg, bytes):
                return msg
            try:
                ev = json.loads(msg)
            except json.JSONDecodeError:
                continue
            kind = ev.get("type") if isinstance(ev, dict) else None
            if kind == "ready":
                if not self.ready:
                    self.ready = True
                    return b""
                continue
            if kind == "error":
                self.last_error = str(ev.get("message") or ev.get("error") or "error")
                if self.ready:
                    return b""  # wake frame: run_pty reads .last_error, renders nothing
                continue
        return None

    def _mark_closed(self, code: int) -> None:
        if not self._closed:
            self._closed = True
            self.close_code = code

    def close(self) -> None:
        with contextlib.suppress(Exception):  # closing a dead socket is fine
            self._ws.close()
        if not self._closed:
            self._closed = True
            self.close_code = self.close_code or 1000


class CloudflareBox:
    def __init__(self, client: BridgeClient, sandbox_id: str):
        self._c = client
        self.id = sandbox_id

    def run(
        self,
        script: str,
        *,
        env: dict[str, str] | None = None,
        timeout: int = 600,
        on_stdout: Callable[[str], None] | None = None,
        on_stderr: Callable[[str], None] | None = None,
    ) -> ExecResult:
        """Inline-export `env` then `bash -lc script`. Never carries a Session-Id."""
        return self._c.sh(
            self.id,
            script,
            env=env,
            timeout_ms=timeout * 1000,
            on_stdout=on_stdout,
            on_stderr=on_stderr,
        )

    def put(self, path: str, data: bytes) -> None:
        self._c.write_file(self.id, path, data)

    def pty(self, cols: int, rows: int, *, env: dict[str, str]) -> CloudflarePtyConn:
        """Fresh session (never reused) carrying `env`, then the WS with `?session=`."""
        session_id = f"cf-{uuid.uuid4().hex}"
        self._c.create_session(self.id, session_id, REPO_DIR, env)
        return self._c.open_pty(self.id, cols, rows, session_id)

    def destroy(self) -> None:
        self._c.destroy(self.id)


class CloudflareProvider:
    def __init__(self, client: BridgeClient):
        self._c = client

    def create(self) -> CloudflareBox:
        return CloudflareBox(self._c, self._c.create())
