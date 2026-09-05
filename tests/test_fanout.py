"""fanout.py: headless batch runner, budget guard, and single-branch integration.

No network: a PerTaskProvider/FakeBox pair returns canned ExecResults, `mirror.push` and
`mirror.pull` run against those fakes, and `integrate` runs on a tmp git repo. The runner's
`sleep` seam is a no-op here, so the capacity-backoff, poll and timeout paths cost nothing.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path

import pytest

from cf_agent import agent, deliver, fanout
from cf_agent.fanout import (
    FanoutError,
    Task,
    TaskResult,
    integrate,
    load_tasks,
    openrouter_credit,
    parse_poll,
    parse_tasks,
    run_fanout,
)
from cf_agent.provider import CapacityError, ExecResult, ProviderError

KEY = "sk-or-v1-SUPERSECRETKEYVALUE"

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch):
    for k, v in GIT_ENV.items():
        if k.startswith("GIT_"):
            monkeypatch.setenv(k, v)


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    top = tmp_path / "repo"
    top.mkdir()
    git(top, "init", "-q", "-b", "main")
    (top / "a.txt").write_text("one\n")
    git(top, "add", "-A")
    git(top, "commit", "-q", "-m", "init")
    return top


# ---------------------------------------------------------------- fakes


class FakeBox:
    """Records every script it is given; answers pushes, polls and diffs from canned data."""

    def __init__(self, sid: str, plan: Plan, gate: Gate):
        self.id = sid
        self._plan = plan
        self._gate = gate
        self.scripts: list[str] = []
        self.envs: list[dict[str, str] | None] = []
        self.files: dict[str, bytes] = {}
        self.destroyed = 0
        self.destroy_attempts = 0
        self.poll_timeouts: list[int | None] = []
        self.run_timeouts: list[int | None] = []
        self._polls = 0

    def run(self, script, *, env=None, timeout=600, on_stdout=None, on_stderr=None):
        self.scripts.append(script)
        self.envs.append(env)
        self.run_timeouts.append(timeout)
        if script.startswith("set -e; rm -rf"):  # mirror.push
            return ExecResult(exit_code=0)
        if script.startswith("mkdir -p /workspace/.cf-agent"):  # launch
            self._gate.enter()
            if self._plan.launch_fails:
                return ExecResult(exit_code=1, stderr_bytes=self._plan.stderr)
            return ExecResult(b"started\n", exit_code=0)
        if script.startswith("cat /workspace/.cf-agent/rc"):  # poll
            self._polls += 1
            self.poll_timeouts.append(timeout)
            if self._plan.poll_errors:
                self._plan.poll_errors -= 1
                raise ProviderError(503, "capacity_exceeded", "pool full", "POST", "/v1/exec")
            done = self._plan.rc is not None and self._polls >= self._plan.polls_to_rc
            rc = f"{self._plan.rc}\n" if done else ""
            return ExecResult(f"{rc}---\nline one\nline two\n".encode(), exit_code=0)
        if script.startswith("cd /workspace/repo && ("):  # the verification command
            return ExecResult(b"2 failed\n", exit_code=self._plan.verify_rc)
        if "--name-only" in script:  # mirror.pull, phase 1
            return ExecResult(b"new.txt\0", exit_code=0)
        if "git diff --binary" in script:  # mirror.pull, phase 2
            return ExecResult(self._plan.patch, exit_code=0)
        return ExecResult(exit_code=0)

    def put(self, path, data):
        self.files[path] = data

    def destroy(self):
        self.destroy_attempts += 1
        plan = self._plan
        if plan.destroy_error is not None and (
            plan.destroy_fail_times is None or self.destroy_attempts <= plan.destroy_fail_times
        ):
            raise plan.destroy_error
        self._gate.leave()
        self.destroyed += 1


class Gate:
    """Counting semaphore that records the high-water mark of concurrently live tasks."""

    def __init__(self):
        self._lock = threading.Lock()
        self.live = 0
        self.peak = 0

    def enter(self):
        with self._lock:
            self.live += 1
            self.peak = max(self.peak, self.live)

    def leave(self):
        with self._lock:
            self.live -= 1


def patch_bytes(name: str, line: str) -> bytes:
    body = f"+{line}\n"
    return (
        f"diff --git a/{name} b/{name}\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        f"+++ b/{name}\n"
        "@@ -0,0 +1 @@\n" + body
    ).encode()


class Plan:
    def __init__(
        self,
        *,
        rc: int | None = 0,
        polls_to_rc: int = 1,
        patch: bytes = b"",
        launch_fails: bool = False,
        destroy_error: Exception | None = None,
        destroy_fail_times: int | None = None,
        capacity_failures: int = 0,
        poll_errors: int = 0,
        verify_rc: int = 0,
        stderr: bytes = b"nohup: not found",
    ):
        self.rc = rc
        self.verify_rc = verify_rc
        self.polls_to_rc = polls_to_rc
        self.patch = patch
        self.launch_fails = launch_fails
        self.destroy_error = destroy_error
        self.destroy_fail_times = destroy_fail_times
        self.capacity_failures = capacity_failures
        self.poll_errors = poll_errors
        self.stderr = stderr


CURRENT = threading.local()


class PerTaskProvider:
    """A provider whose plan is chosen by the task the calling thread is running.

    `run_fanout` hands the provider no task context, so the thread-local set by the
    `run_task` wrapper in `run_one_batch` is what maps a `create()` back to its plan.
    """

    def __init__(self, plans: dict[str, Plan], gate: Gate):
        self.plans = plans
        self.gate = gate
        self.boxes: list[FakeBox] = []
        self._lock = threading.Lock()

    def create(self):
        tid = CURRENT.task_id
        plan = self.plans[tid]
        if plan.capacity_failures:
            plan.capacity_failures -= 1
            raise CapacityError(503, "capacity_exceeded", "pool full", "POST", "/v1/sandbox")
        box = FakeBox(f"sb-{tid}", plan, self.gate)
        with self._lock:
            self.boxes.append(box)
        return box


def run_one_batch(tasks, plans, repo, out, gate=None, monkeypatch=None, **kw):
    """Run `tasks` against a per-task plan and return (results, provider, gate)."""
    gate = gate or Gate()
    prov = PerTaskProvider(plans, gate)
    kw.setdefault("sleep", lambda _s: None)  # capacity backoff and poll waits cost nothing
    real_run_task = fanout.run_task

    def wrapped(task, **kwargs):
        CURRENT.task_id = task.id
        return real_run_task(task, **kwargs)

    fanout.run_task = wrapped
    try:
        results = run_fanout(
            tasks,
            worktree=repo,
            out_dir=out,
            provider_factory=lambda: prov,
            openrouter_key=KEY,
            model="openrouter/m",
            **kw,
        )
    finally:
        fanout.run_task = real_run_task
    return results, prov, gate


# ---------------------------------------------------------------- tasks file validation


def test_parse_tasks_accepts_a_well_formed_list():
    tasks = parse_tasks([{"id": "a-1", "task": "do a"}, {"id": "b", "task": "do b", "model": "m"}])
    assert [t.id for t in tasks] == ["a-1", "b"]
    assert tasks[1].model == "m"


@pytest.mark.parametrize(
    "doc,fragment",
    [
        ({"id": "a", "task": "x"}, "must be a JSON list"),
        ([], "empty"),
        ([{"id": "A", "task": "x"}], "slug"),
        ([{"id": "a b", "task": "x"}], "slug"),
        ([{"id": "a", "task": "x"}, {"id": "a", "task": "y"}], "duplicate"),
        ([{"id": "a", "task": "   "}], "non-empty"),
        ([{"id": "a", "task": "x" * 8193}], "8192"),
        ([{"id": "a", "task": "x", "extra": 1}], "unknown keys"),
        ([{"task": "x"}], "slug"),
    ],
)
def test_parse_tasks_rejects_bad_documents(doc, fragment):
    with pytest.raises(FanoutError) as exc:
        parse_tasks(doc)
    assert fragment in str(exc.value)


def test_load_tasks_reports_invalid_json_before_anything_is_created(tmp_path):
    p = tmp_path / "tasks.json"
    p.write_text("{not json")
    with pytest.raises(FanoutError) as exc:
        load_tasks(p)
    assert "invalid JSON" in str(exc.value)


def test_load_tasks_reads_a_file(tmp_path):
    p = tmp_path / "tasks.json"
    p.write_text(json.dumps([{"id": "a", "task": "first line\nsecond"}]))
    (t,) = load_tasks(p)
    assert t.summary == "first line"


# ---------------------------------------------------------------- launch + poll strings


def test_launch_script_is_detached_and_records_rc():
    script = fanout.launch_script("fix the bug", "openrouter/m")
    assert script.startswith("mkdir -p /workspace/.cf-agent && cd /workspace/repo && nohup sh -c ")
    assert "echo $? > /workspace/.cf-agent/rc" in script
    assert script.endswith("> /workspace/.cf-agent/log 2>&1 & echo started")
    # No `clear &&` and no `; exit`: both belong to the PTY pane path only.
    assert "clear &&" not in script
    assert "; exit" not in script


def test_run_launch_still_builds_on_the_shared_headless_command():
    inner = agent.headless_command("t", "openrouter/m")
    assert agent.run_launch("t", "openrouter/m") == f"clear && {inner}; exit\n"
    assert inner in fanout.launch_script("t", "openrouter/m").replace("'\\''", "'")


def test_parse_poll_waits_for_the_rc_file():
    assert parse_poll("---\nrunning\n") == (None, "running")
    assert parse_poll("0\n---\nall done\n") == (0, "all done")
    assert parse_poll("3\n---\nboom\n")[0] == 3


def test_parse_poll_keeps_only_the_last_lines():
    body = "\n".join(f"l{i}" for i in range(200))
    rc, tail = parse_poll(f"0\n---\n{body}")
    assert rc == 0
    assert tail.splitlines()[0] == "l160"
    assert len(tail.splitlines()) == fanout.LOG_TAIL_LINES


# ---------------------------------------------------------------- the runner


def test_happy_path_pulls_a_patch_and_destroys_the_sandbox(repo, tmp_path):
    out = tmp_path / "out"
    plans = {"a": Plan(rc=0, polls_to_rc=3, patch=patch_bytes("new.txt", "hello"))}
    results, prov, _ = run_one_batch([Task("a", "do a")], plans, repo, out)
    (r,) = results
    assert (r.ok, r.status, r.rc, r.changed) == (True, "ok", 0, True)
    assert Path(r.patch).parent == out and Path(r.patch).exists()
    assert r.bytes > 0
    assert r.log_tail == "line one\nline two"
    box = prov.boxes[0]
    assert box.destroyed == 1
    assert r.destroy_error is None
    # The key travelled only in the launch exec's env, never in a script.
    launch = next(s for s in box.scripts if s.startswith("mkdir -p"))
    assert KEY not in launch
    assert {"OPENROUTER_API_KEY": KEY} in [e for e in box.envs if e]


def test_rc_appearing_after_k_polls_is_awaited(repo, tmp_path):
    plans = {"a": Plan(rc=0, polls_to_rc=4, patch=patch_bytes("new.txt", "x"))}
    results, prov, _ = run_one_batch([Task("a", "do a")], plans, repo, tmp_path / "o")
    polls = [s for s in prov.boxes[0].scripts if s.startswith("cat /workspace/.cf-agent/rc")]
    assert len(polls) == 4
    assert results[0].ok


def test_timeout_records_a_timeout_and_still_pulls(repo, tmp_path, monkeypatch):
    clock = {"t": 0.0}

    def mono():
        clock["t"] += 100.0
        return clock["t"]

    plans = {"a": Plan(rc=None, patch=patch_bytes("new.txt", "partial"))}
    results, prov, _ = run_one_batch(
        [Task("a", "do a")], plans, repo, tmp_path / "o", timeout_s=300, monotonic=mono
    )
    (r,) = results
    assert r.status == "timeout" and not r.ok
    assert "timed out" in r.error
    assert r.changed and Path(r.patch).exists()  # a partial patch is still kept
    assert prov.boxes[0].destroyed == 1


def test_capacity_then_success_retries_create(repo, tmp_path):
    plans = {"a": Plan(capacity_failures=3, patch=patch_bytes("new.txt", "x"))}
    results, prov, _ = run_one_batch([Task("a", "do a")], plans, repo, tmp_path / "o")
    assert results[0].ok
    assert len(prov.boxes) == 1  # three CapacityErrors, then one box


def test_destroy_is_retried_before_the_sandbox_is_called_leaked(repo, tmp_path):
    """503 on DELETE is the steady state at the pool cap, so it must be retried, and a
    sandbox that survives every retry must leave a record something else can reap."""
    err = ProviderError(503, "capacity_exceeded", "pool full", "DELETE", "/v1/sandbox/sb-a")
    plans = {"a": Plan(patch=patch_bytes("new.txt", "x"), destroy_error=err)}
    orphans: list[tuple[str, str, str]] = []
    stats: dict = {}
    results, prov, _ = run_one_batch(
        [Task("a", "do a")],
        plans,
        repo,
        tmp_path / "o",
        orphan_sink=lambda tid, sid, err_: orphans.append((tid, sid, err_)),
        stats=stats,
    )
    (r,) = results
    assert prov.boxes[0].destroy_attempts > 1  # retried, not given up on after one 503
    assert "sb-a" in r.destroy_error and "leaked" in r.destroy_error.lower()
    assert orphans == [("a", "sb-a", r.destroy_error)]
    assert stats["leaked_sandboxes"] == ["sb-a"]
    assert r.ok  # the task itself succeeded; the leak is reported alongside


def test_destroy_that_succeeds_on_a_retry_is_not_a_leak(repo, tmp_path):
    err = ProviderError(503, "capacity_exceeded", "pool full", "DELETE", "/v1/sandbox/sb-a")
    plans = {"a": Plan(patch=patch_bytes("new.txt", "x"), destroy_error=err, destroy_fail_times=2)}
    orphans: list = []
    results, prov, _ = run_one_batch(
        [Task("a", "do a")], plans, repo, tmp_path / "o", orphan_sink=lambda *a: orphans.append(a)
    )
    assert prov.boxes[0].destroyed == 1 and prov.boxes[0].destroy_attempts == 3
    assert results[0].destroy_error is None and not orphans


def test_every_created_sandbox_id_hits_disk_before_the_task_runs(repo, tmp_path):
    out = tmp_path / "o"
    plans = {"a": Plan(patch=patch_bytes("new.txt", "x"))}
    run_one_batch([Task("a", "do a")], plans, repo, out)
    lines = [json.loads(x) for x in (out / fanout.SANDBOX_LOG_NAME).read_text().splitlines()]
    assert [(e["event"], e["sandbox_id"]) for e in lines] == [
        ("created", "sb-a"),
        ("destroyed", "sb-a"),
    ]


def test_destroy_404_counts_as_success(repo, tmp_path):
    err = ProviderError(404, "not_found", "gone", "DELETE", "/v1/sandbox/sb-a")
    plans = {"a": Plan(patch=patch_bytes("new.txt", "x"), destroy_error=err)}
    results, _, _ = run_one_batch([Task("a", "do a")], plans, repo, tmp_path / "o")
    assert results[0].destroy_error is None


def test_a_failing_task_does_not_abort_the_batch(repo, tmp_path):
    plans = {
        "a": Plan(patch=patch_bytes("a.new", "x")),
        "b": Plan(launch_fails=True),
        "c": Plan(rc=2, patch=b""),
        "d": Plan(patch=patch_bytes("d.new", "y")),
    }
    tasks = [Task(i, f"do {i}") for i in "abcd"]
    results, prov, _ = run_one_batch(tasks, plans, repo, tmp_path / "o", concurrency=1)
    by_id = {r.id: r for r in results}
    assert by_id["a"].ok and by_id["d"].ok
    assert by_id["b"].status == "failed" and "agent launch failed" in by_id["b"].error
    assert by_id["c"].status == "failed" and by_id["c"].rc == 2
    assert all(b.destroyed == 1 for b in prov.boxes)


def test_every_sandbox_is_destroyed_even_when_the_task_raises(repo, tmp_path, monkeypatch):
    boom = RuntimeError("push exploded")

    def bad_push(box, worktree, *, model, deny=()):
        raise boom

    monkeypatch.setattr(fanout.mirror, "push", bad_push)
    plans = {i: Plan() for i in "abc"}
    tasks = [Task(i, f"do {i}") for i in "abc"]
    results, prov, _ = run_one_batch(tasks, plans, repo, tmp_path / "o", concurrency=2)
    assert all(r.status == "error" and "push exploded" in r.error for r in results)
    assert len(prov.boxes) == 3
    assert all(b.destroyed == 1 for b in prov.boxes)


def test_concurrency_never_exceeds_the_limit(repo, tmp_path):
    gate = Gate()
    ids = [f"t{i}" for i in range(9)]
    plans = {i: Plan(rc=0, polls_to_rc=3, patch=patch_bytes(f"{i}.txt", i)) for i in ids}
    results, _, gate = run_one_batch(
        [Task(i, f"do {i}") for i in ids], plans, repo, tmp_path / "o", gate=gate, concurrency=3
    )
    assert len(results) == 9
    assert gate.peak <= 3
    assert [r.id for r in results] == ids  # results come back in task order


def test_each_worker_thread_gets_its_own_provider(repo, tmp_path):
    made: list[int] = []
    lock = threading.Lock()
    gate = Gate()

    class Counting:
        def __init__(self):
            with lock:
                made.append(threading.get_ident())

        def create(self):
            return FakeBox("sb", Plan(patch=patch_bytes("n.txt", "x")), gate)

    run_fanout(
        [Task(f"t{i}", "do") for i in range(6)],
        worktree=repo,
        out_dir=tmp_path / "o",
        provider_factory=Counting,
        openrouter_key=KEY,
        model="openrouter/m",
        concurrency=3,
    )
    # One BridgeClient per worker thread, not per task: httpx.Client is not thread-safe.
    assert len(made) <= 3
    assert len(set(made)) == len(made)


# ---------------------------------------------------------------- budget guard


def test_budget_floor_stops_further_starts(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(fanout, "CREDIT_CACHE_S", 0.0)  # one reading per task start
    calls = {"n": 0}

    def credit():
        calls["n"] += 1
        remaining = 10.0 if calls["n"] <= 2 else 0.10
        return {"limit": 10.0, "usage": 10.0 - remaining, "remaining": remaining}

    ids = ["a", "b", "c", "d", "e"]
    plans = {i: Plan(patch=patch_bytes(f"{i}.txt", i)) for i in ids}
    results, prov, _ = run_one_batch(
        [Task(i, f"do {i}") for i in ids],
        plans,
        repo,
        tmp_path / "o",
        concurrency=1,
        budget_floor=0.50,
        credit_fn=credit,
    )
    by_id = {r.id: r for r in results}
    assert by_id["a"].ok and by_id["b"].ok
    for i in ("c", "d", "e"):
        assert by_id[i].status == "skipped"
        assert "budget floor" in by_id[i].error
    assert len(prov.boxes) == 2  # nothing was created for the skipped tasks


def test_an_uncapped_key_never_blocks(repo, tmp_path):
    def credit():
        return {"limit": None, "usage": 3.0, "remaining": None}

    plans = {"a": Plan(patch=patch_bytes("n.txt", "x"))}
    results, _, _ = run_one_batch(
        [Task("a", "do a")], plans, repo, tmp_path / "o", credit_fn=credit
    )
    assert results[0].ok


def test_openrouter_credit_computes_remaining_and_hides_the_key():
    import httpx

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"data": {"limit": 5.0, "usage": 1.25}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        out = openrouter_credit(KEY, client=client)
    assert out == {"limit": 5.0, "usage": 1.25, "remaining": 3.75}
    assert seen["auth"] == f"Bearer {KEY}"
    assert seen["url"] == fanout.CREDIT_URL


def test_openrouter_credit_null_limit_means_no_remaining():
    import httpx

    def handler(request):
        return httpx.Response(200, json={"data": {"limit": None, "usage": 2.0}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert openrouter_credit(KEY, client=client)["remaining"] is None


def test_openrouter_credit_error_carries_no_key():
    import httpx

    def handler(request):
        return httpx.Response(401, json={"error": "bad key " + KEY})

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(ProviderError) as exc,
    ):
        openrouter_credit(KEY, client=client)
    assert KEY not in repr(exc.value)


# ---------------------------------------------------------------- integrate


def _result(tid: str, patch: Path, *, summary: str = "") -> TaskResult:
    return TaskResult(
        id=tid,
        ok=True,
        status="ok",
        changed=True,
        patch=str(patch),
        summary=summary or f"do {tid}",
        model="openrouter/m",
        sandbox_id=f"sb-{tid}",
        seconds=1.0,
    )


def _write(tmp_path: Path, name: str, data: bytes) -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


def test_integrate_applies_in_id_order_on_one_branch(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(deliver, "run_gh", lambda args, cwd: subprocess.CompletedProcess(args, 1))
    results = [
        _result("b-second", _write(tmp_path, "b.patch", patch_bytes("b.txt", "bee"))),
        _result("a-first", _write(tmp_path, "a.patch", patch_bytes("a2.txt", "ay"))),
    ]
    head_before = git(repo, "rev-parse", "HEAD").strip()
    integ = integrate(repo, results, push=False)
    assert integ.branch and integ.branch.startswith("cf-agent/fanout-")
    assert set(integ.commits) == {"a-first", "b-second"}
    subjects = git(repo, "log", "--format=%s", f"{head_before}..{integ.branch}").split("\n")
    subjects = [s for s in subjects if s]
    assert subjects == ["b-second: do b-second", "a-first: do a-first"]  # newest first
    # The user's checkout and index are untouched.
    assert git(repo, "rev-parse", "HEAD").strip() == head_before
    assert git(repo, "status", "--porcelain") == ""


def test_integrate_skips_a_conflicting_patch_and_keeps_it(repo, tmp_path):
    conflict = _write(
        tmp_path,
        "c.patch",
        b"diff --git a/a.txt b/a.txt\nindex 111..222 100644\n--- a/a.txt\n+++ b/a.txt\n"
        b"@@ -1 +1 @@\n-nothing like this\n+other\n",
    )
    good = _write(tmp_path, "g.patch", patch_bytes("g.txt", "gee"))
    results = [_result("a-conflict", conflict), _result("b-good", good)]
    integ = integrate(repo, results, push=False)
    assert list(integ.commits) == ["b-good"]
    assert [tid for tid, _ in integ.skipped] == ["a-conflict"]
    assert "apply --check failed" in integ.skipped[0][1]
    assert conflict.exists()  # the patch is kept for the user to finish by hand


def test_integrate_reports_a_missing_origin_and_keeps_the_branch(repo, tmp_path):
    results = [_result("a", _write(tmp_path, "a.patch", patch_bytes("n.txt", "x")))]
    integ = integrate(repo, results, push=True)
    assert integ.branch and not integ.pushed and integ.pr_url is None
    assert "no origin remote" in integ.error
    assert git(repo, "rev-parse", "--verify", integ.branch).strip()


def test_integrate_with_nothing_to_do(repo):
    integ = integrate(repo, [TaskResult(id="a", status="failed")], push=False)
    assert integ.branch is None and "nothing to integrate" in integ.error


def test_pr_body_tables_every_task_and_lists_the_skipped(tmp_path):
    ok = _result("a", tmp_path / "a.patch")
    bad = TaskResult(id="b", status="timeout", error="timed out after 60 s", seconds=60.0)
    integ = fanout.IntegrateResult(commits={"a": "0" * 40}, skipped=[("c", "did not apply")])
    body = fanout._pr_body([ok, bad], integ)
    assert "| `a` | ok |" in body and "| `b` | timeout |" in body
    assert "```text" in body  # sandbox-derived reasons are fenced, never markdown
    assert "c: did not apply" in body
    assert "b: timed out after 60 s" in body


# ---------------------------------------------------------------- report / table


def test_report_and_table_contain_no_secret(repo, tmp_path):
    out = tmp_path / "o"
    plans = {"a": Plan(patch=patch_bytes("n.txt", "x")), "b": Plan(rc=1)}
    results, _, _ = run_one_batch(
        [Task("a", "do a"), Task("b", "do b")], plans, repo, out, concurrency=1
    )
    integ = integrate(repo, results, push=False)
    report = fanout.write_report(
        out,
        results,
        integ,
        credit_start={"limit": 5.0, "usage": 0.0, "remaining": 5.0},
        credit_end={"limit": 5.0, "usage": 0.4, "remaining": 4.6},
    )
    text = report.read_text()
    assert KEY not in text
    doc = json.loads(text)
    assert doc["credit_start"]["remaining"] == 5.0 and doc["credit_end"]["remaining"] == 4.6
    assert {t["id"] for t in doc["tasks"]} == {"a", "b"}
    # The sandbox-written log is recorded, but explicitly labelled as untrusted data.
    assert doc["tasks"][0]["log_tail_untrusted"] == "line one\nline two"
    assert "untrusted" in doc["note"]
    table = fanout.format_table(results, integ)
    assert KEY not in table
    assert table.splitlines()[0].startswith("TASK")
    assert "line one" not in table  # agent output never reaches the table


# ---------------------------------------------------------------- the CLI verb


def _cli_env(monkeypatch, tmp_path):
    from cf_agent import cli
    from cf_agent.config import Config

    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(
        cli,
        "load_config",
        lambda: Config(
            bridge_url="https://bridge.example",
            bridge_key="BRIDGESECRET",
            openrouter_key=KEY,
            model="openrouter/x/y",
            path=Path("/cfg/config.toml"),
            _sources={"bridge_key": "env", "openrouter_key": "file"},
        ),
    )
    return cli


def test_fanout_cli_rejects_a_bad_tasks_file_before_creating_anything(monkeypatch, tmp_path, repo):
    from click.testing import CliRunner

    cli = _cli_env(monkeypatch, tmp_path)
    started = []
    monkeypatch.setattr(fanout, "run_fanout", lambda *a, **k: started.append(1) or [])
    bad = tmp_path / "tasks.json"
    bad.write_text(json.dumps([{"id": "a", "task": "x"}, {"id": "a", "task": "y"}]))
    res = CliRunner().invoke(
        cli.cli, ["fanout", "--worktree", str(repo), "--tasks", str(bad)], catch_exceptions=False
    )
    assert res.exit_code == 2
    assert "duplicate id" in res.output
    assert not started


def test_fanout_cli_runs_integrates_and_reports(monkeypatch, tmp_path, repo):
    from click.testing import CliRunner

    cli = _cli_env(monkeypatch, tmp_path)
    patch = _write(tmp_path, "a.patch", patch_bytes("n.txt", "x"))
    seen = {}

    def fake_run(tasks, **kw):
        seen.update(kw)
        return [_result("a", patch)]

    monkeypatch.setattr(fanout, "run_fanout", fake_run)
    monkeypatch.setattr(fanout, "openrouter_credit", lambda k: {"limit": 5.0, "remaining": 4.0})
    monkeypatch.setattr(deliver, "run_gh", lambda args, cwd: subprocess.CompletedProcess(args, 1))
    tasks_file = tmp_path / "tasks.json"
    tasks_file.write_text(json.dumps([{"id": "a", "task": "do a"}]))
    out = tmp_path / "out"
    res = CliRunner().invoke(
        cli.cli,
        ["fanout", "--worktree", str(repo), "--tasks", str(tasks_file), "--out", str(out)],
        catch_exceptions=False,
    )
    assert res.exit_code == 0, res.output
    assert KEY not in res.output
    assert seen["openrouter_key"] == KEY and seen["model"] == "openrouter/x/y"
    doc = json.loads((out / "report.json").read_text())
    assert doc["integration"]["branch"].startswith("cf-agent/fanout-")
    assert "no origin remote" in doc["integration"]["error"]
    assert KEY not in json.dumps(doc)


# ---------------------------------------------------------------- poll resilience


def test_a_transient_poll_error_does_not_discard_the_task(repo, tmp_path):
    """One 503 on a poll must not throw away a task that has already been paid for."""
    plans = {"a": Plan(rc=0, polls_to_rc=2, poll_errors=1, patch=patch_bytes("n.txt", "x"))}
    results, prov, _ = run_one_batch([Task("a", "do a")], plans, repo, tmp_path / "o")
    (r,) = results
    assert (r.ok, r.status, r.rc) == (True, "ok", 0)
    assert r.changed and Path(r.patch).exists()
    assert prov.boxes[0].destroyed == 1


def test_persistent_poll_errors_still_pull_a_partial_patch(repo, tmp_path):
    plans = {"a": Plan(rc=0, poll_errors=99, patch=patch_bytes("n.txt", "partial"))}
    results, prov, _ = run_one_batch([Task("a", "do a")], plans, repo, tmp_path / "o")
    (r,) = results
    assert r.status == "failed" and not r.ok
    assert "poll" in r.error
    assert prov.boxes[0]._polls == fanout.POLL_FAIL_MAX  # gives up, does not spin to the deadline
    assert r.changed and Path(r.patch).exists()  # the patch is still pulled


def test_polls_and_pulls_carry_their_own_exec_timeout(repo, tmp_path):
    plans = {"a": Plan(rc=0, polls_to_rc=2, patch=patch_bytes("n.txt", "x"))}
    _, prov, _ = run_one_batch([Task("a", "do a")], plans, repo, tmp_path / "o")
    box = prov.boxes[0]
    assert box.poll_timeouts == [fanout.POLL_EXEC_TIMEOUT_S] * 2
    # mirror.pull's execs are bounded too (the bridge default is 600 s per call).
    diffs = [t for s_, t in zip(box.scripts, box.run_timeouts, strict=True) if "git diff" in s_]
    assert diffs and all(t == fanout.PULL_EXEC_TIMEOUT_S for t in diffs)


def test_a_set_cancel_event_skips_the_rest_of_the_batch(repo, tmp_path):
    cancel = threading.Event()
    cancel.set()
    plans = {i: Plan(patch=patch_bytes(f"{i}.txt", i)) for i in "ab"}
    results, prov, _ = run_one_batch(
        [Task(i, f"do {i}") for i in "ab"], plans, repo, tmp_path / "o", cancel=cancel
    )
    assert all(r.status == "skipped" and "cancel" in r.error for r in results)
    assert not prov.boxes


# ---------------------------------------------------------------- budget guard failures


def _raising_credit(exc: Exception):
    def credit():
        raise exc

    return credit


def test_credit_outages_are_counted_and_eventually_stop_the_batch(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(fanout, "CREDIT_CACHE_S", 0.0)
    exc = ProviderError(429, None, "HTTP 429", "GET", "/api/v1/key")
    ids = ["a", "b", "c", "d", "e"]
    plans = {i: Plan(patch=patch_bytes(f"{i}.txt", i)) for i in ids}
    stats: dict = {}
    results, prov, _ = run_one_batch(
        [Task(i, f"do {i}") for i in ids],
        plans,
        repo,
        tmp_path / "o",
        concurrency=1,
        credit_fn=_raising_credit(exc),
        stats=stats,
    )
    by_id = {r.id: r for r in results}
    assert len(prov.boxes) == fanout.CREDIT_FAIL_MAX - 1  # the guard is off for those only
    for i in ids[fanout.CREDIT_FAIL_MAX - 1 :]:
        assert by_id[i].status == "skipped"
        assert "budget guard unavailable" in by_id[i].error
        assert "--budget-floor 0" in by_id[i].error
    assert stats["credit_failures"] >= fanout.CREDIT_FAIL_MAX
    assert stats["credit_last_error"] == "ProviderError"


def test_budget_floor_zero_is_an_explicit_opt_out(repo, tmp_path):
    plans = {i: Plan(patch=patch_bytes(f"{i}.txt", i)) for i in "abc"}
    stats: dict = {}
    results, prov, _ = run_one_batch(
        [Task(i, f"do {i}") for i in "abc"],
        plans,
        repo,
        tmp_path / "o",
        concurrency=1,
        budget_floor=0.0,
        credit_fn=_raising_credit(RuntimeError("boom")),
        stats=stats,
    )
    assert all(r.ok for r in results) and len(prov.boxes) == 3
    assert stats["credit_failures"] == 0  # the endpoint is not called at all


def test_credit_is_cached_between_task_starts(repo, tmp_path):
    calls = {"n": 0}

    def credit():
        calls["n"] += 1
        return {"limit": 10.0, "usage": 0.0, "remaining": 10.0}

    plans = {i: Plan(patch=patch_bytes(f"{i}.txt", i)) for i in "abcd"}
    results, _, _ = run_one_batch(
        [Task(i, f"do {i}") for i in "abcd"],
        plans,
        repo,
        tmp_path / "o",
        concurrency=1,
        credit_fn=credit,
    )
    assert all(r.ok for r in results)
    assert calls["n"] == 1  # one HTTP call for the whole (fast) batch, not one per task


# ---------------------------------------------------------------- sandbox-authored text


def test_sandbox_stderr_never_reaches_the_terminal_or_the_pr_body_raw(repo, tmp_path):
    """`stderr` is written by a shell running a model: it can carry ANSI, CR, mentions and
    (via a `set -x` in the image profile) the exported key."""
    plans = {"a": Plan(launch_fails=True)}
    plans["a"].stderr = b"\x1b[2Jwiped\r@org/team " + KEY.encode()
    results, _, _ = run_one_batch([Task("a", "do a")], plans, repo, tmp_path / "o")
    (r,) = results
    assert r.status == "failed"
    assert KEY not in r.error and "\x1b" not in r.error and "\r" not in r.error
    assert "[redacted]" in r.error
    table = fanout.format_table(results)
    body = fanout._pr_body(results, fanout.IntegrateResult())
    for text in (table, body, json.dumps(r.report())):
        assert KEY not in text
        assert "\x1b[2J" not in text


# ---------------------------------------------------------------- integrate baseline


def test_integrate_applies_onto_the_mirrored_working_tree_not_head(repo, tmp_path):
    """mirror.push commits the working tree, so a patch's context is the dirty file."""
    (repo / "a.txt").write_text("one\ntwo\n")  # uncommitted: the sandbox saw this
    patch = _write(
        tmp_path,
        "a.patch",
        b"diff --git a/a.txt b/a.txt\nindex 111..222 100644\n--- a/a.txt\n+++ b/a.txt\n"
        b"@@ -1,2 +1,3 @@\n one\n two\n+three\n",
    )
    integ = integrate(repo, [_result("a", patch)], push=False)
    assert integ.error is None and not integ.skipped
    assert list(integ.commits) == ["a"]
    blob = git(repo, "show", f"{integ.branch}:a.txt")
    assert blob == "one\ntwo\nthree\n"
    assert deliver.BASELINE_SUBJECT in git(repo, "log", "--format=%s", integ.branch)
    # The user's checkout and index are still untouched.
    assert (repo / "a.txt").read_text() == "one\ntwo\n"
    assert git(repo, "status", "--porcelain").strip() == "M a.txt"


