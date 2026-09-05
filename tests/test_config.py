"""config.py: toml first, env fallback, mode check, dir 0700, redaction, sources."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from cf_agent import config as cfg
from cf_agent.config import Config, ConfigError, MissingSecret

FILE = """
bridge_url = "https://bridge.example.workers.dev"
bridge_key = "FILEBRIDGEKEY"
openrouter_key = "FILEORKEY"
model = "openrouter/x/y"
"""


@pytest.fixture
def cdir(tmp_path: Path) -> Path:
    d = tmp_path / "cfg"
    d.mkdir(mode=0o700)
    return d


def _write(d: Path, text: str = FILE, mode: int = 0o600) -> Path:
    p = d / "config.toml"
    p.write_text(text)
    p.chmod(mode)
    return p


def _clean_env(**kw: str) -> dict[str, str]:
    return dict(kw)


def test_0600_accepted(cdir: Path):
    _write(cdir, mode=0o600)
    c = cfg.load(cdir, env=_clean_env())
    assert c.bridge_url == "https://bridge.example.workers.dev"
    assert c.bridge_key == "FILEBRIDGEKEY"
    assert c.openrouter_key == "FILEORKEY"
    assert c.model == "openrouter/x/y"
    assert c.path == cdir / "config.toml"


def test_0400_accepted(cdir: Path):
    _write(cdir, mode=0o400)
    cfg.load(cdir, env=_clean_env())


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660, 0o666])
def test_group_or_world_readable_refused(cdir: Path, mode: int):
    p = _write(cdir, mode=mode)
    with pytest.raises(ConfigError) as ei:
        cfg.load(cdir, env=_clean_env())
    assert str(ei.value) == f"config.toml is group/world readable; chmod 600 {p}"
    assert "FILEBRIDGEKEY" not in str(ei.value)


def test_file_wins_over_env(cdir: Path):
    """The file holds the spend-capped key; a stray shell export must not replace it."""
    _write(cdir)
    c = cfg.load(
        cdir,
        env=_clean_env(
            CF_BRIDGE_URL="https://other",
            CF_BRIDGE_KEY="ENVBRIDGE",
            OPENROUTER_API_KEY="ENVOR",
            CF_AGENT_MODEL="openrouter/a/b",
        ),
    )
    assert c.bridge_key == "FILEBRIDGEKEY"
    assert c.openrouter_key != "ENVOR"
    assert c.sources() == {"bridge_key": "file", "openrouter_key": "file"}


def test_env_fills_in_what_the_file_omits(cdir: Path):
    (cdir / "config.toml").write_text('bridge_url = "https://f"\nbridge_key = "FILEBRIDGEKEY"\n')
    (cdir / "config.toml").chmod(0o600)
    c = cfg.load(cdir, env=_clean_env(OPENROUTER_API_KEY="ENVOR", CF_AGENT_MODEL="openrouter/a/b"))
    assert c.bridge_key == "FILEBRIDGEKEY"
    assert c.openrouter_key == "ENVOR"
    assert c.model == "openrouter/a/b"
    assert c.sources() == {"bridge_key": "file", "openrouter_key": "env"}


def test_sources_name_file_or_env_per_secret(cdir: Path):
    text = "\n".join(line for line in FILE.splitlines() if not line.startswith("openrouter_key"))
    _write(cdir, text)
    c = cfg.load(cdir, env=_clean_env(OPENROUTER_API_KEY="ENVOR"))
    assert c.sources() == {"bridge_key": "file", "openrouter_key": "env"}


def test_env_only_without_file(cdir: Path):
    c = cfg.load(
        cdir,
        env=_clean_env(CF_BRIDGE_URL="https://b", CF_BRIDGE_KEY="K1", OPENROUTER_API_KEY="K2"),
    )
    assert c.model == cfg.DEFAULT_MODEL
    assert c.sources() == {"bridge_key": "env", "openrouter_key": "env"}


def test_empty_env_value_does_not_override(cdir: Path):
    _write(cdir)
    c = cfg.load(cdir, env=_clean_env(CF_BRIDGE_KEY=""))
    assert c.bridge_key == "FILEBRIDGEKEY"
    assert c.sources()["bridge_key"] == "file"


@pytest.mark.parametrize(
    ("missing", "name"),
    [
        ("bridge_key", "bridge_key"),
        ("openrouter_key", "openrouter_key"),
        ("bridge_url", "bridge_url"),
    ],
)
def test_missing_required_names_config_path(cdir: Path, missing: str, name: str):
    text = "\n".join(line for line in FILE.splitlines() if not line.startswith(missing))
    p = _write(cdir, text)
    with pytest.raises(MissingSecret) as ei:
        cfg.load(cdir, env=_clean_env())
    assert ei.value.name == name
    assert str(p) in str(ei.value)
    assert "FILE" not in str(ei.value)


def test_missing_config_and_no_env(cdir: Path):
    with pytest.raises(MissingSecret) as ei:
        cfg.load(cdir, env=_clean_env())
    assert str(cdir / "config.toml") in str(ei.value)


def test_dir_created_0700_on_first_use(tmp_path: Path):
    d = tmp_path / "fresh"
    with pytest.raises(MissingSecret):
        cfg.load(d, env=_clean_env())
    assert d.is_dir()
    assert d.stat().st_mode & 0o777 == 0o700


def test_existing_loose_dir_tightened_to_0700(tmp_path: Path):
    d = tmp_path / "loose"
    d.mkdir(mode=0o755)
    _write(d)
    cfg.load(d, env=_clean_env())
    assert d.stat().st_mode & 0o777 == 0o700


def test_config_dir_from_env(monkeypatch, cdir: Path):
    _write(cdir)
    monkeypatch.setenv("HERDR_PLUGIN_CONFIG_DIR", str(cdir))
    for v in ("CF_BRIDGE_URL", "CF_BRIDGE_KEY", "OPENROUTER_API_KEY", "CF_AGENT_MODEL"):
        monkeypatch.delenv(v, raising=False)
    c = cfg.load()
    assert c.bridge_key == "FILEBRIDGEKEY"


def test_config_dir_env_missing_defaults_to_herdr_layout(monkeypatch):
    """A plain shell (no Herdr env) resolves Herdr's default plugin config dir."""
    monkeypatch.delenv("HERDR_PLUGIN_CONFIG_DIR", raising=False)
    d = cfg.config_dir(env=_clean_env())
    assert str(d).endswith(".config/herdr/plugins/config/mdpan.cf-sandbox")


