"""Provider seam: Protocols and value types shared by every sandbox provider.

Errors carry only (status, code, message, method, path) — never argv, request bodies, or
headers, because `Box.run` embeds exported secrets in argv.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol


@dataclass
class ExecResult:
    stdout_bytes: bytes = b""
    stderr_bytes: bytes = b""
    exit_code: int | None = None
    error: str | None = None

    @property
    def stdout(self) -> str:
        return self.stdout_bytes.decode("utf-8", "replace")

    @property
    def stderr(self) -> str:
        return self.stderr_bytes.decode("utf-8", "replace")

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and self.error is None


class ProviderError(Exception):
    """Any non-2xx HTTP response or SSE `error` event from a provider."""

    def __init__(
        self,
        status: int,
        code: str | None,
        message: str,
        method: str,
        path: str,
    ):
        self.status = status
        self.code = code
        self.message = message
        self.method = method
        self.path = path
        super().__init__(f"{method} {path} -> {status} {code or '-'}: {message}")

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(status={self.status!r}, code={self.code!r}, "
            f"message={self.message!r}, method={self.method!r}, path={self.path!r})"
        )


class CapacityError(ProviderError):
    """`capacity_exceeded`: the pool is full (every call, including DELETE, returns 503)."""


class PtyConn(Protocol):
    close_code: int | None
    last_error: str | None

    def send(self, data: bytes) -> None: ...
    def resize(self, cols: int, rows: int) -> None: ...
    def recv(self) -> bytes | None: ...
    def close(self) -> None: ...


class Box(Protocol):
    id: str

    def run(
        self,
        script: str,
        *,
        env: dict[str, str] | None = None,
        timeout: int = 600,
        on_stdout: Callable[[str], None] | None = None,
        on_stderr: Callable[[str], None] | None = None,
    ) -> ExecResult: ...
    def put(self, path: str, data: bytes) -> None: ...
    def pty(self, cols: int, rows: int, *, env: dict[str, str]) -> PtyConn: ...
    def destroy(self) -> None: ...


class Provider(Protocol):
    def create(self) -> Box: ...