def test_fanout_cli_records_a_leak_as_an_orphan_and_shouts_about_it(monkeypatch, tmp_path, repo):
    """A sandbox that survived every DELETE must be reapable after the batch exits."""
    from click.testing import CliRunner

    from cf_agent import state

    cli = _cli_env(monkeypatch, tmp_path)

    def fake_run(tasks, **kw):
        kw["orphan_sink"]("a", "sb-leaked", "destroy failed after retries (503 -)")
        kw["stats"].update({"leaked_sandboxes": ["sb-leaked"], "credit_failures": 0})
        return [TaskResult(id="a", status="failed", sandbox_id="sb-leaked")]

    monkeypatch.setattr(fanout, "run_fanout", fake_run)
    monkeypatch.setattr(fanout, "openrouter_credit", lambda k: {"limit": 5.0, "remaining": 4.0})
    tasks_file = tmp_path / "tasks.json"
    tasks_file.write_text(json.dumps([{"id": "a", "task": "do a"}]))
    out = tmp_path / "out"
    res = CliRunner().invoke(
        cli.cli,
        ["fanout", "--worktree", str(repo), "--tasks", str(tasks_file), "--out", str(out)],
        catch_exceptions=False,
    )
    assert res.exit_code == 1
    assert "LEAKED SANDBOXES (1): sb-leaked" in res.stderr
    store = state.StateStore(tmp_path / "state")
    orphans = [rec for _k, rec in store.records() if rec.status is state.Status.ORPHAN]
    assert [r.sandbox_id for r in orphans] == ["sb-leaked"]
    doc = json.loads((out / "report.json").read_text())
    assert doc["batch"]["leaked_sandboxes"] == ["sb-leaked"]