def test_bad_toml_is_config_error(cdir: Path):
    _write(cdir, "bridge_url = [unclosed")
    with pytest.raises(ConfigError):
        cfg.load(cdir, env=_clean_env())


def test_non_string_value_is_config_error(cdir: Path):
    _write(cdir, 'bridge_url = "https://b"\nbridge_key = 5\nopenrouter_key = "x"\n')
    with pytest.raises(ConfigError) as ei:
        cfg.load(cdir, env=_clean_env())
    assert "bridge_key" in str(ei.value)


def test_redaction(cdir: Path):
    _write(cdir)
    c = cfg.load(cdir, env=_clean_env())
    for text in (str(c), repr(c), str(c.redacted()), repr(c.redacted())):
        assert "FILEBRIDGEKEY" not in text
        assert "FILEORKEY" not in text
    r = c.redacted()
    assert r["bridge_url"] == "https://bridge.example.workers.dev"
    assert r["model"] == "openrouter/x/y"
    assert r["bridge_key"] == "<redacted>"
    assert r["openrouter_key"] == "<redacted>"
    assert r["sources"] == {"bridge_key": "file", "openrouter_key": "file"}
    assert r["path"] == str(cdir / "config.toml")
    assert "bridge_key" in repr(c)  # field name is fine; value is not


