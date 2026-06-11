"""beam — spawn Claude Code Remote Control sessions on your machine from your phone.

One-tap remote session start: open the (private) beam page on your phone,
type an optional first prompt, hit "Beam up a session". beam launches
`claude --remote-control <name> --permission-mode auto` inside a detached
tmux session on the host; the session then appears in the official Claude
mobile app under **Remote Control**, where you continue interactively.

The server binds 127.0.0.1 only. Remote access is expected to come through a
reverse proxy that sets X-Real-IP (see README for the Tailscale + Caddy
recipe) or an SSH tunnel. Auth: localhost is trusted; proxied callers need
either a shared token (BEAM_TOKEN) or a Tailscale identity whitelist.

Configuration (env vars, all optional):
  BEAM_PORT              listen port (default 8930)
  BEAM_TOKEN             shared secret; proxied callers must send it as
                         "Authorization: Bearer <token>" or "X-Beam-Token"
  BEAM_WHITELIST         path to a Tailscale identity whitelist JSON
                         (see examples/whitelist.example.json)
  BEAM_ALLOWED_ROOTS     colon-separated dirs sessions may start in
                         (default: ~/workspace:~/projects)
  BEAM_DEFAULT_CWD       default session directory (default: first root)
  BEAM_MACHINES_FILE     path to remote-machines JSON for cross-machine
                         spawning over SSH (see examples/machines.example.json)
  BEAM_CLAUDE_MODEL      model flag passed to claude (default: none = your
                         configured default model)
  BEAM_NAMER_CMD         shell command that reads the first prompt on stdin
                         and prints a short kebab-case session name (e.g. a
                         fast/cheap LLM CLI). Unset = built-in heuristic.
  BEAM_PROCESS_ALL_PROMPT  if set, the UI shows a "Process all" button that
                         spawns a fixed session named "process-all" with this
                         prompt (e.g. point it at your own inbox workflow)
  BEAM_MAX_ACTIVE        max concurrent beam sessions per machine (default 8)
  BEAM_SPAWN_MAX         max spawns per 10 minutes (default 12)
"""
import base64
import glob
import json
import os
import re
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = Path.home()
APP_DIR = Path(__file__).resolve().parent
PORT = int(os.environ.get("BEAM_PORT", "8930"))
TOKEN = os.environ.get("BEAM_TOKEN", "").strip()
WHITELIST_FILE = Path(os.environ.get("BEAM_WHITELIST",
                                     str(HOME / ".beam" / "whitelist.json")))
MACHINES_FILE = Path(os.environ.get("BEAM_MACHINES_FILE",
                                    str(HOME / ".beam" / "machines.json")))

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
PROMPT_MAX = 4000
SESSION_PREFIX = "rc-"
SPAWN_WINDOW = 600.0
SPAWN_MAX = int(os.environ.get("BEAM_SPAWN_MAX", "12"))
MAX_ACTIVE = int(os.environ.get("BEAM_MAX_ACTIVE", "8"))
CLAUDE_MODEL = os.environ.get("BEAM_CLAUDE_MODEL", "").strip()
NAMER_CMD = os.environ.get("BEAM_NAMER_CMD", "").strip()
PROCESS_ALL_PROMPT = os.environ.get("BEAM_PROCESS_ALL_PROMPT", "").strip()

_roots_env = os.environ.get("BEAM_ALLOWED_ROOTS",
                            "~/workspace:~/projects")
ALLOWED_ROOTS = [Path(p).expanduser() for p in _roots_env.split(":") if p.strip()]
DEFAULT_CWD = Path(os.environ.get("BEAM_DEFAULT_CWD",
                                  str(ALLOWED_ROOTS[0]))).expanduser()

SSH_OPTS = ["-o", "ConnectTimeout=6", "-o", "BatchMode=yes"]


def _which(*cands: str) -> str:
    for c in cands:
        if os.path.exists(c):
            return c
    found = shutil.which(cands[-1].rsplit("/", 1)[-1])
    return found or cands[-1]


TMUX = _which("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux", "/usr/bin/tmux")
SSH_BIN = _which("/usr/bin/ssh", "/usr/local/bin/ssh")
TAILSCALE_BIN = os.environ.get("TAILSCALE_BIN") or _which(
    "/usr/local/bin/tailscale", "/opt/homebrew/bin/tailscale",
    "/usr/bin/tailscale",
    "/Applications/Tailscale.app/Contents/MacOS/Tailscale")