def test_fanout_cli_reports_credit_outages(monkeypatch, tmp_path, repo):
    from click.testing import CliRunner

    cli = _cli_env(monkeypatch, tmp_path)

    def fake_run(tasks, **kw):
        kw["stats"].update(
            {"credit_failures": 3, "credit_last_error": "ProviderError", "stopped": True}
        )
        return [TaskResult(id="a", status="skipped", error="skipped: budget guard unavailable")]

    monkeypatch.setattr(fanout, "run_fanout", fake_run)
    monkeypatch.setattr(fanout, "openrouter_credit", lambda k: {"limit": 5.0, "remaining": 4.0})
    tasks_file = tmp_path / "tasks.json"
    tasks_file.write_text(json.dumps([{"id": "a", "task": "do a"}]))
    res = CliRunner().invoke(
        cli.cli,
        [
            "fanout",
            "--worktree",
            str(repo),
            "--tasks",
            str(tasks_file),
            "--out",
            str(tmp_path / "o"),
        ],
        catch_exceptions=False,
    )
    assert "budget guard: 3 credit lookup failure(s) (last ProviderError)" in res.output
    assert "stopped starting tasks" in res.output


def test_fanout_cli_installs_a_cooperative_sigint_handler(monkeypatch, tmp_path, repo):
    import signal as _signal

    from click.testing import CliRunner

    cli = _cli_env(monkeypatch, tmp_path)
    seen: dict = {}

    def fake_run(tasks, **kw):
        seen["cancel"] = kw["cancel"]
        handler = _signal.getsignal(_signal.SIGINT)
        assert callable(handler)
        handler(_signal.SIGINT, None)  # what Ctrl-C does
        return [TaskResult(id="a", status="skipped", error="skipped: cancelled")]

    monkeypatch.setattr(fanout, "run_fanout", fake_run)
    monkeypatch.setattr(fanout, "openrouter_credit", lambda k: {"limit": 5.0, "remaining": 4.0})
    tasks_file = tmp_path / "tasks.json"
    tasks_file.write_text(json.dumps([{"id": "a", "task": "do a"}]))
    res = CliRunner().invoke(
        cli.cli,
        [
            "fanout",
            "--worktree",
            str(repo),
            "--tasks",
            str(tasks_file),
            "--out",
            str(tmp_path / "o"),
        ],
        catch_exceptions=False,
    )
    assert seen["cancel"].is_set()
    assert "interrupted" in res.output


