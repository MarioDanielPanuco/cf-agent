#!/usr/bin/env sh
# Manual end-to-end check against the live bridge (not in CI). Run once before tagging 0.1.0.
#
# Automates what can run without a human at the terminal (link, sweep, status, open) and
# prints the interactive checklist from the spec's "Testing / E2E" section. Requires a
# running Herdr (HERDR_SOCKET_PATH is only set inside Herdr; run this from a Herdr pane) and
# a config.toml / env with bridge + OpenRouter keys.
#
#   CF_E2E_REPO=https://github.com/octocat/Hello-World scripts/e2e.sh
set -eu

root="$(cd "$(dirname "$0")/.." && pwd)"
repo_url="${CF_E2E_REPO:-https://github.com/octocat/Hello-World}"
work="${CF_E2E_WORKDIR:-${TMPDIR:-/tmp}/cf-agent-e2e}"
py="$root/.venv/bin/python"
plugin_id="mdpan.cf-sandbox"

say() { printf '\n== %s\n' "$*"; }

say "0. prerequisites"
command -v herdr >/dev/null || { echo "herdr not on PATH"; exit 1; }
command -v uv >/dev/null || { echo "uv not on PATH"; exit 1; }
[ -n "${HERDR_SOCKET_PATH:-}" ] || echo "warning: HERDR_SOCKET_PATH unset; run this inside a Herdr pane"
(cd "$root" && uv sync -q)
herdr plugin link "$root" >/dev/null 2>&1 || true
herdr plugin list | grep -q "$plugin_id" || { echo "plugin $plugin_id not linked"; exit 1; }

# The plugin runtime passes these; emulate them so the verbs run outside an action.
: "${HERDR_PLUGIN_STATE_DIR:=$(herdr plugin config-dir "$plugin_id")/state}"
: "${HERDR_PLUGIN_CONFIG_DIR:=$(herdr plugin config-dir "$plugin_id")}"
export HERDR_PLUGIN_STATE_DIR HERDR_PLUGIN_CONFIG_DIR
echo "state dir:  $HERDR_PLUGIN_STATE_DIR"
echo "config dir: $HERDR_PLUGIN_CONFIG_DIR"

say "1. throwaway clone of $repo_url"
rm -rf "$work" && mkdir -p "$work"
git clone -q "$repo_url" "$work/repo"
echo "e2e $(date -u +%Y%m%dT%H%M%SZ)" > "$work/repo/E2E_LOCAL_EDIT.txt"   # uncommitted file must be mirrored

say "2. sweep (startup) + status"
"$py" -m cf_agent sweep
"$py" -m cf_agent status

say "3. open (action) on the throwaway clone"
HERDR_PLUGIN_CONTEXT_JSON="$(printf '{"workspace_cwd":"%s","focused_pane_cwd":"%s"}' "$work/repo" "$work/repo")" \
  "$py" -m cf_agent open | tee "$work/open.out"
head -1 "$work/open.out" | grep -q '^CF_AGENT_RESULT: ' || { echo "first line is not CF_AGENT_RESULT"; exit 1; }
grep -q '"pane_id"' "$work/open.out" || { echo "no pane_id in result"; exit 1; }

cat <<CHECKLIST

== 4. interactive checklist (do these by hand; record the outcome in the tag notes)

 a. In the new pane: header shows "worktree: $work/repo" and no "stale launch" exit 3.
    That proves CF_AGENT_LAUNCH reached the pane via plugin.pane.open env (unverified path).
 b. OpenCode is up (TUI, model from config). Ask it to append a line to E2E_LOCAL_EDIT.txt.
 c. Quit OpenCode, then \`exit\` the shell. ~12 s later the pane prints the pull summary
    ("applied: <patch path>") and closes. Verify:
        git -C $work/repo status --short        # E2E_LOCAL_EDIT.txt changed
        $py -m cf_agent status                  # no record for the clone; pool count back
 d. Reopen (step 3 again), then close the pane from Herdr mid-session (pane close key).
    Expect a "Cloudflare sandbox: pane closed" notification with "destroyed"; status is empty.
 e. Reopen, then briefly kill the local network (e.g. toggle Wi-Fi). Expect
    "connection lost — sandbox kept … Enter: reconnect, q: pull+destroy". Press Enter:
    a fresh PTY opens and \`opencode -c\` resumes (if the TUI rejects -c, type \`opencode\`).
    Then quit as in (c).
 f. Keepalive: reopen, leave the pane idle for 8 minutes with the default resize keepalive,
    then in the sandbox shell run \`ls /workspace/repo/.git\`. It must exist. If it was wiped,
    set the exec fallback (see README "Known limits") and repeat.
 g. Fresh install: push this repo to a throwaway GitHub repo, tag it, run
    \`herdr plugin install <owner>/<repo>\` — the [[build]] hook must create .venv.

CHECKLIST
