"""cli.py verbs with fakes for provider/state/herdr; the Herdr NDJSON helper; __main__ fast paths."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

import pytest
from click.testing import CliRunner

from cf_agent import cli, state
from cf_agent.config import Config
from cf_agent.provider import CapacityError, ExecResult, ProviderError
from cf_agent.pty import RESTORE_SEQ, ExitReason
from cf_agent.state import StateStore, Status

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True
    ).stdout


def make_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("hello\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    return repo


NEW_FILE_PATCH = b"""diff --git a/new.txt b/new.txt
new file mode 100644
index 0000000..ce01362
--- /dev/null
+++ b/new.txt
@@ -0,0 +1 @@
+hello
"""

CONFLICT_PATCH = b"""diff --git a/a.txt b/a.txt
index 3b18e51..3bd1f0e 100644
--- a/a.txt
+++ b/a.txt
@@ -1 +1,2 @@
-nothing like this
+foo
+bar
"""


# ---------------------------------------------------------------- fakes


class FakePtyConn:
    close_code = 1011
    last_error = None

    def __init__(self):
        self.sent: list[bytes] = []

    def send(self, data):
        self.sent.append(data)

    def resize(self, cols, rows):
        pass

    def recv(self):
        return None

    def close(self):
        pass


class FakeBox:
    def __init__(self, id="box-1", *, diff=b"", diff_result=None, destroy_exc=None):
        self.id = id
        self.diff = diff
        self.diff_result = diff_result
        self.destroy_exc = destroy_exc
        self.destroyed = 0
        self.runs: list[str] = []
        self.puts: list[str] = []
        self.ptys: list[dict] = []
        self.conns: list[FakePtyConn] = []

    def run(self, script, *, env=None, timeout=600, on_stdout=None, on_stderr=None):
        self.runs.append(script)
        if "--name-only" in script:
            names = b"new.txt\n" if self.diff else b""
            return ExecResult(stdout_bytes=names, exit_code=0)
        if "--binary" in script:
            if self.diff_result is not None:
                if isinstance(self.diff_result, Exception):
                    raise self.diff_result
                return self.diff_result
            return ExecResult(stdout_bytes=self.diff, exit_code=0)
        return ExecResult(exit_code=0)

    def put(self, path, data):
        self.puts.append(path)

    def pty(self, cols, rows, *, env):
        self.ptys.append(dict(env))
        conn = FakePtyConn()
        self.conns.append(conn)
        return conn

    def destroy(self):
        self.destroyed += 1
        if self.destroy_exc is not None:
            raise self.destroy_exc


class FakeBackend:
    def __init__(self, *, create_exc=None, boxes: dict[str, FakeBox] | None = None):
        self.create_exc = create_exc
        self.boxes = boxes or {}
        self.created: list[FakeBox] = []
        self.stats = {"assigned": 1, "maxInstances": 3}

    def create(self):
        if self.create_exc is not None:
            raise self.create_exc
        box = FakeBox(id=f"box-{len(self.created) + 1}", diff=NEW_FILE_PATCH)
        self.created.append(box)
        self.boxes[box.id] = box
        return box

    def box(self, sandbox_id):
        return self.boxes.setdefault(sandbox_id, FakeBox(id=sandbox_id, diff=NEW_FILE_PATCH))

    def pool_stats(self):
        return self.stats


class FakeHerdr:
    def __init__(self, *, pane_id="pane-9", fail: set[str] | None = None):
        self.calls: list[tuple[str, dict]] = []
        self.pane_id = pane_id
        self.fail = fail or set()

    def __call__(self, method, params, **kw):
        self.calls.append((method, params))
        if method in self.fail:
            raise cli.HerdrError("boom", "failed")
        if method == "plugin.pane.open":
            return {"plugin_pane": {"pane": {"pane_id": self.pane_id}}}
        if method == "notification.show":
            return {"reason": "shown"}
        return {}


def fake_config() -> Config:
    return Config(
        bridge_url="https://bridge.example",
        bridge_key="BRIDGESECRET",
        openrouter_key="ORSECRET",
        model="openrouter/x/y",
        path=Path("/cfg/config.toml"),
        _sources={"bridge_key": "env", "openrouter_key": "file"},
    )


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    sdir = tmp_path / "state"
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(sdir))
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(tmp_path / "nope.sock"))
    monkeypatch.delenv("HERDR_PLUGIN_CONTEXT_JSON", raising=False)
    monkeypatch.delenv("HERDR_PLUGIN_EVENT_JSON", raising=False)
    monkeypatch.setattr(cli, "PAUSE_S", 0)
    monkeypatch.setattr(cli, "load_config", fake_config)
    backend = FakeBackend()
    monkeypatch.setattr(cli, "make_backend", lambda cfg, **kw: backend)
    herdr = FakeHerdr()
    monkeypatch.setattr(cli, "herdr_request", herdr)
    return {"state": sdir, "backend": backend, "herdr": herdr, "tmp": tmp_path}


def store_of(env) -> StateStore:
    return StateStore(env["state"])


def ctx_env(workspace: Path, focused: Path | None = None, pane="pane-0") -> dict[str, str]:
    ctx = {
        "workspace_cwd": str(workspace),
        "focused_pane_cwd": str(focused or workspace),
        "focused_pane_id": pane,
    }
    return {"HERDR_PLUGIN_CONTEXT_JSON": json.dumps(ctx)}


def invoke(args, env_extra=None):
    return CliRunner().invoke(cli.cli, args, env=env_extra or {}, catch_exceptions=False)


def result_line(output: str) -> dict:
    first = output.splitlines()[0]
    assert first.startswith("CF_AGENT_RESULT: "), output
    return json.loads(first[len("CF_AGENT_RESULT: ") :])


# ---------------------------------------------------------------- herdr helper


def _serve_once(path: Path, reply_fn, *, preface: list[dict] | None = None):
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    srv.listen(1)
    got: list[dict] = []

    def run():
        conn, _ = srv.accept()
        with conn:
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
            req = json.loads(buf.split(b"\n", 1)[0])
            got.append(req)
            for p in preface or []:
                conn.sendall((json.dumps(p) + "\n").encode())
            conn.sendall((json.dumps(reply_fn(req)) + "\n").encode())
        srv.close()

    threading.Thread(target=run, daemon=True).start()
    return got


def test_herdr_request_ndjson_roundtrip(tmp_path, monkeypatch):
    sock = tmp_path / "h.sock"
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(sock))
    got = _serve_once(
        sock,
        lambda req: {"id": req["id"], "result": {"ok": True}},
        preface=[{"event": "layout.changed"}, {"id": "other", "result": {}}],
    )
    res = cli.herdr_request("notification.show", {"title": "t"})
    assert res == {"ok": True}
    assert got[0]["method"] == "notification.show" and got[0]["params"] == {"title": "t"}
    assert isinstance(got[0]["id"], str) and got[0]["id"]


def test_herdr_request_error_reply_raises(tmp_path, monkeypatch):
    sock = tmp_path / "h.sock"
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(sock))
    _serve_once(sock, lambda req: {"id": req["id"], "error": {"code": "x", "message": "bad"}})
    with pytest.raises(cli.HerdrError) as ei:
        cli.herdr_request("plugin.pane.open", {})
    assert ei.value.code == "x"


def test_herdr_request_without_socket_raises(monkeypatch):
    monkeypatch.delenv("HERDR_SOCKET_PATH", raising=False)
    with pytest.raises(cli.HerdrError):
        cli.herdr_request("x", {})


def test_notify_prints_and_swallows_failures(monkeypatch, capsys):
    def boom(method, params, **kw):
        raise cli.HerdrError("no", "socket")

    monkeypatch.setattr(cli, "herdr_request", boom)
    cli.notify("Title", "body text")
    out = capsys.readouterr().out
    assert "Title" in out and "body text" in out


def test_notify_non_shown_reason_is_non_fatal(monkeypatch, capsys):
    monkeypatch.setattr(cli, "herdr_request", lambda m, p, **kw: {"reason": "rate_limited"})
    cli.notify("T", "b")
    assert "T" in capsys.readouterr().out


# ---------------------------------------------------------------- worktree resolution


def test_resolve_worktree_prefers_workspace(tmp_path):
    repo = make_repo(tmp_path)
    sub = repo / "sub"
    sub.mkdir()
    assert cli.resolve_worktree({"workspace_cwd": str(repo), "focused_pane_cwd": str(sub)}) == (
        repo.resolve()
    )


def test_resolve_worktree_uses_focused_when_outside_workspace(tmp_path):
    repo = make_repo(tmp_path, "ws")
    other = make_repo(tmp_path, "other")
    got = cli.resolve_worktree({"workspace_cwd": str(repo), "focused_pane_cwd": str(other)})
    assert got == other.resolve()


def test_resolve_worktree_falls_back_to_focused_when_workspace_not_git(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    repo = make_repo(tmp_path)
    got = cli.resolve_worktree({"workspace_cwd": str(plain), "focused_pane_cwd": str(repo)})
    assert got == repo.resolve()


def test_resolve_worktree_raises_when_neither_is_git(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(cli.NotAWorktree):
        cli.resolve_worktree({"workspace_cwd": str(plain), "focused_pane_cwd": str(plain)})


# ---------------------------------------------------------------- open


def test_open_writes_record_opens_pane_and_prints_result_first(env, tmp_path):
    repo = make_repo(tmp_path)
    res = invoke(["open"], ctx_env(repo, pane="pane-0"))
    assert res.exit_code == 0, res.output
    r = result_line(res.output)
    assert r["sources"] == {"bridge_key": "env", "openrouter_key": "file"}
    assert r["pane_id"] == "pane-9"
    assert "BRIDGESECRET" not in res.output and "ORSECRET" not in res.output

    st = store_of(env)
    key = state.key_for(repo)
    rec = st.read(key)
    assert rec is not None
    assert rec.status == Status.PROVISIONING
    assert rec.pane_id == "pane-9" and rec.claim and rec.worktree == str(repo.resolve())
    assert st.key_for_pane("pane-9") == key

    method, params = env["herdr"].calls[0]
    assert method == "plugin.pane.open"
    assert params["plugin_id"] == cli.PLUGIN_ID
    assert params["entrypoint"] == "opencode"
    assert params["placement"] == "split"
    assert params["target_pane_id"] == "pane-0"
    assert params["direction"] == "right"
    assert params["cwd"] == str(repo.resolve())
    assert params["focus"] is True
    assert params["env"] == {
        "HERDR_AGENT": "opencode",
        "CF_AGENT_WORKTREE": str(repo.resolve()),
        "CF_AGENT_LAUNCH": rec.claim,
    }


def test_open_not_a_worktree_exits_1(env, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    res = invoke(["open"], ctx_env(plain))
    assert res.exit_code == 1
    assert result_line(res.output)["error"]
    assert not env["herdr"].calls or env["herdr"].calls[0][0] == "notification.show"


def test_open_missing_secret_names_config_path(env, tmp_path, monkeypatch):
    from cf_agent.config import MissingSecret

    def bad():
        raise MissingSecret("bridge_key", Path("/cfg/config.toml"))

    monkeypatch.setattr(cli, "load_config", bad)
    repo = make_repo(tmp_path)
    res = invoke(["open"], ctx_env(repo))
    assert res.exit_code == 1
    assert "/cfg/config.toml" in res.output
    assert any(m == "notification.show" for m, _ in env["herdr"].calls)


@pytest.mark.parametrize("status", [Status.PROVISIONING, Status.DESTROYING])
def test_open_already_open_by_status(env, tmp_path, status):
    repo = make_repo(tmp_path)
    st = store_of(env)
    key = state.key_for(repo)
    st.update(key, lambda _r: state.Record(worktree=str(repo), status=status, claim="old"))
    res = invoke(["open"], ctx_env(repo))
    assert res.exit_code == 0
    assert "already open" in res.output
    assert st.read(key).claim == "old"
    assert not any(m == "plugin.pane.open" for m, _ in env["herdr"].calls)


def test_open_already_open_by_live_pid(env, tmp_path):
    repo = make_repo(tmp_path)
    st = store_of(env)
    key = state.key_for(repo)
    me = os.getpid()
    st.update(
        key,
        lambda _r: state.Record(
            worktree=str(repo),
            status=Status.KILLED,
            claim="old",
            pane_pid=me,
            pane_pid_start=state.pid_start(me),
        ),
    )
    res = invoke(["open"], ctx_env(repo))
    assert res.exit_code == 0 and "already open" in res.output


def test_open_replaces_dead_record_without_sandbox(env, tmp_path):
    repo = make_repo(tmp_path)
    st = store_of(env)
    key = state.key_for(repo)
    st.update(
        key,
        lambda _r: state.Record(
            worktree=str(repo), status=Status.KILLED, claim="old", pane_pid=2**22 - 1
        ),
    )
    res = invoke(["open"], ctx_env(repo))
    assert res.exit_code == 0, res.output
    assert st.read(key).claim != "old"


def test_open_tears_down_dead_record_with_sandbox_first(env, tmp_path):
    repo = make_repo(tmp_path)
    st = store_of(env)
    key = state.key_for(repo)
    st.update(
        key,
        lambda _r: state.Record(
            worktree=str(repo),
            status=Status.KILLED,
            claim="old",
            sandbox_id="stale-1",
            pane_pid=2**22 - 1,
        ),
    )
    res = invoke(["open"], ctx_env(repo))
    assert res.exit_code == 0, res.output
    assert env["backend"].boxes["stale-1"].destroyed == 1
    assert (repo / "new.txt").read_text() == "hello\n"  # pulled before the new open
    assert st.read(key).claim != "old"


def test_open_retries_orphans_first(env, tmp_path):
    repo = make_repo(tmp_path)
    st = store_of(env)
    st.update(
        "other-deadbeef",
        lambda _r: state.Record(
            worktree="/x", status=Status.ORPHAN, sandbox_id="orphan-1", next_retry_at=0
        ),
    )
    res = invoke(["open"], ctx_env(repo))
    assert res.exit_code == 0, res.output
    assert env["backend"].boxes["orphan-1"].destroyed == 1
    assert st.read("other-deadbeef") is None


def test_open_pane_rpc_failure_removes_record(env, tmp_path):
    env["herdr"].fail.add("plugin.pane.open")
    repo = make_repo(tmp_path)
    res = invoke(["open"], ctx_env(repo))
    assert res.exit_code == 1
    assert store_of(env).read(state.key_for(repo)) is None


# ---------------------------------------------------------------- pane


def prep_pane(env, repo: Path, monkeypatch, reasons: list[ExitReason]) -> tuple[str, str]:
    st = store_of(env)
    key = state.key_for(repo)
    claim = "claim-1"
    st.update(
        key,
        lambda _r: state.Record(
            worktree=str(repo), status=Status.PROVISIONING, claim=claim, pane_id="pane-9"
        ),
    )
    st.map_pane("pane-9", key)
    seq = deque(reasons)

    def fake_run_pty(conn, *, on_ready, keepalive_s=45, **kw):
        on_ready()
        return seq.popleft()

    monkeypatch.setattr(cli, "run_pty", fake_run_pty)
    monkeypatch.setenv("CF_AGENT_WORKTREE", str(repo))
    monkeypatch.setenv("CF_AGENT_LAUNCH", claim)
    return key, claim


def test_pane_remote_exit_pulls_applies_and_destroys(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    key, _ = prep_pane(env, repo, monkeypatch, [ExitReason.REMOTE_EXIT])
    statuses: list[str] = []
    orig = StateStore._write

    def spy(self, k, rec):
        statuses.append(rec.status.value)
        orig(self, k, rec)

    monkeypatch.setattr(StateStore, "_write", spy)
    res = invoke(["pane"])
    assert res.exit_code == 0, res.output
    box = env["backend"].created[0]
    assert box.puts == ["/workspace/.cf-agent/tty.py", "/workspace/.cf-agent/upload.tar"]
    assert box.ptys == [{"OPENROUTER_API_KEY": "ORSECRET"}]
    assert box.conns[0].sent == [cli.AGENT_LAUNCH.encode()]
    assert box.destroyed == 1
    assert (repo / "new.txt").read_text() == "hello\n"
    assert store_of(env).read(key) is None
    assert store_of(env).key_for_pane("pane-9") is None
    assert statuses[0] == "starting"
    assert "ready" in statuses and "self_exiting" in statuses
    assert "applied" in res.output
    assert "ORSECRET" not in res.output and "BRIDGESECRET" not in res.output
    patches = list((env["state"] / "patches").glob("*.patch"))
    assert len(patches) == 1


def test_pane_records_pid_and_sandbox_before_pty(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    key, _ = prep_pane(env, repo, monkeypatch, [ExitReason.REMOTE_EXIT])
    seen: list[state.Record] = []

    def fake_run_pty(conn, *, on_ready, **kw):
        seen.append(store_of(env).read(key))
        return ExitReason.REMOTE_EXIT

    monkeypatch.setattr(cli, "run_pty", fake_run_pty)
    invoke(["pane"])
    rec = seen[0]
    assert rec.status == Status.READY
    assert rec.sandbox_id == "box-1"
    assert rec.session_id
    assert rec.pane_pid == os.getpid()
    assert rec.pane_pid_start == state.pid_start(os.getpid())


def test_pane_claim_mismatch_exits_3(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    key, _ = prep_pane(env, repo, monkeypatch, [])
    monkeypatch.setenv("CF_AGENT_LAUNCH", "wrong")
    res = invoke(["pane"])
    assert res.exit_code == 3
    assert env["backend"].created == []
    assert store_of(env).read(key).status == Status.PROVISIONING


def test_pane_capacity_error_exits_2_with_pool_stats(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    prep_pane(env, repo, monkeypatch, [])
    env["backend"].create_exc = CapacityError(503, "capacity_exceeded", "full", "POST", "/v1")
    res = invoke(["pane"])
    assert res.exit_code == 2
    assert "pool full" in res.output and '"maxInstances": 3' in res.output


def test_pane_stdin_eof_writes_killed_and_exits_now(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    key, _ = prep_pane(env, repo, monkeypatch, [ExitReason.STDIN_EOF])

    class Exit(BaseException):
        pass

    def fake_exit(code):
        raise Exit(code)

    monkeypatch.setattr(os, "_exit", fake_exit)
    with pytest.raises(Exit):
        invoke(["pane"])
    rec = store_of(env).read(key)
    assert rec.status == Status.KILLED and rec.sandbox_id == "box-1"
    assert env["backend"].created[0].destroyed == 0
    assert env["backend"].created[0].runs[1:] == []  # no pull


def test_pane_pull_error_keeps_sandbox_exit_1(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    key, _ = prep_pane(env, repo, monkeypatch, [ExitReason.REMOTE_EXIT])
    orig_create = env["backend"].create

    def create():
        box = orig_create()
        box.diff_result = ExecResult(stderr_bytes=b"CF_AGENT_REPO_MISSING", exit_code=97)
        return box

    env["backend"].create = create
    res = invoke(["pane"])
    assert res.exit_code == 1
    assert "pull failed" in res.output and "destroy" in res.output
    rec = store_of(env).read(key)
    assert rec.status == Status.PULL_FAILED and rec.last_error
    assert env["backend"].created[0].destroyed == 0


def test_pane_delete_failure_marks_orphan(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    key, _ = prep_pane(env, repo, monkeypatch, [ExitReason.REMOTE_EXIT])
    orig_create = env["backend"].create

    def create():
        box = orig_create()
        box.destroy_exc = ProviderError(503, "capacity_exceeded", "full", "DELETE", "/v1/x")
        return box

    env["backend"].create = create
    res = invoke(["pane"])
    assert res.exit_code == 0
    rec = store_of(env).read(key)
    assert rec.status == Status.ORPHAN and rec.sandbox_id == "box-1"
    assert rec.last_patch and rec.last_patch["applied"] is True
    assert rec.next_retry_at > time.time()


def test_pane_lost_link_reconnects_then_exits(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    key, _ = prep_pane(env, repo, monkeypatch, [ExitReason.LOST_LINK, ExitReason.REMOTE_EXIT])
    monkeypatch.setattr(cli, "read_choice", lambda: "\n")
    res = invoke(["pane"])
    assert res.exit_code == 0, res.output
    box = env["backend"].created[0]
    assert len(box.ptys) == 2
    assert box.conns[1].sent == [cli.AGENT_RECONNECT.encode()]
    assert "connection lost" in res.output
    assert store_of(env).read(key) is None


@pytest.mark.parametrize("reason", [ExitReason.LOST_LINK, ExitReason.REMOTE_EXIT])
def test_pane_banner_follows_terminal_restore_with_crlf(env, tmp_path, monkeypatch, reason):
    """The banner is written only after run_pty's RESTORE_SEQ, each line CRLF-terminated."""
    repo = make_repo(tmp_path)
    prep_pane(env, repo, monkeypatch, [reason])
    monkeypatch.setattr(cli, "read_choice", lambda: "q\n")
    inner = cli.run_pty  # the prep_pane fake

    def fake_run_pty(conn, *, on_ready, **kw):
        r = inner(conn, on_ready=on_ready, **kw)
        sys.stdout.write(RESTORE_SEQ.decode())  # what the real run_pty's `finally` emits
        sys.stdout.flush()
        return r

    monkeypatch.setattr(cli, "run_pty", fake_run_pty)
    res = invoke(["pane"])
    assert res.exit_code == 0, res.output
    out = res.stdout_bytes  # raw: `res.output` normalises CRLF away
    text = b"connection lost" if reason is ExitReason.LOST_LINK else b"agent exited"
    assert out.index(RESTORE_SEQ) < out.index(text)
    line_start = out.index(text)
    assert out[line_start - 4 : line_start].endswith(b"\r\n")  # preceded by a blank CRLF line
    assert out[line_start : out.index(b"\n", line_start) + 1].endswith(b"\r\n")