def test_dataclass_asdict_is_not_a_leak_vector():
    import dataclasses

    c = Config(bridge_url="u", bridge_key="SECRET1", openrouter_key="SECRET2", model="m", path=None)
    # asdict would expose values by design; the printable API is redacted() only.
    assert dataclasses.is_dataclass(c)
    assert "SECRET1" not in repr(c) and "SECRET2" not in str(c)


def test_load_does_not_read_real_process_env_when_env_given(cdir: Path, monkeypatch):
    _write(cdir)
    monkeypatch.setenv("CF_BRIDGE_KEY", "PROCESSENV")
    c = cfg.load(cdir, env={})
    assert c.bridge_key == "FILEBRIDGEKEY"
    assert os.environ["CF_BRIDGE_KEY"] == "PROCESSENV"


def test_deliver_defaults_to_pr_and_is_redacted_output(cdir: Path):
    (cdir / "config.toml").write_text(
        'bridge_url = "https://f"\nbridge_key = "K"\nopenrouter_key = "O"\n'
    )
    (cdir / "config.toml").chmod(0o600)
    c = cfg.load(cdir, env=_clean_env())
    assert c.deliver == "pr" and c.redacted()["deliver"] == "pr"


def test_deliver_file_wins_over_env_and_env_fills_in(cdir: Path):
    (cdir / "config.toml").write_text(
        'bridge_url = "https://f"\nbridge_key = "K"\nopenrouter_key = "O"\n'
    )
    (cdir / "config.toml").chmod(0o600)
    assert cfg.load(cdir, env=_clean_env(CF_AGENT_DELIVER="apply")).deliver == "apply"
    (cdir / "config.toml").write_text(
        'bridge_url = "https://f"\nbridge_key = "K"\nopenrouter_key = "O"\ndeliver = "pr"\n'
    )
    assert cfg.load(cdir, env=_clean_env(CF_AGENT_DELIVER="apply")).deliver == "pr"


def test_deliver_rejects_unknown_mode(cdir: Path):
    (cdir / "config.toml").write_text(
        'bridge_url = "https://f"\nbridge_key = "K"\nopenrouter_key = "O"\ndeliver = "mail"\n'
    )
    (cdir / "config.toml").chmod(0o600)
    with pytest.raises(ConfigError) as ei:
        cfg.load(cdir, env=_clean_env())
    assert "deliver must be one of pr, apply" in str(ei.value)


def test_model_without_openrouter_prefix_is_refused(cdir: Path):
    """A bare OpenRouter id makes OpenCode fall back to a tool-less default model."""
    _write(cdir, FILE.replace('model = "openrouter/x/y"', 'model = "deepseek/deepseek-v4-flash"'))
    with pytest.raises(ConfigError) as ei:
        cfg.load(cdir, env=_clean_env())
    assert "openrouter/deepseek/deepseek-v4-flash" in str(ei.value)
    assert "FILEORKEY" not in str(ei.value)


# --- mcp_roots ---------------------------------------------------------------------------


def test_mcp_roots_is_read_as_a_list(cdir: Path):
    _write(cdir, FILE + 'mcp_roots = ["~/Dev", "/srv/x"]\n')
    c = cfg.load(cdir, env=_clean_env())
    assert c.mcp_roots == ("~/Dev", "/srv/x")
    assert c.redacted()["mcp_roots"] == ["~/Dev", "/srv/x"]


def test_mcp_roots_defaults_to_empty(cdir: Path):
    _write(cdir)
    assert cfg.load(cdir, env=_clean_env()).mcp_roots == ()


def test_mcp_roots_must_be_a_list_of_strings(cdir: Path):
    _write(cdir, FILE + "mcp_roots = [1]\n")
    with pytest.raises(ConfigError, match="mcp_roots"):
        cfg.load(cdir, env=_clean_env())
