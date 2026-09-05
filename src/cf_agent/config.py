"""`$HERDR_PLUGIN_CONFIG_DIR/config.toml` first, env vars as fallback.

Secrets: `bridge_key` (env `CF_BRIDGE_KEY`) and `openrouter_key` (env `OPENROUTER_API_KEY`).
Non-secrets: `bridge_url` (`CF_BRIDGE_URL`), `model` (`CF_AGENT_MODEL`), `deliver`
(`CF_AGENT_DELIVER`, `pr` | `apply`, default `pr`). File wins over env.
The file must not be group/world readable (ssh semantics). `Config.redacted()` is the only
printable form; `str`/`repr` never contain key values, and neither does any exception raised
here.
"""

from __future__ import annotations

import os
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

DEFAULT_MODEL = (
    "openrouter/deepseek/deepseek-v4-flash-0731"  # tool-capable, ~10x cheaper than Sonnet
)
MODEL_PREFIX = "openrouter/"  # OpenCode model ids are <provider>/<model id>
DELIVER_MODES = ("pr", "apply")
DEFAULT_DELIVER = "pr"
CONFIG_NAME = "config.toml"
MCP_ROOTS_KEY = "mcp_roots"

SECRETS = ("bridge_key", "openrouter_key")
REQUIRED = ("bridge_url", "bridge_key", "openrouter_key")
ENV_NAMES = {
    "bridge_url": "CF_BRIDGE_URL",
    "bridge_key": "CF_BRIDGE_KEY",
    "openrouter_key": "OPENROUTER_API_KEY",
    "model": "CF_AGENT_MODEL",
    "deliver": "CF_AGENT_DELIVER",
}

Source = Literal["file", "env"]
REDACTED = "<redacted>"


class ConfigError(Exception):
    pass


class MissingSecret(ConfigError):
    """A required key is absent from both the file and the environment."""

    def __init__(self, name: str, path: Path):
        self.name = name
        self.path = path
        super().__init__(f"missing {name}: set it in {path} or via env {ENV_NAMES[name]}")


@dataclass(repr=False)
class Config:
    bridge_url: str
    bridge_key: str
    openrouter_key: str
    model: str = DEFAULT_MODEL
    deliver: str = DEFAULT_DELIVER  # "pr" | "apply"
    # Directories the MCP server may launch/destroy sandboxes for (`mcp_roots` in the file,
    # or env CF_AGENT_MCP_ROOTS). Empty means the MCP server refuses every worktree: an
    # assistant reading untrusted repo content must not be able to mirror an arbitrary
    # directory (`~`, `~/.password-store`) into a third-party sandbox.
    mcp_roots: tuple[str, ...] = ()
    path: Path | None = None
    _sources: dict[str, Source] = field(default_factory=dict)

    def sources(self) -> dict[str, Source]:
        """Which source (`file` | `env`) each secret came from, by field name."""
        return {name: self._sources[name] for name in SECRETS if name in self._sources}

    def redacted(self) -> dict[str, Any]:
        return {
            "bridge_url": self.bridge_url,
            "bridge_key": REDACTED,
            "openrouter_key": REDACTED,
            "model": self.model,
            "deliver": self.deliver,
            "mcp_roots": list(self.mcp_roots),
            "path": None if self.path is None else str(self.path),
            "sources": self.sources(),
        }

    def __repr__(self) -> str:
        r = self.redacted()
        body = ", ".join(f"{k}={v!r}" for k, v in r.items())
        return f"Config({body})"

    __str__ = __repr__


def config_dir(env: dict[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    # Herdr sets this for plugin processes; a plain shell gets Herdr's default layout.
    d = env.get("HERDR_PLUGIN_CONFIG_DIR")
    return Path(d) if d else Path.home() / ".config/herdr/plugins/config/mdpan.cf-sandbox"


def _ensure_dir(d: Path) -> None:
    """Create with 0700 on first use; tighten an existing dir that is looser than that."""
    if not d.exists():
        d.mkdir(parents=True, mode=0o700)
        os.chmod(d, 0o700)  # mkdir mode is subject to umask
        return
    if not d.is_dir():
        raise ConfigError(f"{d} is not a directory")
    if stat.S_IMODE(d.stat().st_mode) & 0o077:
        os.chmod(d, 0o700)


def _read_file(path: Path) -> dict[str, Any]:
    try:
        st = path.stat()
    except FileNotFoundError:
        return {}
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise ConfigError(f"{CONFIG_NAME} is group/world readable; chmod 600 {path}")
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        # TOMLDecodeError carries line/col and a short excerpt of the offending token; that is
        # never a full key, but to be safe report only the position.
        raise ConfigError(f"{path}: invalid TOML ({exc.__class__.__name__})") from None
    for name in ENV_NAMES:
        if name in data and not isinstance(data[name], str):
            raise ConfigError(f"{path}: {name} must be a string")
    if MCP_ROOTS_KEY in data:
        roots = data[MCP_ROOTS_KEY]
        if not isinstance(roots, list) or not all(isinstance(r, str) for r in roots):
            raise ConfigError(f"{path}: {MCP_ROOTS_KEY} must be a list of strings")
    return data


def load(config_dir_: str | Path | None = None, *, env: dict[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    d = Path(config_dir_) if config_dir_ is not None else config_dir(env)
    _ensure_dir(d)
    path = d / CONFIG_NAME
    data = _read_file(path)

    values: dict[str, str] = {}
    sources: dict[str, Source] = {}
    # File first, env as fallback. The file is where the spend-capped OpenRouter key lives; a
    # stray `OPENROUTER_API_KEY` in the shell that started Herdr must not silently replace it
    # (live finding 2026-09-05: sessions billed to the uncapped shell key while the capped
    # key in config.toml sat unused).
    for name, env_name in ENV_NAMES.items():
        if data.get(name):
            values[name] = data[name]
            sources[name] = "file"
        elif env.get(env_name):
            values[name] = env[env_name]
            sources[name] = "env"
    for name in REQUIRED:
        if name not in values:
            raise MissingSecret(name, path)
    model = values.get("model", DEFAULT_MODEL)
    if not model.startswith(MODEL_PREFIX):
        # OpenCode resolves models as <provider>/<id>; a bare OpenRouter id silently falls
        # back to OpenCode's default OpenRouter model, which has no tool use.
        raise ConfigError(
            f"model must start with {MODEL_PREFIX!r} (got {model!r}); e.g. {MODEL_PREFIX}{model}"
        )
    deliver = values.get("deliver", DEFAULT_DELIVER)
    if deliver not in DELIVER_MODES:
        raise ConfigError(
            f"deliver must be one of {', '.join(DELIVER_MODES)} (got {deliver!r}); "
            f"set it in {path} or via env {ENV_NAMES['deliver']}"
        )

    return Config(
        bridge_url=values["bridge_url"],
        bridge_key=values["bridge_key"],
        openrouter_key=values["openrouter_key"],
        model=model,
        deliver=deliver,
        mcp_roots=tuple(data.get(MCP_ROOTS_KEY) or ()),
        path=path,
        _sources={k: sources[k] for k in SECRETS},
    )