# ---------------------------------------------------------------- verification gate


def test_verify_failure_marks_the_task_not_ok(repo, tmp_path):
    """The agent exiting 0 is not success: the verification command decides.

    Measured 2026-09-05: three agents exited 0 with a red suite or an empty diff, and the
    red ones reached the integration branch because rc was the only gate.
    """
    tasks = [Task(id="t1", task="do it", verify="uv run pytest -q")]
    plans = {"t1": Plan(rc=0, patch=patch_bytes("new.txt", "hello"), verify_rc=1)}
    results, _, _ = run_one_batch(tasks, plans, repo, tmp_path / "out")
    [res] = results
    assert res.status == "failed_verify" and res.ok is False
    assert res.verify_rc == 1
    assert res.patch is not None, "the patch is still kept for inspection"


def test_verify_success_keeps_the_task_ok(repo, tmp_path):
    tasks = [Task(id="t1", task="do it", verify="uv run pytest -q")]
    plans = {"t1": Plan(rc=0, patch=patch_bytes("new.txt", "hello"), verify_rc=0)}
    results, _, _ = run_one_batch(tasks, plans, repo, tmp_path / "out")
    assert results[0].status == "ok" and results[0].ok and results[0].verify_rc == 0


def test_without_a_verify_command_nothing_is_verified(repo, tmp_path):
    tasks = [Task(id="t1", task="do it")]
    plans = {"t1": Plan(rc=0, patch=patch_bytes("new.txt", "hello"), verify_rc=1)}
    results, _, _ = run_one_batch(tasks, plans, repo, tmp_path / "out")
    assert results[0].status == "ok" and results[0].verify_rc is None


