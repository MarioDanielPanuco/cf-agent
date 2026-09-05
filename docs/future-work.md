# Future work

Ideas that are out of MVP scope but worth keeping. Each entry says what it is, why, and
what it would take. Nothing here is committed to.

**See `framework.md` for the generalisation**: the four axes (provider, agent, frontend,
delivery), Python protocol sketches for each, and the measurements from this build that
justify them. The entries below are the backlog; that document is the shape they fit into.

## Cloudflare Browser Rendering for in-sandbox web testing

Idea (2026-09-05): when a sandbox agent is doing web work, let it drive a headless browser
through Cloudflare's Browser Rendering service instead of installing Chromium inside the
sandbox image.

Why: the sandbox is half a vCPU and 4 GiB. A bundled Chromium would bloat the image, slow
cold starts, and compete with the agent for memory. Browser Rendering runs the browser on
Cloudflare's side and exposes it over the Workers binding or a REST API, so the sandbox only
needs an HTTP client.

Shape: the bridge Worker already sits in front of every sandbox. Add a Browser Rendering
binding to it and a small route the sandbox can call (screenshot, fetch rendered HTML, run a
Playwright script). Expose it to the agent as a CLI or MCP tool baked into the image.
Preview URLs from the sandbox's own ports (the bridge has `/tunnel/:port`) give the browser
something to point at.

Open questions: whether Browser Rendering can reach a sandbox tunnel URL, per-request cost
versus keeping a warm session, and how to hand screenshots back into the agent's context.

## Budget watchdog and PR delivery

Poll the OpenRouter key endpoint for remaining credit; soft-warn the agent while idle, hard
stop by running the existing self-exit path. Deliver results as a GitHub PR created from the
laptop side (no token in the sandbox), selectable per open with `--deliver apply|pr`.

## Second provider (AWS)

Same `Provider`/`Box`/`PtyConn` Protocol over an EC2 or Lightsail VM with boto3 and the
standard credential chain. Proves the seam is not Cloudflare-shaped.

## Second frontend (OpenHands)

A runtime adapter so OpenHands can target a `Box`. Proves the seam is not Herdr-shaped.

## Usability

`cf-agent setup` to write config and keybindings; human-readable `status`; idle
notifications; `open` falling back to the shell's cwd outside Herdr; quick-start README.
