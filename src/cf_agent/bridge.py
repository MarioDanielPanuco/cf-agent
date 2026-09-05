"""httpx client for the Cloudflare Sandbox Bridge.

API reference: https://developers.cloudflare.com/sandbox/bridge/http-api/
All /v1/sandbox/* routes take `Authorization: Bearer <SANDBOX_API_KEY>`.
`exec` returns an SSE stream with events stdout / stderr (base64 data), exit, error.
"""
from __future__ import annotations

import base64
import json
import shlex
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field

import httpx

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


@dataclass
class ExecResult:
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    error: str | None = None
    events: list[Event] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and self.error is None


class BridgeClient:
    def __init__(self, base_url: str, api_key: str, *, timeout: float = 60.0):
        self.base_url = base_url.rstrip("/")
        self._c = httpx.Client(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )

    # --- lifecycle -------------------------------------------------------
    def health(self) -> bool:
        return self._c.get("/health").json().get("ok", False)

    def create(self) -> str:
        r = self._c.post("/v1/sandbox")
        r.raise_for_status()
        return r.json()["id"]

    def destroy(self, sandbox_id: str) -> None:
        self._c.delete(f"/v1/sandbox/{sandbox_id}").raise_for_status()

    def running(self, sandbox_id: str) -> bool:
        return self._c.get(f"/v1/sandbox/{sandbox_id}/running").json()["running"]

    # --- exec ------------------------------------------------------------
    def exec(
        self,
        sandbox_id: str,
        argv: list[str],
        *,
        cwd: str | None = None,
        timeout_ms: int = 600_000,
        on_stdout: Callable[[str], None] | None = None,
        on_stderr: Callable[[str], None] | None = None,
    ) -> ExecResult:
        """Run argv in the sandbox, streaming decoded chunks to callbacks; return buffered result."""
        body: dict = {"argv": argv, "timeout_ms": timeout_ms}
        if cwd:
            body["cwd"] = cwd
        res = ExecResult()
        # HTTP timeout must outlast the command; add slack for container cold start.
        http_timeout = httpx.Timeout(30.0, read=timeout_ms / 1000 + 60)
        with self._c.stream(
            "POST", f"/v1/sandbox/{sandbox_id}/exec", json=body, timeout=http_timeout
        ) as r:
            if r.status_code != 200:
                r.read()
                res.error = f"HTTP {r.status_code}: {r.text}"
                return res
            for ev, data in parse_sse(r.iter_lines()):
                res.events.append((ev, data))
                if ev in ("stdout", "stderr"):
                    chunk = base64.b64decode(data).decode("utf-8", "replace")
                    if ev == "stdout":
                        res.stdout += chunk
                        if on_stdout:
                            on_stdout(chunk)
                    else:
                        res.stderr += chunk
                        if on_stderr:
                            on_stderr(chunk)
                elif ev == "exit":
                    res.exit_code = json.loads(data).get("exit_code")
                elif ev == "error":
                    res.error = data
        return res

    def sh(
        self,
        sandbox_id: str,
        script: str,
        *,
        env: dict[str, str] | None = None,
        **kw,
    ) -> ExecResult:
        """Run a bash script. `env` is exported inline so secrets never touch the sandbox disk."""
        prefix = "".join(f"export {k}={shlex.quote(v)}; " for k, v in (env or {}).items())
        return self.exec(sandbox_id, ["bash", "-lc", prefix + script], **kw)

    # --- files -----------------------------------------------------------
    def read_file(self, sandbox_id: str, path: str) -> bytes:
        r = self._c.get(f"/v1/sandbox/{sandbox_id}/file/{path.lstrip('/')}")
        r.raise_for_status()
        return r.content

    def write_file(self, sandbox_id: str, path: str, data: bytes) -> None:
        r = self._c.put(
            f"/v1/sandbox/{sandbox_id}/file/{path.lstrip('/')}",
            content=data,
            headers={"content-type": "application/octet-stream"},
        )
        r.raise_for_status()

    def persist(self, sandbox_id: str, excludes: str | None = None) -> bytes:
        """Tar of /workspace."""
        params = {"excludes": excludes} if excludes else None
        r = self._c.post(f"/v1/sandbox/{sandbox_id}/persist", params=params, timeout=300)
        r.raise_for_status()
        return r.content

    def close(self) -> None:
        self._c.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()