def test_a_failed_verification_is_not_integrated(repo, tmp_path):
    tasks = [Task(id="good", task="a", verify="x"), Task(id="bad", task="b", verify="x")]
    plans = {
        "good": Plan(rc=0, patch=patch_bytes("a.txt", "a"), verify_rc=0),
        "bad": Plan(rc=0, patch=patch_bytes("b.txt", "b"), verify_rc=1),
    }
    results, _, _ = run_one_batch(tasks, plans, repo, tmp_path / "out")
    assert [r.id for r in results if r.ok] == ["good"]


def test_pool_error_is_a_transient_start_not_a_dead_task():
    """A sandbox id is issued before a container exists, so the start surfaces on the first
    exec as `pool_error`. Six of thirteen tasks died on it before it was retried."""
    assert fanout._transient_start(ProviderError(503, "pool_error", "x", "POST", "/e"))
    assert fanout._transient_start(CapacityError(503, "capacity_exceeded", "x", "POST", "/e"))
    assert not fanout._transient_start(ProviderError(500, "exec_error", "x", "POST", "/e"))


def test_tasks_file_accepts_a_per_task_verify():
    [t] = fanout.parse_tasks([{"id": "a", "task": "do", "verify": "pytest -q"}])
    assert t.verify == "pytest -q"
    with pytest.raises(fanout.FanoutError):
        fanout.parse_tasks([{"id": "a", "task": "do", "verify": ""}])
