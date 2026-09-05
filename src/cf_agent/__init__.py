"""cf-agent: disposable Cloudflare Sandboxes driven over the Sandbox Bridge HTTP API.

`BridgeClient` and `ExecResult` are resolved lazily so that `python -m cf_agent pane` /
`pane-closed` can import `cf_agent.state` without loading httpx/websockets first.
"""

from __future__ import annotations

__all__ = ["BridgeClient", "ExecResult"]


def __getattr__(name: str):
    if name == "BridgeClient":
        from .bridge import BridgeClient

        return BridgeClient
    if name == "ExecResult":
        from .provider import ExecResult

        return ExecResult
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