def test_pane_lost_link_q_pulls_and_destroys(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    key, _ = prep_pane(env, repo, monkeypatch, [ExitReason.LOST_LINK])
    monkeypatch.setattr(cli, "read_choice", lambda: "q\n")
    res = invoke(["pane"])
    assert res.exit_code == 0, res.output
    box = env["backend"].created[0]
    assert len(box.ptys) == 1 and box.destroyed == 1
    assert (repo / "new.txt").exists()
    assert store_of(env).read(key) is None


def test_pane_lost_link_keeps_ready_while_waiting(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    key, _ = prep_pane(env, repo, monkeypatch, [ExitReason.LOST_LINK, ExitReason.REMOTE_EXIT])
    seen = []

    def choice():
        seen.append(store_of(env).read(key).status)
        return "\n"

    monkeypatch.setattr(cli, "read_choice", choice)
    invoke(["pane"])
    assert seen == [Status.READY]


def test_pane_push_failure_destroys_empty_sandbox(env, tmp_path, monkeypatch):
    from cf_agent import mirror

    repo = make_repo(tmp_path)
    key, _ = prep_pane(env, repo, monkeypatch, [])

    def bad_push(box, worktree, *, model):
        raise mirror.SandboxStartError("sandbox failed to start: 500")

    monkeypatch.setattr(cli.mirror, "push", bad_push)
    res = invoke(["pane"])
    assert res.exit_code == 1
    assert "sandbox failed to start" in res.output
    assert env["backend"].created[0].destroyed == 1
    assert store_of(env).read(key) is None


def test_pane_push_unexpected_exception_still_destroys_sandbox(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    key, _ = prep_pane(env, repo, monkeypatch, [])

    def bad_push(box, worktree, *, model):
        raise RuntimeError("boom")

    monkeypatch.setattr(cli.mirror, "push", bad_push)
    res = invoke(["pane"])
    assert res.exit_code == 1
    assert "mirror push failed" in res.output and "boom" in res.output
    assert env["backend"].created[0].destroyed == 1
    assert store_of(env).read(key) is None


def test_kill_handler_writes_killed_then_exits(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    st = store_of(env)
    key = state.key_for(repo)
    rec = state.Record(worktree=str(repo), status=Status.READY, sandbox_id="box-7")
    st.update(key, lambda _r: rec)
    monkeypatch.setattr(cli, "KILLED_WRITER", st.killed_writer(key, rec))
    exits = []
    monkeypatch.setattr(os, "_exit", lambda code: exits.append(code))
    cli._kill_handler(1, None)
    assert exits == [0]
    got = st.read(key)
    assert got.status == Status.KILLED and got.sandbox_id == "box-7"


def test_kill_handler_without_writer_just_exits(env, monkeypatch):
    monkeypatch.setattr(cli, "KILLED_WRITER", None)
    exits = []
    monkeypatch.setattr(os, "_exit", lambda code: exits.append(code))
    cli._kill_handler(15, None)
    assert exits == [0]


def test_pane_handler_disabled_during_self_exit_pull(env, tmp_path, monkeypatch):
    """During REMOTE_EXIT the on-disk record must stay self_exiting for the hook."""
    repo = make_repo(tmp_path)
    prep_pane(env, repo, monkeypatch, [ExitReason.REMOTE_EXIT])
    writers: list = []
    orig_pull = cli.mirror.pull

    def spy_pull(*a, **kw):
        writers.append(cli.KILLED_WRITER)
        return orig_pull(*a, **kw)

    monkeypatch.setattr(cli.mirror, "pull", spy_pull)
    invoke(["pane"])
    assert writers == [None]


# ---------------------------------------------------------------- pane-closed


def event_env(pane_id: str) -> dict[str, str]:
    ev = {
        "event": "pane_closed",
        "data": {"type": "pane_closed", "pane_id": pane_id, "workspace_id": "ws"},
    }
    return {"HERDR_PLUGIN_EVENT_JSON": json.dumps(ev)}


def test_pane_closed_without_mapping_exits_0_quietly(env):
    res = invoke(["pane-closed"], event_env("nope"))
    assert res.exit_code == 0
    assert env["herdr"].calls == []
    assert env["backend"].created == []


def seed(env, repo: Path, **fields) -> str:
    st = store_of(env)
    key = state.key_for(repo)
    st.update(key, lambda _r: state.Record(worktree=str(repo), **fields))
    st.map_pane("pane-9", key)
    return key


@pytest.mark.parametrize(
    "status",
    [
        Status.KILLED,
        Status.STARTING,
        Status.PROVISIONING,
        Status.READY,
        Status.PULL_FAILED,
    ],
)
def test_pane_closed_pulls_then_deletes(env, tmp_path, status):
    repo = make_repo(tmp_path)
    key = seed(env, repo, status=status, sandbox_id="box-5", pane_pid=2**22 - 1)
    res = invoke(["pane-closed"], event_env("pane-9"))
    assert res.exit_code == 0, res.output
    box = env["backend"].boxes["box-5"]
    assert box.destroyed == 1
    assert (repo / "new.txt").read_text() == "hello\n"
    assert store_of(env).read(key) is None
    assert store_of(env).key_for_pane("pane-9") is None
    assert any(m == "notification.show" for m, _ in env["herdr"].calls)


def test_pane_closed_check_failure_writes_patch_but_does_not_apply(env, tmp_path):
    repo = make_repo(tmp_path)
    key = seed(env, repo, status=Status.KILLED, sandbox_id="box-5", pane_pid=2**22 - 1)
    env["backend"].boxes["box-5"] = FakeBox(id="box-5", diff=CONFLICT_PATCH)
    res = invoke(["pane-closed"], event_env("pane-9"))
    assert res.exit_code == 0
    assert (repo / "a.txt").read_text() == "hello\n"
    assert len(list((env["state"] / "patches").glob("*.patch"))) == 1
    assert env["backend"].boxes["box-5"].destroyed == 1
    assert store_of(env).read(key) is None


def test_pane_closed_pull_error_keeps_sandbox(env, tmp_path):
    repo = make_repo(tmp_path)
    key = seed(env, repo, status=Status.KILLED, sandbox_id="box-5", pane_pid=2**22 - 1)
    env["backend"].boxes["box-5"] = FakeBox(
        id="box-5", diff_result=ProviderError(503, "capacity_exceeded", "full", "POST", "/e")
    )
    res = invoke(["pane-closed"], event_env("pane-9"))
    assert res.exit_code == 0
    assert env["backend"].boxes["box-5"].destroyed == 0
    rec = store_of(env).read(key)
    assert rec.status == Status.PULL_FAILED and rec.last_error
    assert "BRIDGESECRET" not in res.output


def test_pane_closed_self_exiting_live_pid_does_nothing(env, tmp_path):
    repo = make_repo(tmp_path)
    me = os.getpid()
    key = seed(
        env,
        repo,
        status=Status.SELF_EXITING,
        sandbox_id="box-5",
        pane_pid=me,
        pane_pid_start=state.pid_start(me),
    )
    res = invoke(["pane-closed"], event_env("pane-9"))
    assert res.exit_code == 0
    assert env["backend"].boxes.get("box-5") is None or env["backend"].boxes["box-5"].runs == []
    assert store_of(env).read(key).status == Status.SELF_EXITING


def test_pane_closed_destroying_does_nothing(env, tmp_path):
    repo = make_repo(tmp_path)
    key = seed(env, repo, status=Status.DESTROYING, sandbox_id="box-5", pane_pid=2**22 - 1)
    res = invoke(["pane-closed"], event_env("pane-9"))
    assert res.exit_code == 0
    assert store_of(env).read(key).status == Status.DESTROYING
    assert env["backend"].boxes == {}


def test_pane_closed_self_exiting_dead_pid_resumes_from_last_patch(env, tmp_path):
    repo = make_repo(tmp_path)
    pdir = env["state"] / "patches"
    pdir.mkdir(parents=True)
    patch = pdir / "old.patch"
    patch.write_bytes(NEW_FILE_PATCH)
    key = seed(
        env,
        repo,
        status=Status.SELF_EXITING,
        sandbox_id="box-5",
        pane_pid=2**22 - 1,
        last_patch={"path": str(patch), "sha256": "x", "applied": False},
    )
    res = invoke(["pane-closed"], event_env("pane-9"))
    assert res.exit_code == 0, res.output
    box = env["backend"].boxes["box-5"]
    assert box.runs == []  # never re-diff
    assert box.destroyed == 1
    assert (repo / "new.txt").read_text() == "hello\n"
    assert store_of(env).read(key) is None


def test_pane_closed_self_exiting_dead_pid_applied_skips_apply(env, tmp_path):
    repo = make_repo(tmp_path)
    key = seed(
        env,
        repo,
        status=Status.SELF_EXITING,
        sandbox_id="box-5",
        pane_pid=2**22 - 1,
        last_patch={"path": "/nonexistent.patch", "sha256": "x", "applied": True},
    )
    res = invoke(["pane-closed"], event_env("pane-9"))
    assert res.exit_code == 0, res.output
    assert env["backend"].boxes["box-5"].destroyed == 1
    assert store_of(env).read(key) is None


def test_pane_closed_self_exiting_dead_pid_no_patch_pulls(env, tmp_path):
    repo = make_repo(tmp_path)
    key = seed(env, repo, status=Status.SELF_EXITING, sandbox_id="box-5", pane_pid=2**22 - 1)
    res = invoke(["pane-closed"], event_env("pane-9"))
    assert res.exit_code == 0, res.output
    assert (repo / "new.txt").exists()
    assert store_of(env).read(key) is None


def test_pane_closed_delete_503_marks_orphan(env, tmp_path):
    repo = make_repo(tmp_path)
    key = seed(env, repo, status=Status.KILLED, sandbox_id="box-5", pane_pid=2**22 - 1)
    env["backend"].boxes["box-5"] = FakeBox(
        id="box-5",
        diff=NEW_FILE_PATCH,
        destroy_exc=CapacityError(503, "capacity_exceeded", "full", "DELETE", "/d"),
    )
    res = invoke(["pane-closed"], event_env("pane-9"))
    assert res.exit_code == 0
    rec = store_of(env).read(key)
    assert rec.status == Status.ORPHAN and rec.sandbox_id == "box-5"


# ---------------------------------------------------------------- destroy


def test_destroy_no_record(env, tmp_path):
    repo = make_repo(tmp_path)
    res = invoke(["destroy"], ctx_env(repo))
    assert res.exit_code == 0
    r = result_line(res.output)
    assert r["sources"] == {"bridge_key": "env", "openrouter_key": "file"}


def test_destroy_dead_pane_pulls_and_deletes(env, tmp_path):
    repo = make_repo(tmp_path)
    key = seed(env, repo, status=Status.KILLED, sandbox_id="box-5", pane_pid=2**22 - 1)
    res = invoke(["destroy"], ctx_env(repo))
    assert res.exit_code == 0, res.output
    assert env["backend"].boxes["box-5"].destroyed == 1
    assert (repo / "new.txt").read_text() == "hello\n"
    assert store_of(env).read(key) is None
    assert not any(m == "plugin.pane.close" for m, _ in env["herdr"].calls)


def test_destroy_live_pane_closes_pane_and_waits(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        key = seed(
            env,
            repo,
            status=Status.READY,
            sandbox_id="box-5",
            pane_id="pane-9",
            pane_pid=proc.pid,
            pane_pid_start=state.pid_start(proc.pid),
        )
        statuses = []

        def closer(method, params, **kw):
            if method == "plugin.pane.close":
                statuses.append(store_of(env).read(key).status)
                proc.kill()
                proc.wait()
            return {"reason": "shown"}

        monkeypatch.setattr(cli, "herdr_request", closer)
        monkeypatch.setattr(cli, "PANE_CLOSE_WAIT_S", 2.0)
        t0 = time.monotonic()
        res = invoke(["destroy"], ctx_env(repo))
        assert res.exit_code == 0, res.output
        assert time.monotonic() - t0 < 2.0
        assert statuses == [Status.DESTROYING]
        assert env["backend"].boxes["box-5"].destroyed == 1
        assert store_of(env).read(key) is None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_destroy_pane_that_does_not_die_still_destroys(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    me = os.getpid()
    key = seed(
        env,
        repo,
        status=Status.READY,
        sandbox_id="box-5",
        pane_id="pane-9",
        pane_pid=me,
        pane_pid_start=state.pid_start(me),
    )
    monkeypatch.setattr(cli, "PANE_CLOSE_WAIT_S", 0.1)
    res = invoke(["destroy"], ctx_env(repo))
    assert res.exit_code == 0, res.output
    assert env["backend"].boxes["box-5"].destroyed == 1
    assert store_of(env).read(key) is None


def test_destroy_orphan_path(env, tmp_path):
    repo = make_repo(tmp_path)
    key = seed(env, repo, status=Status.KILLED, sandbox_id="box-5", pane_pid=2**22 - 1)
    env["backend"].boxes["box-5"] = FakeBox(
        id="box-5",
        diff=NEW_FILE_PATCH,
        destroy_exc=ProviderError(500, None, "nope", "DELETE", "/d"),
    )
    res = invoke(["destroy"], ctx_env(repo))
    assert res.exit_code == 0
    rec = store_of(env).read(key)
    assert rec.status == Status.ORPHAN and rec.sandbox_id == "box-5"
    assert rec.next_retry_at > time.time()
    assert "orphan" in res.output


def test_destroy_pull_error_still_deletes_explicitly(env, tmp_path):
    repo = make_repo(tmp_path)
    key = seed(env, repo, status=Status.KILLED, sandbox_id="box-5", pane_pid=2**22 - 1)
    env["backend"].boxes["box-5"] = FakeBox(
        id="box-5", diff_result=ExecResult(stderr_bytes=b"CF_AGENT_REPO_MISSING", exit_code=97)
    )
    res = invoke(["destroy"], ctx_env(repo))
    assert res.exit_code == 0
    assert env["backend"].boxes["box-5"].destroyed == 1
    assert store_of(env).read(key) is None
    assert "evicted" in res.output


# ---------------------------------------------------------------- sweep


def test_sweep_deletes_dead_records_without_pull_and_prunes_patches(env, tmp_path):
    repo = make_repo(tmp_path)
    st = store_of(env)
    dead = seed(env, repo, status=Status.READY, sandbox_id="box-5", pane_pid=2**22 - 1)
    me = os.getpid()
    live_key = "live-00000000"
    st.update(
        live_key,
        lambda _r: state.Record(
            worktree="/l",
            status=Status.READY,
            sandbox_id="box-live",
            pane_pid=me,
            pane_pid_start=state.pid_start(me),
        ),
    )
    st.update(
        "destroying-0000",
        lambda _r: state.Record(worktree="/d", status=Status.DESTROYING, sandbox_id="box-d"),
    )
    st.update(
        "orphan-00000000",
        lambda _r: state.Record(
            worktree="/o", status=Status.ORPHAN, sandbox_id="box-o", next_retry_at=0
        ),
    )
    st.update(
        "nosandbox-000000",
        lambda _r: state.Record(worktree="/n", status=Status.PROVISIONING, pane_pid=2**22 - 1),
    )
    pdir = env["state"] / "patches"
    pdir.mkdir(parents=True)
    old = pdir / "old.patch"
    old.write_bytes(b"x")
    ancient = time.time() - 31 * 86400
    os.utime(old, (ancient, ancient))
    fresh = pdir / "fresh.patch"
    fresh.write_bytes(b"y")

    res = invoke(["sweep"])
    assert res.exit_code == 0, res.output
    boxes = env["backend"].boxes
    assert boxes["box-5"].destroyed == 1 and boxes["box-5"].runs == []
    assert boxes["box-o"].destroyed == 1
    assert "box-live" not in boxes and "box-d" not in boxes
    assert st.read(dead) is None
    assert st.read("orphan-00000000") is None
    assert st.read("nosandbox-000000") is None
    assert st.read(live_key) is not None
    assert st.read("destroying-0000") is not None
    assert not old.exists() and fresh.exists()
    assert not (repo / "new.txt").exists()


def test_sweep_respects_time_cap(env, tmp_path, monkeypatch):
    st = store_of(env)
    for i in range(5):
        st.update(
            f"k{i}-00000000",
            lambda _r, i=i: state.Record(
                worktree="/x", status=Status.KILLED, sandbox_id=f"b{i}", pane_pid=2**22 - 1
            ),
        )
    monkeypatch.setattr(cli, "SWEEP_CAP_S", 0.0)
    res = invoke(["sweep"])
    assert res.exit_code == 0
    assert sum(b.destroyed for b in env["backend"].boxes.values()) <= 1
    assert len(st.records()) >= 4


def test_sweep_skips_self_exiting_live_pid(env, tmp_path):
    st = store_of(env)
    me = os.getpid()
    st.update(
        "se-00000000",
        lambda _r: state.Record(
            worktree="/x",
            status=Status.SELF_EXITING,
            sandbox_id="b-se",
            pane_pid=me,
            pane_pid_start=state.pid_start(me),
        ),
    )
    invoke(["sweep"])
    assert "b-se" not in env["backend"].boxes


# ---------------------------------------------------------------- status


def test_status_prints_records_and_pool_stats_as_json(env, tmp_path):
    seed(env, make_repo(tmp_path), status=Status.READY, sandbox_id="box-5")
    res = invoke(["status", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["pool_stats"] == {"assigned": 1, "maxInstances": 3}
    assert len(data["records"]) == 1
    assert data["records"][0]["sandbox_id"] == "box-5"
    assert "BRIDGESECRET" not in res.output and "ORSECRET" not in res.output


def test_status_without_config_still_prints_records(env, tmp_path, monkeypatch):
    from cf_agent.config import ConfigError

    def bad():
        raise ConfigError("nope")

    monkeypatch.setattr(cli, "load_config", bad)
    res = invoke(["status", "--json"])
    assert res.exit_code == 0
    data = json.loads(res.output)
    assert data["records"] == [] and "error" in data["pool_stats"]


# -- status human-readable output -------------------------------------------------------


def test_status_human_one_line_per_record(env, tmp_path):
    repo = make_repo(tmp_path)
    seed(env, repo, status=Status.READY, sandbox_id="box-5", pane_id="pane-9")
    res = invoke(["status"])
    assert res.exit_code == 0, res.output
    lines = res.output.splitlines()
    # One record line + one pool line
    assert len(lines) == 2
    rec_line = lines[0]
    assert "ready" in rec_line
    assert "pane=pane-9" in rec_line
    assert "sandbox=box-5" in rec_line
    assert "age=" in rec_line
    # The record key (worktree basename + hash) leads the line; it is not a secret.
    assert rec_line.startswith(state.key_for(repo))


def test_status_human_no_sandboxes(env, tmp_path):
    res = invoke(["status"])
    assert res.exit_code == 0, res.output
    lines = res.output.splitlines()
    assert lines[0] == "no sandboxes"
    assert lines[1].startswith("pool:")


def test_status_human_pool_line_shows_counts(env, tmp_path):
    seed(env, make_repo(tmp_path), status=Status.READY, sandbox_id="box-5")
    env["backend"].stats = {"assigned": 2, "maxInstances": 3}
    res = invoke(["status"])
    assert res.exit_code == 0, res.output
    assert "pool: 2/3 assigned" in res.output


def test_status_human_config_error_shows_unavailable(env, tmp_path, monkeypatch):
    from cf_agent.config import ConfigError

    def bad():
        raise ConfigError("no config")

    monkeypatch.setattr(cli, "load_config", bad)
    res = invoke(["status"])
    assert res.exit_code == 0, res.output
    assert "pool: unavailable" in res.output
    assert "no sandboxes" in res.output


def test_status_human_missing_fields_use_dash(env, tmp_path):
    """Records with no pane_id or sandbox_id render '-'."""
    repo = make_repo(tmp_path)
    seed(env, repo, status=Status.PROVISIONING)
    res = invoke(["status"])
    assert res.exit_code == 0, res.output
    rec_line = res.output.splitlines()[0]
    assert "pane=-" in rec_line
    assert "sandbox=-" in rec_line


def test_status_human_never_prints_secret_values(env, tmp_path):
    """'Key values' in the invariant means secrets (bridge/OpenRouter keys), not record keys."""
    repo = make_repo(tmp_path)
    seed(env, repo, status=Status.READY, sandbox_id="box-5", pane_id="pane-9")
    res = invoke(["status"])
    assert res.exit_code == 0, res.output
    cfg = fake_config()
    for secret in (cfg.bridge_key, cfg.openrouter_key):
        assert secret and secret not in res.output


def test_status_human_multiple_records(env, tmp_path):
    repo1 = make_repo(tmp_path, "r1")
    repo2 = make_repo(tmp_path, "r2")
    seed(env, repo1, status=Status.READY, sandbox_id="box-1", pane_id="pane-1")
    seed(env, repo2, status=Status.KILLED, sandbox_id="box-2", pane_id="pane-2")
    res = invoke(["status"])
    assert res.exit_code == 0, res.output
    lines = res.output.splitlines()
    # 2 records + 1 pool line
    assert len(lines) == 3
    statuses = {line.split()[1] for line in lines[:2]}
    assert statuses == {"ready", "killed"}


def test_status_human_age_format(env, tmp_path, monkeypatch):
    """_age formats seconds correctly."""
    assert cli._age(None) == "?"
    now = time.time()
    assert cli._age(now - 30) == "30s"
    assert cli._age(now - 90) == "1m30s"
    assert cli._age(now - 3661) == "1h01m"
    assert cli._age(now - 90061) == "1d01h"


# ---------------------------------------------------------------- legacy `run` entry


def test_legacy_main_dispatches_options_to_run(monkeypatch):
    seen = {}

    def fake_run(args, standalone_mode=True):
        seen["args"] = args

    monkeypatch.setattr(cli, "_run_main", fake_run)
    cli.main(["--repo", "x", "--task", "y"])
    assert seen["args"] == ["--repo", "x", "--task", "y"]


def test_run_is_a_subcommand():
    res = CliRunner().invoke(cli.cli, ["run", "--help"])
    assert res.exit_code == 0 and "--repo" in res.output


def test_group_help_lists_verbs():
    res = CliRunner().invoke(cli.cli, ["--help"])
    for verb in ("open", "pane", "pane-closed", "destroy", "sweep", "status", "run"):
        assert verb in res.output


# ---------------------------------------------------------------- __main__ fast paths


def test_main_module_pane_installs_handlers_before_heavy_imports(tmp_path):
    env = {**os.environ, "HERDR_PLUGIN_STATE_DIR": str(tmp_path / "s")}
    env.pop("CF_AGENT_WORKTREE", None)
    code = """
import sys, signal, builtins
orig = builtins.__import__
order = []
def spy(name, *a, **kw):
    if name.split('.')[0] in ('click', 'httpx', 'websockets') and name not in order:
        order.append(name)
        assert signal.getsignal(signal.SIGHUP) is not signal.SIG_DFL, 'SIGHUP handler missing'
        assert signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL, 'SIGTERM handler missing'
    return orig(name, *a, **kw)
builtins.__import__ = spy
sys.argv = ['cf_agent', 'pane']
import runpy
try:
    runpy.run_module('cf_agent', run_name='__main__', alter_sys=False)
except SystemExit as e:
    assert e.code == 3, e.code
assert order, 'expected heavy imports to happen'
print('OK')
"""
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout


def test_main_module_pane_closed_exits_without_click(tmp_path):
    ev = {"event": "pane_closed", "data": {"type": "pane_closed", "pane_id": "nope"}}
    env = {
        **os.environ,
        "HERDR_PLUGIN_STATE_DIR": str(tmp_path / "s"),
        "HERDR_PLUGIN_EVENT_JSON": json.dumps(ev),
    }
    code = """
import sys, runpy
sys.argv = ['cf_agent', 'pane-closed']
try:
    runpy.run_module('cf_agent', run_name='__main__', alter_sys=False)
except SystemExit as e:
    assert e.code in (0, None), e.code
assert 'click' not in sys.modules and 'httpx' not in sys.modules
print('OK')
"""
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout


# ---------------------------------------------------------------- review fixes


@pytest.mark.parametrize("status", [Status.READY, Status.SELF_EXITING])
def test_open_dead_ready_or_self_exiting_record_is_torn_down(env, tmp_path, status):
    """A dead pid is authoritative: only provisioning/destroying block by status alone."""
    repo = make_repo(tmp_path)
    st = store_of(env)
    key = state.key_for(repo)
    st.update(
        key,
        lambda _r: state.Record(
            worktree=str(repo), status=status, claim="old", sandbox_id="stale-1", pane_pid=2**22 - 1
        ),
    )
    res = invoke(["open"], ctx_env(repo))
    assert res.exit_code == 0, res.output
    assert env["backend"].boxes["stale-1"].destroyed == 1
    assert st.read(key).claim != "old"


def test_open_keeps_stale_sandbox_when_its_pull_fails(env, tmp_path):
    """Invariant 1: `open` is not `destroy`; a failing pull keeps the previous sandbox."""
    repo = make_repo(tmp_path)
    st = store_of(env)
    key = state.key_for(repo)
    st.update(
        key,
        lambda _r: state.Record(
            worktree=str(repo),
            status=Status.PULL_FAILED,
            claim="old",
            sandbox_id="stale-1",
            pane_pid=2**22 - 1,
        ),
    )
    env["backend"].boxes["stale-1"] = FakeBox(
        id="stale-1", diff_result=ProviderError(500, "x", "boom", "POST", "/e")
    )
    res = invoke(["open"], ctx_env(repo))
    assert res.exit_code == 1
    assert "run destroy" in res.output
    assert env["backend"].boxes["stale-1"].destroyed == 0
    rec = st.read(key)
    assert rec.status == Status.PULL_FAILED and rec.claim == "old" and rec.sandbox_id == "stale-1"
    assert not any(m == "plugin.pane.open" for m, _ in env["herdr"].calls)


def test_teardown_orphan_skips_pull_and_deletes(env, tmp_path):
    repo = make_repo(tmp_path)
    key = seed(
        env,
        repo,
        status=Status.ORPHAN,
        sandbox_id="box-5",
        pane_pid=2**22 - 1,
        next_retry_at=time.time() + 3600,
    )
    env["backend"].boxes["box-5"] = FakeBox(
        id="box-5", diff_result=ProviderError(500, "x", "gone", "POST", "/e")
    )
    res = invoke(["pane-closed"], event_env("pane-9"))
    assert res.exit_code == 0, res.output
    box = env["backend"].boxes["box-5"]
    assert box.runs == [] and box.destroyed == 1
    assert store_of(env).read(key) is None


def test_pull_into_never_overwrites_orphan(env, tmp_path):
    repo = make_repo(tmp_path)
    st = store_of(env)
    key = seed(env, repo, status=Status.ORPHAN, sandbox_id="box-5", next_retry_at=time.time() + 9)
    box = FakeBox(id="box-5", diff_result=ProviderError(500, "x", "gone", "POST", "/e"))
    with st.locked(key):
        res = cli.pull_into(st, key, box, str(repo))
    assert res.error
    assert st.read(key).status == Status.ORPHAN


def test_pane_records_pulled_marker_on_empty_pull(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    key, _ = prep_pane(env, repo, monkeypatch, [ExitReason.REMOTE_EXIT])
    orig_create = env["backend"].create

    def create():
        box = orig_create()
        box.diff = b""
        box.destroy_exc = ProviderError(503, "capacity_exceeded", "full", "DELETE", "/v1/x")
        return box

    env["backend"].create = create
    res = invoke(["pane"])
    assert res.exit_code == 0, res.output
    rec = store_of(env).read(key)
    assert rec.status == Status.ORPHAN
    assert rec.last_patch == {"path": None, "sha256": None, "applied": True}


def test_pane_closed_self_exiting_with_pulled_marker_deletes_without_rediff(env, tmp_path):
    repo = make_repo(tmp_path)
    key = seed(
        env,
        repo,
        status=Status.SELF_EXITING,
        sandbox_id="box-5",
        pane_pid=2**22 - 1,
        last_patch={"path": None, "sha256": None, "applied": True},
    )
    res = invoke(["pane-closed"], event_env("pane-9"))
    assert res.exit_code == 0, res.output
    box = env["backend"].boxes["box-5"]
    assert box.runs == [] and box.destroyed == 1
    assert not (repo / "new.txt").exists()
    assert store_of(env).read(key) is None


def test_pane_closed_self_exiting_dead_pid_without_sandbox_removes_record(env, tmp_path):
    repo = make_repo(tmp_path)
    key = seed(env, repo, status=Status.SELF_EXITING, sandbox_id=None, pane_pid=2**22 - 1)
    res = invoke(["pane-closed"], event_env("pane-9"))
    assert res.exit_code == 0, res.output
    assert "None" not in json.dumps(list(env["backend"].boxes))
    assert env["backend"].boxes == {}
    assert store_of(env).read(key) is None


def test_pane_closed_self_exiting_waits_for_dying_pid(env, tmp_path):
    repo = make_repo(tmp_path)
    child = subprocess.Popen(["sleep", "0.3"])
    threading.Thread(target=child.wait, daemon=True).start()  # reap: a zombie still has /proc
    try:
        key = seed(
            env,
            repo,
            status=Status.SELF_EXITING,
            sandbox_id="box-5",
            pane_pid=child.pid,
            pane_pid_start=state.pid_start(child.pid),
        )
        t0 = time.monotonic()
        res = invoke(["pane-closed"], event_env("pane-9"))
        elapsed = time.monotonic() - t0
    finally:
        child.wait()
    assert res.exit_code == 0, res.output
    assert elapsed < cli.HOOK_SELF_EXIT_WAIT_S + 2
    assert env["backend"].boxes["box-5"].destroyed == 1
    assert store_of(env).read(key) is None


def test_pane_closed_self_exiting_live_pid_gives_up_after_wait(env, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "HOOK_SELF_EXIT_WAIT_S", 0.1)
    repo = make_repo(tmp_path)
    me = os.getpid()
    key = seed(
        env,
        repo,
        status=Status.SELF_EXITING,
        sandbox_id="box-5",
        pane_pid=me,
        pane_pid_start=state.pid_start(me),
    )
    res = invoke(["pane-closed"], event_env("pane-9"))
    assert res.exit_code == 0
    assert "nothing to do" in res.output
    assert store_of(env).read(key).status == Status.SELF_EXITING


def test_pane_lost_link_records_last_error(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    key, _ = prep_pane(env, repo, monkeypatch, [ExitReason.LOST_LINK, ExitReason.REMOTE_EXIT])
    seq = deque([ExitReason.LOST_LINK, ExitReason.REMOTE_EXIT])

    def fake_run_pty(conn, *, on_ready, **kw):
        on_ready()
        conn.last_error = "container evicted"
        return seq.popleft()

    monkeypatch.setattr(cli, "run_pty", fake_run_pty)
    seen = []

    def choice():
        seen.append(store_of(env).read(key).last_error)
        return "\n"

    monkeypatch.setattr(cli, "read_choice", choice)
    res = invoke(["pane"])
    assert res.exit_code == 0, res.output
    assert seen and seen[0].startswith("container evicted")


def test_pane_retries_orphans_first(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    prep_pane(env, repo, monkeypatch, [ExitReason.REMOTE_EXIT])
    st = store_of(env)
    st.update(
        "other-deadbeef",
        lambda _r: state.Record(
            worktree="/x", status=Status.ORPHAN, sandbox_id="orphan-1", next_retry_at=0
        ),
    )
    res = invoke(["pane"])
    assert res.exit_code == 0, res.output
    assert env["backend"].boxes["orphan-1"].destroyed == 1
    assert st.read("other-deadbeef") is None


def test_pane_seeds_killed_writer_from_main_prelude(env, tmp_path, monkeypatch):
    """Between install_kill_handlers and the first record write the prelude's writer is live."""
    import cf_agent.__main__ as main_mod

    repo = make_repo(tmp_path)
    prep_pane(env, repo, monkeypatch, [])
    sentinel = state.KilledWriter("/nonexistent/t", "/nonexistent/p", b"{}")
    monkeypatch.setattr(main_mod, "_initial_killed", sentinel)
    monkeypatch.setattr(cli, "KILLED_WRITER", None)
    seen = []

    def store_from_env():
        seen.append(cli.KILLED_WRITER)
        raise state.StateError("stop here")

    monkeypatch.setattr(cli, "store_from_env", store_from_env)
    res = invoke(["pane"])
    assert res.exit_code == 3
    assert seen == [sentinel]


def test_pane_refreshes_killed_writer_inside_the_write_lock(env, tmp_path, monkeypatch):
    """Every pane record write before self_exiting re-renders KILLED_WRITER under the lock."""
    repo = make_repo(tmp_path)
    key, _ = prep_pane(env, repo, monkeypatch, [ExitReason.REMOTE_EXIT])
    events: list[tuple[str, str, bool]] = []
    orig_write = StateStore._write
    orig_kw = StateStore.killed_writer

    def spy_write(self, k, rec):
        events.append(("write", rec.status.value, k in self._held))
        orig_write(self, k, rec)

    def spy_kw(self, k, rec):
        events.append(("kw", rec.status.value, k in self._held))
        return orig_kw(self, k, rec)

    monkeypatch.setattr(StateStore, "_write", spy_write)
    monkeypatch.setattr(StateStore, "killed_writer", spy_kw)
    res = invoke(["pane"])
    assert res.exit_code == 0, res.output
    pre = [e for e in events if e[1] in ("starting", "ready")]
    assert pre, events
    for i, ev in enumerate(events):
        if ev[0] == "write" and ev[1] in ("starting", "ready"):
            assert ev[2] is True, ev
            nxt = events[i + 1]
            assert nxt == ("kw", ev[1], True), (ev, nxt)
    # the writer that survives carries the sandbox id
    assert (
        b'"sandbox_id": "box-1"'
        in orig_kw(
            store_of(env),
            key,
            state.Record(worktree=str(repo), status=Status.READY, sandbox_id="box-1"),
        ).payload
    )


def test_pane_pull_failure_pauses_outside_the_lock(env, tmp_path, monkeypatch):
    import fcntl

    repo = make_repo(tmp_path)
    key, _ = prep_pane(env, repo, monkeypatch, [ExitReason.REMOTE_EXIT])
    orig_create = env["backend"].create

    def create():
        box = orig_create()
        box.diff_result = ExecResult(stderr_bytes=b"CF_AGENT_REPO_MISSING", exit_code=97)
        return box

    env["backend"].create = create
    st = store_of(env)
    free: list[bool] = []

    def pause():
        fd = os.open(st.lock_path(key), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            free.append(True)
        except OSError:
            free.append(False)
        finally:
            os.close(fd)

    monkeypatch.setattr(cli, "_pause", pause)
    res = invoke(["pane"])
    assert res.exit_code == 1
    assert free == [True]
    assert st.read(key).status == Status.PULL_FAILED


def test_sweep_backend_uses_short_timeout(env, tmp_path, monkeypatch):
    kws: list[dict] = []
    backend = env["backend"]

    def mb(cfg, **kw):
        kws.append(kw)
        return backend

    monkeypatch.setattr(cli, "make_backend", mb)
    res = invoke(["sweep"])
    assert res.exit_code == 0
    assert kws == [{"timeout": cli.SWEEP_HTTP_TIMEOUT_S}]
    assert cli.SWEEP_HTTP_TIMEOUT_S == 5.0


def test_backend_passes_timeout_to_bridge_client(monkeypatch):
    seen = {}

    class FakeClient:
        def __init__(self, url, key, *, timeout=60.0):
            seen["timeout"] = timeout

    monkeypatch.setattr(cli, "BridgeClient", FakeClient)
    cli.Backend(fake_config(), timeout=5.0)
    assert seen == {"timeout": 5.0}
    cli.Backend(fake_config())
    assert seen == {"timeout": 60.0}


def test_build_script_separates_positionals_from_git_options():
    s = cli.build_script("--upload-pack=evil", "t", "m", None, "-b")
    assert "git clone -q -- --upload-pack=evil repo" in s
    assert "git checkout -q -b --" in s


def test_kill_handler_reentry_leaves_valid_record(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    st = store_of(env)
    key = state.key_for(repo)
    rec = state.Record(worktree=str(repo), status=Status.READY, sandbox_id="box-7", claim="c")
    st.update(key, lambda _r: rec)
    monkeypatch.setattr(cli, "KILLED_WRITER", st.killed_writer(key, rec))
    exits = []
    monkeypatch.setattr(os, "_exit", lambda code: exits.append(code))
    orig_write = os.write
    reentered = []

    def write(fd, data):
        if not reentered:
            reentered.append(True)
            cli._kill_handler(15, None)  # second signal lands inside the first handler
        return orig_write(fd, data)

    monkeypatch.setattr(os, "write", write)
    cli._kill_handler(1, None)
    assert exits == [0, 0]
    on_disk = json.loads(st.record_path(key).read_bytes())
    assert on_disk["status"] == "killed" and on_disk["sandbox_id"] == "box-7"
    assert on_disk["claim"] == "c"
    assert sorted(p.name for p in st.boxes.iterdir()) == [f"{key}.json", f"{key}.lock"]


# ---------------------------------------------------------------- post-verify residuals


class EvictedBox(FakeBox):
    """Every diff script hits the repo-missing guard (exit 97): evicted-and-wiped sandbox."""

    def run(self, script, **kw):
        self.runs.append(script)
        if "--name-only" in script or "--binary" in script:
            return ExecResult(stderr_bytes=b"CF_AGENT_REPO_MISSING\n", exit_code=97)
        return ExecResult(exit_code=0)


def test_hook_deletes_evicted_sandbox_instead_of_keeping_it(env, tmp_path):
    """Exit 97 means /workspace/repo is gone: nothing is recoverable, so the hook must not
    leave the sandbox occupying a pool slot as `pull_failed`."""
    repo = make_repo(tmp_path)
    key = seed(env, repo, status=Status.KILLED, sandbox_id="box-ev", pane_pid=2**22 - 1)
    env["backend"].boxes["box-ev"] = EvictedBox(id="box-ev")
    res = invoke(["pane-closed"], event_env("pane-9"))
    assert res.exit_code == 0, res.output
    assert env["backend"].boxes["box-ev"].destroyed == 1
    assert store_of(env).read(key) is None
    assert "nothing to recover" in res.output


def test_open_expires_stale_provisioning_record(env, tmp_path, monkeypatch):
    """A provisioning record whose pane never checked in must not block `open` forever."""
    repo = make_repo(tmp_path)
    st = store_of(env)
    key = state.key_for(repo)
    st.update(
        key,
        lambda _r: state.Record(
            worktree=str(repo),
            status=Status.PROVISIONING,
            claim="old",
            created_at=time.time() - cli.PROVISIONING_STALE_S - 1,
        ),
    )
    res = invoke(["open"], ctx_env(repo))
    assert res.exit_code == 0, res.output
    assert "already open" not in res.output
    assert any(m == "plugin.pane.open" for m, _ in env["herdr"].calls)
    assert st.read(key).claim != "old"


def test_open_still_blocks_on_fresh_provisioning_record(env, tmp_path):
    repo = make_repo(tmp_path)
    st = store_of(env)
    key = state.key_for(repo)
    st.update(
        key, lambda _r: state.Record(worktree=str(repo), status=Status.PROVISIONING, claim="old")
    )
    res = invoke(["open"], ctx_env(repo))
    assert res.exit_code == 0
    assert "already open" in res.output
    assert st.read(key).claim == "old"


def test_open_worktree_option_overrides_herdr_context(env, tmp_path, monkeypatch):
    """`open --worktree PATH` works from a plain shell: no context JSON, no focused pane."""
    repo = make_repo(tmp_path)
    monkeypatch.delenv("HERDR_PLUGIN_CONTEXT_JSON", raising=False)
    res = invoke(["open", "--worktree", str(repo)])
    assert res.exit_code == 0, res.output
    opens = [p for m, p in env["herdr"].calls if m == "plugin.pane.open"]
    assert len(opens) == 1
    assert opens[0]["cwd"] == str(repo)
    assert "target_pane_id" not in opens[0]
    assert store_of(env).read(state.key_for(repo)) is not None


# ---------------------------------------------------------------- delivery (branch + PR)


def _real_config_env(monkeypatch, tmp_path: Path, **extra: str) -> None:
    """Use the real loader with env-only secrets so CF_AGENT_DELIVER / config.toml are honoured."""
    cdir = tmp_path / "cfg"
    monkeypatch.setenv("HERDR_PLUGIN_CONFIG_DIR", str(cdir))
    monkeypatch.setenv("CF_BRIDGE_URL", "https://b")
    monkeypatch.setenv("CF_BRIDGE_KEY", "K1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "K2")
    monkeypatch.delenv("CF_AGENT_DELIVER", raising=False)
    for k, v in extra.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(cli, "load_config", cli._config.load)


def test_open_records_deliver_default_pr(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    _real_config_env(monkeypatch, tmp_path)
    res = invoke(["open"], ctx_env(repo))
    assert res.exit_code == 0, res.output
    assert result_line(res.output)["deliver"] == "pr"
    assert store_of(env).read(state.key_for(repo)).deliver == "pr"


def test_open_records_deliver_from_env(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    _real_config_env(monkeypatch, tmp_path, CF_AGENT_DELIVER="apply")
    res = invoke(["open"], ctx_env(repo))
    assert res.exit_code == 0, res.output
    assert store_of(env).read(state.key_for(repo)).deliver == "apply"


def test_open_records_deliver_from_config_file_over_env(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    _real_config_env(monkeypatch, tmp_path, CF_AGENT_DELIVER="pr")
    cdir = tmp_path / "cfg"
    cdir.mkdir(mode=0o700)
    (cdir / "config.toml").write_text('deliver = "apply"\n')
    (cdir / "config.toml").chmod(0o600)
    res = invoke(["open"], ctx_env(repo))
    assert res.exit_code == 0, res.output
    assert store_of(env).read(state.key_for(repo)).deliver == "apply"


def test_open_deliver_option_overrides_config_and_env(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    _real_config_env(monkeypatch, tmp_path, CF_AGENT_DELIVER="pr")
    res = invoke(["open", "--deliver", "apply"], ctx_env(repo))
    assert res.exit_code == 0, res.output
    assert result_line(res.output)["deliver"] == "apply"
    assert store_of(env).read(state.key_for(repo)).deliver == "apply"
    res = invoke(["open", "--deliver", "bogus"], ctx_env(repo))
    assert res.exit_code == 2


def test_open_invalid_deliver_in_env_is_a_config_error(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    _real_config_env(monkeypatch, tmp_path, CF_AGENT_DELIVER="email")
    res = invoke(["open"], ctx_env(repo))
    assert res.exit_code == 1
    assert "deliver must be one of pr, apply" in res.output


def _prep_pane_with_deliver(env, repo, monkeypatch, deliver: str) -> str:
    key, _ = prep_pane(env, repo, monkeypatch, [ExitReason.REMOTE_EXIT])
    store_of(env).update(key, lambda r: r.with_(deliver=deliver))
    return key


def test_pane_remote_exit_deliver_pr_calls_deliver_pr_and_leaves_worktree(
    env, tmp_path, monkeypatch
):
    repo = make_repo(tmp_path)
    key = _prep_pane_with_deliver(env, repo, monkeypatch, "pr")
    calls: list[dict] = []

    def fake_deliver_pr(worktree, patch, **kw):
        calls.append({"worktree": worktree, "patch": patch, **kw})
        return cli.delivery.DeliverResult(
            branch="cf-agent/x-1", commit="c", pushed=True, pr_url="https://gh/o/r/pull/1"
        )

    monkeypatch.setattr(cli.delivery, "deliver_pr", fake_deliver_pr)
    applied: list = []
    monkeypatch.setattr(cli.mirror, "apply_patch", lambda *a: applied.append(a))
    res = invoke(["pane"])
    assert res.exit_code == 0, res.output
    assert len(calls) == 1 and applied == []
    c = calls[0]
    assert c["worktree"] == repo and c["patch"].is_file() and c["patch"].suffix == ".patch"
    assert c["key"] == key and c["sandbox_id"] == "box-1" and c["model"] == "openrouter/x/y"
    assert c["summary"] == "changes from sandbox box-1"
    assert not (repo / "new.txt").exists()  # worktree never modified in pr mode
    assert git(repo, "status", "--porcelain") == ""
    assert "PR opened https://gh/o/r/pull/1" in res.output
    assert env["backend"].created[0].destroyed == 1
    assert store_of(env).read(key) is None


def test_pane_remote_exit_deliver_apply_applies_and_never_delivers(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    _prep_pane_with_deliver(env, repo, monkeypatch, "apply")
    monkeypatch.setattr(
        cli.delivery, "deliver_pr", lambda *a, **k: pytest.fail("deliver_pr called in apply mode")
    )
    res = invoke(["pane"])
    assert res.exit_code == 0, res.output
    assert (repo / "new.txt").read_text() == "hello\n"
    assert "applied" in res.output


def test_pane_remote_exit_deliver_failure_keeps_patch_reports_branch(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    key = _prep_pane_with_deliver(env, repo, monkeypatch, "pr")
    monkeypatch.setattr(
        cli.delivery,
        "deliver_pr",
        lambda *a, **k: cli.delivery.DeliverResult(
            branch="cf-agent/x-2", commit="c", pushed=True, error="gh pr create failed: no auth"
        ),
    )
    orig_create = env["backend"].create

    def create():
        box = orig_create()
        box.destroy_exc = ProviderError(503, "capacity_exceeded", "full", "DELETE", "/v1/x")
        return box

    env["backend"].create = create
    res = invoke(["pane"])
    assert res.exit_code == 0, res.output
    assert "branch cf-agent/x-2 pushed, PR not created: gh pr create failed: no auth" in res.output
    assert not (repo / "new.txt").exists()
    rec = store_of(env).read(key)  # DELETE failed -> orphan keeps the record for inspection
    assert rec.status == Status.ORPHAN
    assert rec.last_patch["applied"] is False
    assert rec.last_patch["branch"] == "cf-agent/x-2" and rec.last_patch["pushed"] is True
    # last_error now names the DELETE failure (finish_destroy overwrote the delivery error,
    # which the summary line above and last_patch still carry).
    assert Path(rec.last_patch["path"]).is_file()


def test_pane_remote_exit_deliver_nothing_built_reports_patch_path(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    _prep_pane_with_deliver(env, repo, monkeypatch, "pr")
    monkeypatch.setattr(
        cli.delivery,
        "deliver_pr",
        lambda *a, **k: cli.delivery.DeliverResult(error="no origin remote"),
    )
    res = invoke(["pane"])
    assert res.exit_code == 0, res.output
    assert "delivery failed: no origin remote" in res.output and "patch kept at" in res.output
    assert ".patch" in res.output


def test_pane_closed_resume_pr_mode_with_branch_does_not_redeliver(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    patch = tmp_path / "p.patch"
    patch.write_bytes(NEW_FILE_PATCH)
    key = seed(
        env,
        repo,
        status=Status.SELF_EXITING,
        sandbox_id="box-5",
        pane_pid=2**22 - 1,
        deliver="pr",
        last_error="gh pr create failed: no auth",
        last_patch={
            "path": str(patch),
            "sha256": "x",
            "applied": False,
            "branch": "cf-agent/x-3",
            "pushed": True,
        },
    )
    monkeypatch.setattr(
        cli.delivery, "deliver_pr", lambda *a, **k: pytest.fail("must not re-deliver")
    )
    res = invoke(["pane-closed"], event_env("pane-9"))
    assert res.exit_code == 0, res.output
    assert "branch cf-agent/x-3 already exists (pushed)" in res.output
    assert not (repo / "new.txt").exists()
    assert env["backend"].boxes["box-5"].destroyed == 1
    assert store_of(env).read(key) is None


def test_pane_closed_resume_pr_mode_without_branch_delivers(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    patch = tmp_path / "p.patch"
    patch.write_bytes(NEW_FILE_PATCH)
    key = seed(
        env,
        repo,
        status=Status.SELF_EXITING,
        sandbox_id="box-5",
        pane_pid=2**22 - 1,
        deliver="pr",
        last_patch={"path": str(patch), "sha256": "x", "applied": False},
    )
    calls: list = []

    def fake(worktree, p, **kw):
        calls.append(p)
        return cli.delivery.DeliverResult(branch="b", commit="c", pushed=True, pr_url="https://u")

    monkeypatch.setattr(cli.delivery, "deliver_pr", fake)
    res = invoke(["pane-closed"], event_env("pane-9"))
    assert res.exit_code == 0, res.output
    assert calls == [patch] and "PR opened https://u" in res.output
    assert not (repo / "new.txt").exists()
    assert store_of(env).read(key) is None


def test_destroy_pr_mode_notifies_pr_url(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    key = seed(
        env, repo, status=Status.KILLED, sandbox_id="box-5", pane_pid=2**22 - 1, deliver="pr"
    )
    monkeypatch.setattr(
        cli.delivery,
        "deliver_pr",
        lambda *a, **k: cli.delivery.DeliverResult(
            branch="b", commit="c", pushed=True, pr_url="https://u/9"
        ),
    )
    res = invoke(["destroy"], ctx_env(repo))
    assert res.exit_code == 0, res.output
    assert "PR opened https://u/9" in result_line(res.output)["summary"]
    body = next(p["body"] for m, p in env["herdr"].calls if m == "notification.show")
    assert "https://u/9" in body
    assert not (repo / "new.txt").exists()
    assert store_of(env).read(key) is None


def test_record_without_deliver_field_defaults_to_apply():
    rec = state.Record.from_dict({"worktree": "/w", "status": "ready"})
    assert rec.deliver == "apply"
    assert state.Record(worktree="/w", status="ready", deliver="pr").to_dict()["deliver"] == "pr"


def test_pane_killed_mid_delivery_after_branch_is_not_redelivered(env, tmp_path, monkeypatch):
    """SIGHUP during `git push` (`_kill_handler` still `os._exit`s): `last_patch` must already
    carry the branch so the hook reports it instead of creating a second branch/PR."""
    repo = make_repo(tmp_path)
    key = _prep_pane_with_deliver(env, repo, monkeypatch, "pr")
    calls: list = []

    def killed_after_branch(worktree, patch, *, on_branch=None, **kw):
        calls.append(patch)
        assert store_of(env).read(key).last_patch["applied"] is False  # persisted before acting
        on_branch("cf-agent/x-9", "c9")
        raise SystemExit(0)  # stands in for os._exit in the signal handler

    monkeypatch.setattr(cli.delivery, "deliver_pr", killed_after_branch)
    res = invoke(["pane"])
    assert res.exit_code == 0
    rec = store_of(env).read(key)
    assert rec.status == Status.SELF_EXITING
    assert rec.last_patch["branch"] == "cf-agent/x-9" and rec.last_patch["pushed"] is False
    assert rec.last_patch["applied"] is False and Path(rec.last_patch["path"]).is_file()
    assert env["backend"].created[0].destroyed == 0
    store_of(env).update(key, lambda r: r.with_(pane_pid=2**22 - 1))  # the pane died
    res = invoke(["pane-closed"], event_env("pane-9"))
    assert res.exit_code == 0, res.output
    assert len(calls) == 1  # no second deliver_pr
    assert "branch cf-agent/x-9 already exists (local only)" in res.output
    assert env["backend"].created[0].destroyed == 1
    assert store_of(env).read(key) is None


def test_pull_into_without_record_never_applies(env, tmp_path):
    repo = make_repo(tmp_path)
    store = store_of(env)
    box = FakeBox(diff=NEW_FILE_PATCH)
    res = cli.pull_into(store, "ghost-key", box, str(repo))
    assert res.changed and not res.applied and res.path is not None and res.path.is_file()
    assert not (repo / "new.txt").exists()
    assert git(repo, "status", "--porcelain") == ""


# ---------------------------------------------------------------- task mode (auto-close)


def test_open_task_stores_it_and_passes_it_to_the_pane(env, tmp_path):
    repo = make_repo(tmp_path)
    res = invoke(["open", "--worktree", str(repo), "--task", "add a parser test"])
    assert res.exit_code == 0, res.output
    opened = next(p for m, p in env["herdr"].calls if m == "plugin.pane.open")
    assert opened["env"]["CF_AGENT_TASK"] == "add a parser test"
    assert store_of(env).read(state.key_for(repo)).task == "add a parser test"


def test_open_without_task_sets_no_task_env(env, tmp_path):
    repo = make_repo(tmp_path)
    assert invoke(["open", "--worktree", str(repo)]).exit_code == 0
    opened = next(p for m, p in env["herdr"].calls if m == "plugin.pane.open")
    assert "CF_AGENT_TASK" not in opened["env"]
    assert store_of(env).read(state.key_for(repo)).task is None


def test_pane_with_task_launches_headless_so_it_closes_itself(env, tmp_path, monkeypatch):
    """Task mode must run `opencode run`, whose exit ends the shell (REMOTE_EXIT)."""
    repo = make_repo(tmp_path)
    prep_pane(env, repo, monkeypatch, [ExitReason.REMOTE_EXIT])
    monkeypatch.setenv("CF_AGENT_TASK", "add a parser test")
    assert invoke(["pane"]).exit_code == 0
    sent = b"".join(env["backend"].boxes["box-1"].conns[0].sent).decode()
    assert "opencode run" in sent and "'add a parser test'" in sent
    assert sent.endswith("; exit\n")


def test_pane_without_task_launches_the_tui(env, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    prep_pane(env, repo, monkeypatch, [ExitReason.REMOTE_EXIT])
    monkeypatch.delenv("CF_AGENT_TASK", raising=False)
    assert invoke(["pane"]).exit_code == 0
    assert env["backend"].boxes["box-1"].conns[0].sent == [cli.AGENT_LAUNCH.encode()]


def test_deliver_summary_prefers_the_task():
    rec = state.Record(worktree="/w", status=Status.READY, sandbox_id="box-9")
    assert cli._deliver_summary(rec) == "changes from sandbox box-9"
    assert cli._deliver_summary(rec.with_(task="add a parser test")) == "add a parser test"
    long = "x" * 200
    out = cli._deliver_summary(rec.with_(task=long))
    assert len(out) == cli.SUMMARY_MAX and out.endswith("…")
    multi = cli._deliver_summary(rec.with_(task="first line\nsecond line"))
    assert multi == "first line"
