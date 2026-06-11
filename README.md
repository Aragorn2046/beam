# beam

**One-tap Claude Code sessions on your home machine, started from your phone.**

Open beam on your phone, type an optional first prompt, hit **Beam up a
session**. beam launches `claude --remote-control --permission-mode auto` in a
detached tmux session on your always-on machine. Seconds later the session
appears in the official **Claude mobile app under Remote Control**, where you
continue interactively — auto mode means no per-tool-call approval tapping.

Sessions are **auto-named after the prompt** (`podcast-feed-utf8`, not
`session-235855`), you can target **multiple machines** over SSH, and a single
Python file with zero dependencies runs the whole thing.

```
phone (PWA) ──▶ beam (127.0.0.1:8930) ──▶ tmux: claude --remote-control
                      │                            │
                      └──ssh──▶ other machines     ▼
                                            Claude mobile app
                                            (Remote Control)
```

## Why

The Claude mobile app is great at *steering* a session but can't *start* one
on your machine. Spawning is the missing half: beam is a tiny tailnet-private
web form that does exactly that, then gets out of the way and lets Anthropic's
own encrypted relay handle the conversation.

## Prerequisites

- An always-on **macOS or Linux** machine ("the host")
- **[Claude Code](https://claude.com/claude-code)** installed and logged in on
  the host (`claude` on PATH or installed via fnm)
- **tmux** (`brew install tmux` / `apt install tmux`)
- **Python 3.10+** (stdlib only, no pip installs)
- A **private network path** from your phone to the host. Recommended:
  **[Tailscale](https://tailscale.com)** (free for personal use) — but any
  reverse proxy or SSH tunnel works. **Do not expose beam to the open
  internet.**
- The **Claude mobile app** with Remote Control (this is how you steer the
  sessions beam starts)

## Quick start (host only, no phone yet)

```bash
git clone https://github.com/Aragorn2046/beam.git
cd beam
python3 server.py
# in another shell:
curl -s -X POST http://127.0.0.1:8930/api/spawn \
  -H 'Content-Type: application/json' \
  -d '{"prompt": "Look around this repo and summarize it."}'
```

Open the Claude mobile app → the session appears under **Remote Control**.
That's the whole loop. Everything below is about reaching beam from your
phone and running it as a service.

## Reaching beam from your phone

beam binds `127.0.0.1` only and trusts direct localhost calls. Remote callers
arrive through a reverse proxy that sets `X-Real-IP`, and must pass **one** of
two checks:

### Option A — shared token (simplest)

```bash
export BEAM_TOKEN="$(openssl rand -hex 24)"
python3 server.py
```

Put any reverse proxy in front (Caddy, nginx, Tailscale `serve`) and have your
phone send the token (`Authorization: Bearer <token>` or `X-Beam-Token`).
With Tailscale the easiest proxy is:

```bash
tailscale serve --bg --set-path / http://127.0.0.1:8930
```

> Note: `tailscale serve` doesn't add custom headers, so with plain serve use
> Option B (identity whitelist) instead — serve sets `X-Forwarded-For`, and
> any tailnet device reaching the page still needs to pass auth.

### Option B — Tailscale identity whitelist (no token to manage)

If your proxy runs on the host and sets `X-Real-IP` to the caller's Tailscale
IP (Caddy: `header_up X-Real-IP {remote_host}`), beam verifies the caller with
`tailscale whois` against a whitelist:

```bash
mkdir -p ~/.beam
cp examples/whitelist.example.json ~/.beam/whitelist.json
# put your tailnet login (you@example.com) and/or device stable IDs in it
```

Caddyfile sketch (tailnet-only + identity check):

```caddy
beam.your-tailnet-host.ts.net {
    reverse_proxy 127.0.0.1:8930 {
        header_up X-Real-IP {remote_host}
    }
}
```

Both options can be enabled at once; either passing grants access.

### Install as a PWA

Open the beam URL on your phone → **Add to Home Screen** (the page also offers
an install button on Android/Chrome). You get a standalone app with no browser
chrome.

## Run as a service

### macOS (launchd)

```bash
cp examples/com.beam.plist ~/Library/LaunchAgents/com.beam.plist
# edit the paths + env vars inside, then:
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.beam.plist
```

### Linux (systemd user unit)

```bash
mkdir -p ~/.config/systemd/user
cp examples/beam.service ~/.config/systemd/user/beam.service
# edit paths + env vars, then:
systemctl --user enable --now beam
```

## Multi-machine spawning

beam can start sessions on other machines over key-based SSH (e.g. your
desktop, also on the tailnet). Claude Code must be installed and logged in on
each target.

```bash
cp examples/machines.example.json ~/.beam/machines.json   # then edit
```

```json
{
  "desktop": {
    "ssh_host": "desktop",
    "allowed_cwds": ["/home/you/workspace", "/home/you/projects"],
    "default_cwd": "/home/you/workspace",
    "claude_glob": "$HOME/.local/share/fnm/node-versions/*/installation/bin/claude"
  }
}
```

`ssh_host` is resolved through your `~/.ssh/config` (use key auth; beam runs
SSH with `BatchMode=yes` so it never prompts). The UI grows a machine
selector automatically. The prompt is passed to the remote shell
base64-encoded, so no user text is ever parsed as shell.

## Auto-naming

With no name given, beam derives one from the first prompt with a built-in
stopword heuristic. For nicer names, point `BEAM_NAMER_CMD` at any command
that reads the prompt on stdin and prints a short name — e.g. a fast/cheap
LLM CLI:

```bash
export BEAM_NAMER_CMD='llm -m gemini-2.5-flash-lite "Reply with ONLY a lowercase kebab-case slug of 2-4 words naming the core topic of the task on stdin."'
```

Naming never blocks a spawn for more than 8 seconds and falls back to the
heuristic on any failure.

## "Process all" button (optional)

If you keep a task inbox (a TODO file, a notes inbox, a ticket queue), set:

```bash
export BEAM_PROCESS_ALL_PROMPT='Read ~/notes/inbox.md. Cluster the open items
into topics. Handle small items directly. For each substantial topic, spawn a
dedicated session via: curl -s -X POST http://127.0.0.1:8930/api/spawn -H
"Content-Type: application/json" -d "{\"prompt\": \"<self-contained task
brief>\"}". Mark items done in the file as you go.'
```

The UI shows a **⚡ Process all** button that spawns a fixed `process-all`
session with this prompt. Because the processing session can itself call
beam's API, you get a two-layer pattern: one triage session that fans
substantial topics out into their own steerable sessions — each visible in
your Claude app, each independently steerable from your phone.

## API

| Endpoint | Body | Effect |
|---|---|---|
| `POST /api/spawn` | `{name?, prompt?, cwd?, machine?}` | start a session (auto-named if `name` omitted) |
| `POST /api/spawn` | `{process_all: true}` | start the configured process-all session |
| `POST /api/kill` | `{name, machine?}` | kill a session |
| `GET /api/sessions` | — | list active sessions (all machines) |
| `GET /api/config` | — | machines + UI feature flags |
| `GET /health` | — | liveness |

## Configuration reference

All optional, via environment variables:

| Var | Default | Meaning |
|---|---|---|
| `BEAM_PORT` | `8930` | listen port (loopback only) |
| `BEAM_TOKEN` | — | shared secret for proxied callers |
| `BEAM_WHITELIST` | `~/.beam/whitelist.json` | Tailscale identity whitelist |
| `BEAM_ALLOWED_ROOTS` | `~/workspace:~/projects` | dirs sessions may start in |
| `BEAM_DEFAULT_CWD` | first allowed root | default session directory |
| `BEAM_MACHINES_FILE` | `~/.beam/machines.json` | remote spawn targets |
| `BEAM_CLAUDE_MODEL` | — | `--model` flag (default: your Claude default) |
| `BEAM_NAMER_CMD` | — | external session-namer command |
| `BEAM_PROCESS_ALL_PROMPT` | — | enables the Process-all button |
| `BEAM_MAX_ACTIVE` | `8` | max concurrent sessions per machine |
| `BEAM_SPAWN_MAX` | `12` | max spawns per 10 minutes |

## Security model

- Binds `127.0.0.1` **only**; never exposes a public port itself.
- Spawned sessions run with `--permission-mode auto` — that is the point
  (no approval tapping), and also the risk. Anyone who can reach beam can run
  an autonomous coding agent on your machine. Keep it tailnet-/VPN-private.
- Prompts are passed after `--` so flag-shaped prompts can't inject claude
  options; remote prompts travel base64-encoded so the remote shell never
  parses user text.
- Session directories are restricted to `BEAM_ALLOWED_ROOTS` (and per-machine
  `allowed_cwds`).
- Static PWA assets (`/static/*`) are served unauthenticated (they contain no
  secrets and must load before the service worker can establish identity);
  all data endpoints are gated.
- Active-session caps and a spawn rate limit bound the blast radius of a
  misbehaving client.

## License

MIT