def load_machines() -> dict:
    """Remote spawn targets. Keys are machine names; see examples/."""
    try:
        data = json.loads(MACHINES_FILE.read_text())
        return {k: v for k, v in data.items()
                if isinstance(v, dict) and v.get("ssh_host")}
    except Exception:
        return {}


REMOTE_MACHINES = load_machines()

_spawn_times: list[float] = []
_whois_cache: dict[str, tuple[float, dict | None]] = {}
WHOIS_TTL = 300.0
_lock = threading.Lock()


# ---------- auto-naming ----------

NAMER_TIMEOUT = 8.0
_STOPWORDS = frozenset(
    "a an the and or but for nor so yet to of in on at by with from into onto "
    "is are was were be been being do does did can could should would will "
    "i you he she it we they my your his her its our their this that these "
    "those there here what which who whom how when where why please make "
    "fix add new use using about need needs want wants help me my".split())

_namer_sem = threading.Semaphore(2)


def _slugify(text: str, max_words: int = 4, max_len: int = 26) -> str:
    words = [w for w in re.findall(r"[a-z0-9]+", text.lower())
             if w not in _STOPWORDS][:max_words]
    return "-".join(words)[:max_len].strip("-")


def derive_name(prompt: str) -> str:
    """Name a session after the core focus of its first prompt.
    Optional external namer command (BEAM_NAMER_CMD, prompt on stdin),
    heuristic fallback — never raises, never blocks past NAMER_TIMEOUT."""
    slug = ""
    use_cmd = (NAMER_CMD and len(prompt.strip()) >= 12
               and _namer_sem.acquire(blocking=False))
    if use_cmd:
        try:
            # shell=True is safe here: NAMER_CMD is operator-set config (like
            # GIT_EDITOR); the untrusted prompt goes via stdin, never argv.
            out = subprocess.run(NAMER_CMD, shell=True, input=prompt[:500],
                                 capture_output=True, text=True,
                                 timeout=NAMER_TIMEOUT)
            if out.returncode == 0 and out.stdout.strip():
                slug = _slugify(out.stdout.strip().splitlines()[-1])
        except Exception:
            slug = ""
        finally:
            _namer_sem.release()
    if len(slug) < 3:
        slug = _slugify(prompt)
    if len(slug) < 3:
        return "session-" + time.strftime("%H%M%S")
    return slug


def _at_capacity() -> bool:
    with _lock:
        now = time.time()
        recent = [t for t in _spawn_times if now - t < SPAWN_WINDOW]
        return len(recent) >= SPAWN_MAX or len(list_sessions()) >= MAX_ACTIVE


def find_claude() -> str:
    cands = sorted(glob.glob(str(
        HOME / ".local/share/fnm/node-versions/*/installation/bin/claude")))
    if cands:
        return cands[-1]
    for p in (HOME / ".local/bin/claude", Path("/usr/local/bin/claude"),
              Path("/opt/homebrew/bin/claude")):
        if p.exists():
            return str(p)
    found = shutil.which("claude")
    if found:
        return found
    raise RuntimeError("claude binary not found")


# ---------- auth ----------

def _load_whitelist() -> dict:
    try:
        return json.loads(WHITELIST_FILE.read_text())
    except Exception:
        return {"stable_ids": [], "login_names": []}


def _tailscale_whois(ip: str) -> dict | None:
    now = time.time()
    hit = _whois_cache.get(ip)
    if hit and hit[0] > now:
        return hit[1]
    identity: dict | None = None
    try:
        out = subprocess.run([TAILSCALE_BIN, "whois", "--json", ip],
                             capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            data = json.loads(out.stdout)
            node = data.get("Node", {}) or {}
            user = data.get("UserProfile", {}) or {}
            identity = {"login": user.get("LoginName", ""),
                        "stable_id": node.get("StableID", "")}
    except Exception:
        identity = None
    _whois_cache[ip] = (now + WHOIS_TTL, identity)
    return identity


def authorize(handler: BaseHTTPRequestHandler) -> bool:
    peer = handler.client_address[0]
    if peer not in ("127.0.0.1", "::1"):
        return False  # server binds loopback; anything else is misconfig
    real_ip = handler.headers.get("X-Real-IP", "").strip()
    if not real_ip or real_ip in ("127.0.0.1", "::1"):
        # direct local call (the host itself, or an SSH tunnel) — trusted
        return True
    # proxied caller: shared token, then Tailscale identity whitelist
    if TOKEN:
        auth = handler.headers.get("Authorization", "")
        sent = (auth[7:].strip() if auth.startswith("Bearer ")
                else handler.headers.get("X-Beam-Token", "").strip())
        if sent and sent == TOKEN:
            return True
    wl = _load_whitelist()
    if wl.get("login_names") or wl.get("stable_ids"):
        ident = _tailscale_whois(real_ip)
        if ident:
            if ident.get("login") and ident["login"] in wl.get("login_names", []):
                return True
            if ident.get("stable_id") and ident["stable_id"] in wl.get("stable_ids", []):
                return True
    return False


# ---------- local tmux session management ----------

def tmux(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([TMUX, *args], capture_output=True, text=True, timeout=10)


def list_sessions() -> list[dict]:
    out = tmux("list-sessions", "-F", "#{session_name}\t#{session_created}")
    sessions = []
    if out.returncode != 0:
        return sessions
    for line in out.stdout.splitlines():
        name, _, created = line.partition("\t")
        if not name.startswith(SESSION_PREFIX):
            continue
        tail = ""
        cap = tmux("capture-pane", "-t", name, "-p")
        if cap.returncode == 0:
            lines = [l.strip() for l in cap.stdout.splitlines() if l.strip()]
            if lines:
                tail = lines[-1][:160]
        sessions.append({
            "name": name[len(SESSION_PREFIX):],
            "created": int(created) if created.isdigit() else None,
            "tail": tail,
        })
    return sessions


# ---------- remote (SSH) session management ----------

_remote_list_cache: dict[str, tuple[float, list]] = {}
REMOTE_LIST_TTL = 15.0
_remote_list_flight: dict[str, threading.Lock] = {}


def _ssh(machine: str, script: str, timeout: float = 12) -> subprocess.CompletedProcess:
    host = REMOTE_MACHINES[machine]["ssh_host"]
    return subprocess.run([SSH_BIN, *SSH_OPTS, host, script],
                          capture_output=True, text=True, timeout=timeout)


def remote_list_sessions(machine: str, fresh: bool = False) -> list[dict]:
    now = time.time()
    hit = _remote_list_cache.get(machine)
    if hit and hit[0] > now and not fresh:
        return hit[1]
    flight = _remote_list_flight.setdefault(machine, threading.Lock())
    if not flight.acquire(blocking=False):
        return hit[1] if hit else []
    try:
        return _remote_list_uncached(machine, now)
    finally:
        flight.release()


def _remote_list_uncached(machine: str, now: float) -> list[dict]:
    script = (
        "for s in $(tmux list-sessions -F '#{session_name}' 2>/dev/null); do "
        "case \"$s\" in rc-*) "
        "c=$(tmux display-message -p -t \"$s\" '#{session_created}'); "
        "t=$(tmux capture-pane -t \"$s\" -p 2>/dev/null | grep -v '^[[:space:]]*$' | tail -1 | cut -c1-160); "
        "printf '%s\\t%s\\t%s\\n' \"$s\" \"$c\" \"$t\";; esac; done")
    sessions: list[dict] = []
    try:
        out = _ssh(machine, script)
    except Exception:
        out = None
    if out is None or out.returncode != 0:
        # never poison the cache with a false empty on SSH failure
        prev = _remote_list_cache.get(machine)
        if prev:
            _remote_list_cache[machine] = (now + 5.0, prev[1])
            return prev[1]
        _remote_list_cache[machine] = (now + 5.0, sessions)
        return sessions
    for line in out.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) < 2 or not parts[0].startswith(SESSION_PREFIX):
            continue
        sessions.append({
            "name": parts[0][len(SESSION_PREFIX):],
            "created": int(parts[1]) if parts[1].isdigit() else None,
            "tail": parts[2].strip() if len(parts) > 2 else "",
            "machine": machine,
        })
    _remote_list_cache[machine] = (now + REMOTE_LIST_TTL, sessions)
    return sessions


def remote_spawn(machine: str, name: str, prompt: str, cwd: str) -> tuple[int, dict]:
    cfg = REMOTE_MACHINES[machine]
    allowed = tuple(cfg.get("allowed_cwds") or ())
    rcwd = (cwd or cfg.get("default_cwd") or "").strip().rstrip("/")
    if not rcwd or not allowed:
        return 400, {"error": f"machine '{machine}' needs default_cwd + allowed_cwds configured"}
    # exact root or true subpath only, safe charset (rcwd lands in the script)
    if not re.match(r"^[A-Za-z0-9/_.\-]+$", rcwd) or ".." in rcwd:
        return 400, {"error": "invalid directory"}
    if not any(rcwd == p or rcwd.startswith(p + "/") for p in allowed):
        return 400, {"error": "directory must be under: " + ", ".join(allowed)}
    if not NAME_RE.match(name):
        return 400, {"error": "invalid name"}
    if len(prompt) > PROMPT_MAX:
        return 400, {"error": f"prompt too long (max {PROMPT_MAX} chars)"}
    session = SESSION_PREFIX + name
    if len(remote_list_sessions(machine)) >= MAX_ACTIVE:
        return 429, {"error": f"too many active sessions on {machine} (max {MAX_ACTIVE})"}
    with _lock:
        now = time.time()
        _spawn_times[:] = [t for t in _spawn_times if now - t < SPAWN_WINDOW]
        if len(_spawn_times) >= SPAWN_MAX:
            return 429, {"error": "rate limit: too many spawns, wait a few minutes"}
        _spawn_times.append(now)

    claude_glob = cfg.get("claude_glob",
                          "$HOME/.local/share/fnm/node-versions/*/installation/bin/claude")
    model_flag = f"--model {CLAUDE_MODEL} " if CLAUDE_MODEL else ""
    # prompt rides as base64 — the remote shell never parses user text
    b64 = base64.b64encode(prompt.strip().encode()).decode()
    prompt_clause = (f'P=$(printf %s {b64} | base64 -d); ' if prompt.strip() else 'P=""; ')
    # non-login SSH shell: version-manager node is off PATH and claude's
    # env-node shebang would die — derive the bin dir from the claude path
    script = (
        f'CB=$(ls {claude_glob} 2>/dev/null | tail -1); '
        f'[ -n "$CB" ] || CB=$(command -v claude); '
        f'[ -n "$CB" ] || {{ echo NOCLAUDE; exit 3; }}; '
        f'[ -d {rcwd} ] || {{ echo NOCWD; exit 4; }}; '
        f'tmux has-session -t ={session} 2>/dev/null && {{ echo EXISTS; exit 5; }}; '
        f'N=$(tmux list-sessions -F "#{{session_name}}" 2>/dev/null | grep "^rc-" | wc -l); '
        f'[ "$N" -lt {MAX_ACTIVE} ] || {{ echo FULL; exit 6; }}; '
        f'BD=$(dirname "$CB"); {prompt_clause}'
        f'if [ -n "$P" ]; then '
        f'tmux new-session -d -s {session} -c {rcwd} -x 220 -y 50 '
        f'env PATH="$BD:/usr/local/bin:/usr/bin:/bin" '
        f'"$CB" {model_flag}--permission-mode auto --remote-control {name} -- "$P"; else '
        f'tmux new-session -d -s {session} -c {rcwd} -x 220 -y 50 '
        f'env PATH="$BD:/usr/local/bin:/usr/bin:/bin" '
        f'"$CB" {model_flag}--permission-mode auto --remote-control {name}; fi '
        f'&& echo SPAWNED')
    try:
        out = _ssh(machine, script, timeout=20)
    except subprocess.TimeoutExpired:
        out = None
    marker = (out.stdout.strip().splitlines()[-1]
              if out is not None and out.stdout.strip() else "")
    if marker == "SPAWNED":
        _remote_list_cache.pop(machine, None)
        return 200, {"ok": True, "session": name, "machine": machine,
                     "hint": f"Open the Claude app → session '{name}' (on {machine}) appears under Remote Control."}
    # a failed spawn must not burn a rate token
    with _lock:
        if _spawn_times:
            _spawn_times.pop()
    if out is None:
        return 504, {"error": f"{machine} unreachable (ssh timeout)"}
    if marker == "EXISTS":
        return 409, {"error": f"session '{name}' already exists on {machine}"}
    if marker == "FULL":
        return 429, {"error": f"too many active sessions on {machine} (max {MAX_ACTIVE})"}
    if marker == "NOCLAUDE":
        return 500, {"error": f"claude binary not found on {machine}"}
    if marker == "NOCWD":
        return 400, {"error": f"directory does not exist on {machine}: {rcwd}"}
    return 502, {"error": f"{machine} spawn failed",
                 "detail": ((out.stderr or out.stdout) if out else "")[:300]}


def remote_kill(machine: str, name: str) -> tuple[int, dict]:
    if not NAME_RE.match(name):
        return 400, {"error": "invalid name"}
    session = SESSION_PREFIX + name
    try:
        out = _ssh(machine, f'tmux kill-session -t ={session} 2>&1')
    except Exception:
        return 504, {"error": f"{machine} unreachable"}
    if out.returncode != 0:
        return 404, {"error": f"no such session on {machine}"}
    return 200, {"ok": True}


# ---------- local spawn ----------

def spawn_session(name: str, prompt: str, cwd: str,
                  auto_named: bool = False) -> tuple[int, dict]:
    if not NAME_RE.match(name):
        return 400, {"error": "invalid name (lowercase slug, max 32 chars)"}
    if len(prompt) > PROMPT_MAX:
        return 400, {"error": f"prompt too long (max {PROMPT_MAX} chars)"}
    cwd_path = Path(cwd or DEFAULT_CWD).expanduser()
    try:
        cwd_real = cwd_path.resolve(strict=True)
    except OSError:
        return 400, {"error": f"directory does not exist: {cwd_path}"}
    if not cwd_real.is_dir():
        return 400, {"error": "not a directory"}
    if not any(cwd_real.is_relative_to(r.resolve()) for r in ALLOWED_ROOTS):
        return 400, {"error": "directory must be under: "
                     + ", ".join(str(r) for r in ALLOWED_ROOTS)}

    session = SESSION_PREFIX + name
    with _lock:
        if tmux("has-session", "-t", "=" + session).returncode == 0:
            if not auto_named:
                return 409, {"error": f"session '{name}' already exists"}
            name = name[:21] + "-" + time.strftime("%M%S")
            session = SESSION_PREFIX + name
            if tmux("has-session", "-t", "=" + session).returncode == 0:
                return 409, {"error": f"session '{name}' already exists"}
        if len(list_sessions()) >= MAX_ACTIVE:
            return 429, {"error": f"too many active sessions (max {MAX_ACTIVE}); kill one first"}
        now = time.time()
        _spawn_times[:] = [t for t in _spawn_times if now - t < SPAWN_WINDOW]
        if len(_spawn_times) >= SPAWN_MAX:
            return 429, {"error": "rate limit: too many spawns, wait a few minutes"}
        _spawn_times.append(now)

    claude_bin = find_claude()
    path = ":".join([str(Path(claude_bin).parent), str(HOME / ".local/bin"),
                     "/opt/homebrew/bin", "/usr/local/bin",
                     "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
    argv = [TMUX, "new-session", "-d", "-s", session, "-c", str(cwd_real),
            "-x", "220", "-y", "50",
            "env", "PATH=" + path, claude_bin]
    if CLAUDE_MODEL:
        argv += ["--model", CLAUDE_MODEL]
    argv += ["--permission-mode", "auto", "--remote-control", name]
    if prompt.strip():
        # '--' ends claude option parsing so a flag-shaped prompt
        # (--add-dir, --mcp-config, ...) can't inject options.
        argv.extend(["--", prompt.strip()])
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    if proc.returncode != 0:
        return 500, {"error": "tmux spawn failed", "detail": proc.stderr[:300]}
    return 200, {"ok": True, "session": name,
                 "hint": "Open the Claude app → session '%s' appears under Remote Control." % name}


def kill_session(name: str) -> tuple[int, dict]:
    if not NAME_RE.match(name):
        return 400, {"error": "invalid name"}
    session = SESSION_PREFIX + name
    if tmux("has-session", "-t", "=" + session).returncode != 0:
        return 404, {"error": "no such session"}
    out = tmux("kill-session", "-t", "=" + session)
    if out.returncode != 0:
        return 500, {"error": "kill failed", "detail": out.stderr[:300]}
    return 200, {"ok": True}


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    server_version = "beam/1.0"

    def _send(self, code: int, body: bytes, ctype: str = "application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj: dict):
        self._send(code, json.dumps(obj).encode())

    def _read_body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 65536:
                return None
            return json.loads(self.rfile.read(length))
        except Exception:
            return None

    def _serve_static(self) -> bool:
        rel = self.path[len("/static/"):].split("?")[0]
        if not rel or "/" in rel or ".." in rel:
            self._json(404, {"error": "not found"})
            return True
        fpath = (APP_DIR / "static" / rel)
        if not fpath.is_file():
            self._json(404, {"error": "not found"})
            return True
        ctypes = {
            ".png": "image/png", ".js": "application/javascript",
            ".webmanifest": "application/manifest+json", ".json": "application/json",
            ".svg": "image/svg+xml", ".css": "text/css",
        }
        ctype = ctypes.get(fpath.suffix, "application/octet-stream")
        self._send(200, fpath.read_bytes(), ctype)
        return True

    def do_GET(self):
        if self.path.startswith("/static/"):
            # Static shell assets are public (no secrets); needed before the
            # SW/manifest can establish identity. App data stays gated.
            if self._serve_static():
                return
        if not authorize(self):
            return self._json(403, {"error": "forbidden"})
        if self.path in ("/", "/index.html"):
            html = (APP_DIR / "index.html").read_bytes()
            return self._send(200, html, "text/html; charset=utf-8")
        if self.path == "/api/sessions":
            sessions = [dict(s, machine="local") for s in list_sessions()]
            for m in REMOTE_MACHINES:
                sessions.extend(remote_list_sessions(m))
            return self._json(200, {"sessions": sessions})
        if self.path == "/api/config":
            return self._json(200, {
                "machines": ["local", *REMOTE_MACHINES],
                "machine_cwds": {"local": str(DEFAULT_CWD), **{
                    m: REMOTE_MACHINES[m].get("default_cwd", "")
                    for m in REMOTE_MACHINES}},
                "process_all": bool(PROCESS_ALL_PROMPT),
            })
        if self.path == "/health":
            return self._json(200, {"ok": True})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        if not authorize(self):
            return self._json(403, {"error": "forbidden"})
        body = self._read_body()
        if body is None or not isinstance(body, dict):
            return self._json(400, {"error": "bad json"})
        if self.path == "/api/spawn":
            machine = str(body.get("machine") or "local").strip().lower()
            if machine not in ("local", *REMOTE_MACHINES):
                return self._json(400, {"error": f"unknown machine '{machine}'"})
            name = str(body.get("name") or "").strip()
            prompt = str(body.get("prompt") or "")
            if body.get("process_all"):
                if not PROCESS_ALL_PROMPT:
                    return self._json(400, {"error": "BEAM_PROCESS_ALL_PROMPT not configured"})
                name, prompt, machine = "process-all", PROCESS_ALL_PROMPT, "local"
            auto_named = False
            if not name:
                if (prompt.strip() and len(prompt) <= PROMPT_MAX
                        and (machine != "local" or not _at_capacity())):
                    name = derive_name(prompt)
                    auto_named = True
                else:
                    name = "session-" + time.strftime("%H%M%S")
            if machine == "local":
                code, obj = spawn_session(name, prompt,
                                          str(body.get("cwd") or ""),
                                          auto_named=auto_named)
            else:
                if auto_named and any(
                        s["name"] == name for s in remote_list_sessions(machine)):
                    name = name[:21] + "-" + time.strftime("%M%S")
                code, obj = remote_spawn(machine, name, prompt,
                                         str(body.get("cwd") or ""))
            return self._json(code, obj)
        if self.path == "/api/kill":
            machine = str(body.get("machine") or "local").strip().lower()
            if machine != "local":
                if machine not in REMOTE_MACHINES:
                    return self._json(400, {"error": f"unknown machine '{machine}'"})
                code, obj = remote_kill(machine, str(body.get("name") or "").strip())
                _remote_list_cache.pop(machine, None)
                return self._json(code, obj)
            code, obj = kill_session(str(body.get("name") or "").strip())
            return self._json(code, obj)
        return self._json(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"beam listening on 127.0.0.1:{PORT}")
    srv.serve_forever()
