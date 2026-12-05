"""Long-lived per-session client. Stdout = notifications to Claude."""

from __future__ import annotations

# Bootstrap: re-exec under the project's isolated venv if it exists,
# so we use isolated deps (websockets, psutil) rather than the user's
# system/user-level Python. Tests opt out via INTER_SESSION_NO_REEXEC=1.
import os
import sys
from pathlib import Path
_VENV = Path.home() / ".claude" / "data" / "inter-session" / "venv"
_VENV_PY = _VENV / "bin" / "python"
if (not os.environ.get("INTER_SESSION_NO_REEXEC")
        and _VENV_PY.is_file()
        and Path(sys.prefix).resolve() != _VENV.resolve()):
    os.execv(str(_VENV_PY), [str(_VENV_PY), *sys.argv])

import argparse
import asyncio
import atexit
import errno
import fcntl
import json
import logging
import random
import secrets
import signal
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

import websockets

# Allow running as a script.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin import shared, spawn

log = logging.getLogger("inter-session.client")

# "No reconcile rename in flight". A real token may be None (explicit/cwd
# name, no persisted file), so the sentinel must be a distinct object.
_NO_INFLIGHT = object()


def _print_line(line: str) -> None:
    """Emit a single notification line to stdout, flushed."""
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def _format_msg(msg: dict) -> str:
    sanitized = shared.sanitize_for_stdout(msg.get("text", ""))
    truncated, was_truncated, full_len = shared.truncate_for_stdout(sanitized)
    from_name = msg.get("from_name") or msg.get("from", "?")[:8]
    from_label = shared.sanitize_label_for_display(msg.get("from_label", ""))
    msg_id = msg.get("msg_id", "")
    label_part = f' "{from_label}"' if from_label else ""
    if was_truncated:
        prefix = f'[inter-session msg={msg_id} from="{from_name}"{label_part} truncated={full_len}]'
    else:
        prefix = f'[inter-session msg={msg_id} from="{from_name}"{label_part}]'
    return f"{prefix} {truncated}"


def _format_truncation_pointer(msg_id: str, full_len: int) -> str:
    log_path = shared.messages_log_path()
    return f"[inter-session msg={msg_id} cont] full text {full_len} bytes at {log_path}"


def _write_session_state(ppid: int, state: dict) -> None:
    """Atomic write: create a sibling tempfile, fchmod 0600, fsync, then
    os.replace. This prevents helpers from observing a partially-written
    state file (the previous direct `write_text` was non-atomic).
    """
    import tempfile
    shared.secure_dir(shared.clients_dir())
    path = shared.client_session_path(ppid)
    parent = path.parent
    fd, tmp_path = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(parent),
    )
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, (json.dumps(state) + "\n").encode("utf-8"))
        os.fsync(fd)
        os.close(fd)
        os.replace(tmp_path, str(path))
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _delete_session_state(ppid: int) -> None:
    """Best-effort cleanup of `.session` on graceful exit. SIGKILL bypasses
    atexit; helpers handle that case via the `unknown_peer` path.

    Note: the `.lock` file is intentionally NOT unlinked. flock is fd-scoped
    and the kernel releases it when the process dies; the file can stay on
    disk indefinitely. Unlinking it would create a TOCTOU window where a
    new client's flock applies to a different inode than another concurrent
    actor's flock attempt — which can lead to two clients both holding "the
    lock" on different inodes for the same path.
    """
    try:
        shared.client_session_path(ppid).unlink()
    except OSError:
        pass


def _resolve_ppid() -> int:
    """Resolve the state-file key (also the dedup-lock key) for this listener.

    Delegates to shared.resolve_listener_key, which prefers the CC main process
    pid in real Claude Code so helper CLIs (run from a *different* Bash
    subshell than the monitor) can find the same key.
    """
    return shared.resolve_listener_key()


def _acquire_ppid_lock(ppid: int) -> Optional[int]:
    """Return an open fd holding an exclusive lock for this ppid, or None if already held."""
    shared.secure_dir(shared.clients_dir())
    lock_path = shared.client_lock_path(ppid)
    fd = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError as e:
        os.close(fd)
        if e.errno in (errno.EAGAIN, errno.EACCES):
            return None
        raise


def _read_existing_session_state(ppid: int) -> Optional[dict]:
    """Read the existing listener's session-state file. Used when our
    flock acquire fails so the caller can embed the existing
    connection's identity (name, listener_pid, session_id) in the
    'already running' error message — saves a follow-up `list.py --self`
    round-trip in the skill's connect flow."""
    try:
        path = shared.client_session_path(ppid)
        if not path.exists():
            return None
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def resolve_request(explicit: str, cc_session_id: str, cwd: str = "") -> tuple[str, str, tuple | None]:
    """(base name, source, request token) for this listener. Precedence:
      name persisted for this CC session  >  explicit --name  >  cwd basename.
    An explicit --name only seeds the persisted file when nothing is
    persisted yet (main()); afterwards the file is authoritative, so an
    in-place rename by connect.py is not undone by the --name the process
    (or a re-armed fallback monitor) started with.
    source is 'persisted' | 'explicit' | 'cwd' | '' (no name derivable).
    token identifies the persisted *request* (None for explicit/cwd)."""
    if cc_session_id:
        persisted, token = shared.read_persisted_name_with_token(cc_session_id)
        if persisted:
            return persisted, "persisted", token
    if explicit:
        return explicit, "explicit", None
    auto = shared.auto_name_from_cwd(cwd)
    return (auto, "cwd", None) if auto else ("", "", None)


def resolve_startup_name(explicit: str, cc_session_id: str, cwd: str = "") -> tuple[str, str]:
    name, source, _ = resolve_request(explicit, cc_session_id, cwd)
    return name, source


class Client:
    def __init__(
        self,
        port: int = shared.DEFAULT_PORT,
        host: str = "127.0.0.1",
        name: str = "",
        label: str = "",
        idle_shutdown_minutes: float = 10,
        ppid: Optional[int] = None,
        verbose: bool = False,
        max_collision_retries: int = 3,
        cc_session_id: str = "",
    ):
        self.port = port
        self.host = host
        # `name` is the explicit --name (may be ''); the name actually used
        # for each connect is resolved in _next_name() so an in-place rename
        # (connect.py rewrites the persisted name) survives a reconnect.
        self.explicit_name = name
        self.cc_session_id = cc_session_id
        self.name = name
        self._retry_name: Optional[str] = None
        # Name the server accepted (may carry a collision suffix) and the
        # persisted *request* token it answers. While no new request has
        # been persisted, reconnects and reconcile ticks keep the accepted
        # alias — so two same-based sessions can't swap `alpha`/`alpha-2`
        # after a server restart — and a request the server rejected is
        # not retried until a new one is written (same string or not).
        self._accepted = ""
        self._acked_token: object = None
        self._hello_token: object = None
        self._inflight_token: object = _NO_INFLIGHT
        self.label = label
        self.idle_shutdown_minutes = idle_shutdown_minutes
        self.ppid = ppid if ppid is not None else _resolve_ppid()
        self.verbose = verbose
        self.session_id = str(uuid.uuid4())
        self.nonce = secrets.token_urlsafe(16)
        self._stop = asyncio.Event()
        self._lock_fd: Optional[int] = None
        self._max_collision_retries = max_collision_retries
        self._collision_retries = 0
        self._connect_task: Optional[asyncio.Task] = None

    def _want(self) -> tuple[str, object]:
        """(name to hold, request token). The accepted alias while the
        acknowledged request is still the current one; otherwise the base
        name of the new request."""
        base, _, token = resolve_request(self.explicit_name, self.cc_session_id, os.getcwd())
        if self._accepted and token == self._acked_token:
            return self._accepted, token
        return base, token

    def _next_name(self) -> str:
        """Name to present in the next hello. A pending collision retry
        wins once (its request token is the one resolved before)."""
        if self._retry_name:
            name, self._retry_name = self._retry_name, None
            return name
        name, self._hello_token = self._want()
        return name

    def _accept_name(self, name: str, token: object) -> None:
        self.name = name
        self._accepted = name
        self._acked_token = token

    def _reconcile_request(self) -> Optional[str]:
        """Name to send as a `rename` on this keepalive tick, or None.
        At most one reconcile is outstanding: a reply must be matched to
        the request it answers, so a second request waits for the first
        reply (or the disconnect, which clears it). A not-yet-acknowledged
        request is sent even when it names what we already hold — local
        equality says nothing about the registry (connect.py may have died
        between persisting and its RPC)."""
        if self._inflight_token is not _NO_INFLIGHT:
            return None
        want, token = self._want()
        if want and (token != self._acked_token or want != self.name):
            self._inflight_token = token
            return want
        return None

    def _state(self, token: str) -> dict:
        return {
            "session_id": self.session_id,
            "name": self.name,
            "label": self.label,
            "token": token,
            "nonce": self.nonce,
            "listener_pid": os.getpid(),
            "host": self.host,
            "port": self.port,
            "created_at": datetime.now(tz=timezone.utc).isoformat(),
        }

    def stop(self) -> None:
        self._stop.set()
        t = self._connect_task
        if t is not None and not t.done():
            t.cancel()

    async def run(self) -> int:
        # Per-CC-session dedup lock (skill mode). Plugin mode uses monitor name dedup.
        self._lock_fd = _acquire_ppid_lock(self.ppid)
        if self._lock_fd is None:
            info = _read_existing_session_state(self.ppid)
            if info:
                _print_line(
                    "[inter-session] another monitor for this session is already running "
                    f"— name={info.get('name', '')!r}, "
                    f"listener_pid={info.get('listener_pid', '')}, "
                    f"session_id={info.get('session_id', '')}; exiting"
                )
            else:
                _print_line("[inter-session] another monitor for this session is already running — exiting")
            return 0

        # Best-effort: delete state file on graceful exit so helpers don't
        # see a stale entry pointing at our dead session_id.
        atexit.register(_delete_session_state, self.ppid)

        try:
            backoff = shared.RECONNECT_BACKOFF_MIN_S
            while not self._stop.is_set():
                spawn.ensure_server_running(self.port, self.host, self.idle_shutdown_minutes)
                self._connect_task = asyncio.create_task(self._connect_and_serve())
                try:
                    await self._connect_task
                    backoff = shared.RECONNECT_BACKOFF_MIN_S  # successful disconnect; reset
                except asyncio.CancelledError:
                    # stop() cancels the active connect task to break out of
                    # blocking recv loops on SIGTERM/SIGINT.
                    pass
                except (ConnectionRefusedError, OSError) as e:
                    if self.verbose:
                        log.info("connect failed: %s", e)
                except websockets.InvalidHandshake as e:
                    _print_line(f"[inter-session] connected to a non-inter-session service on port {self.port}: {e}")
                    return 1
                except websockets.ConnectionClosed:
                    pass
                finally:
                    self._connect_task = None
                if self._stop.is_set():
                    break
                jitter = backoff * shared.RECONNECT_JITTER_FRAC
                delay = backoff + random.uniform(-jitter, jitter)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, shared.RECONNECT_BACKOFF_MAX_S)
            return 0
        finally:
            if self._lock_fd is not None:
                try:
                    os.close(self._lock_fd)
                except OSError:
                    pass

    async def _connect_and_serve(self) -> None:
        # Defense-in-depth against port squatting: refuse to send the bearer
        # token to a process that doesn't claim to be our server.
        if not shared.verify_server_identity(self.host, self.port):
            _print_line(
                "[inter-session] server identity check failed "
                f"(port {self.port} is held by something that isn't bin/server.py); "
                "refusing to connect"
            )
            self._stop.set()
            return
        token = shared.ensure_token(shared.token_path())
        self.name = self._next_name()
        async with websockets.connect(
            f"ws://{self.host}:{self.port}/",
            max_size=shared.WS_FRAME_CAP,
        ) as ws:
            await ws.send(json.dumps({
                "op": "hello",
                "session_id": self.session_id,
                "name": self.name,
                "label": self.label,
                "cwd": os.getcwd(),
                "pid": os.getpid(),
                "role": shared.Role.AGENT.value,
                "token": token,
                "nonce": self.nonce,
            }))
            welcome_raw = await ws.recv()
            welcome = json.loads(welcome_raw)
            if welcome.get("op") == "error":
                code = welcome.get("code", "")
                if code == shared.ErrorCode.NAME_TAKEN:
                    candidates = welcome.get("candidates", [])
                    if (candidates and
                            self._collision_retries < self._max_collision_retries):
                        # Auto-retry with server's first suggestion. Common case:
                        # two CC sessions start in the same cwd, propose the same
                        # name, second retries to <name>-2 transparently.
                        new_name = candidates[0]
                        old_name = self.name
                        self.name = new_name
                        self._retry_name = new_name
                        self._collision_retries += 1
                        _print_line(
                            f"[inter-session] name {old_name!r} taken; "
                            f"using {new_name!r}"
                        )
                        return  # main loop will reconnect with self.name = new_name
                    # Out of retries — surface and stop. Caller picks a new name.
                    _print_line(
                        f"[inter-session] name {self.name!r} taken after "
                        f"{self._collision_retries} retries; "
                        f"run /inter-session connect <other-name>"
                    )
                    self._stop.set()
                    return
                _print_line(f"[inter-session] hello rejected: {code} {welcome.get('message', '')}")
                self._stop.set()
                return
            if welcome.get("op") != "welcome":
                _print_line(f"[inter-session] unexpected hello response: {welcome}")
                return
            self._collision_retries = 0
            self._accept_name(self.name, self._hello_token)
            _write_session_state(self.ppid, self._state(token))

            ping_task = asyncio.create_task(self._ping_loop(ws))
            try:
                async for raw in ws:
                    try:
                        payload = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    op = payload.get("op")
                    if op == "msg":
                        line = _format_msg(payload)
                        _print_line(line)
                        sanitized = shared.sanitize_for_stdout(payload.get("text", ""))
                        truncated, was_truncated, full_len = shared.truncate_for_stdout(sanitized)
                        if was_truncated:
                            _print_line(_format_truncation_pointer(payload.get("msg_id", ""), full_len))
                    elif op == "renamed" and payload.get("session_id") in (None, self.session_id):
                        # Reply to our own reconcile rename (see _ping_loop):
                        # this listener is the single writer of its .session.
                        new = payload.get("name", "")
                        if new and self._inflight_token is not _NO_INFLIGHT:
                            old = self.name
                            self._accept_name(new, self._inflight_token)
                            self._inflight_token = _NO_INFLIGHT
                            if new != old:
                                _write_session_state(self.ppid, self._state(token))
                                _print_line(f"[inter-session] renamed {old!r} -> {new!r}")
                    elif (op == "error" and payload.get("code") == shared.ErrorCode.NAME_TAKEN
                          and self._inflight_token is not _NO_INFLIGHT):
                        # Acknowledge the rejected request so it isn't retried
                        # every tick; a new persisted request (even for the
                        # same string) is a new token and will be tried.
                        self._acked_token = self._inflight_token
                        self._inflight_token = _NO_INFLIGHT
                        _print_line(
                            f"[inter-session] rename rejected: name_taken "
                            f"(run /inter-session connect <other-name>)"
                        )
                    elif op in ("peer_joined", "peer_left", "renamed"):
                        if self.verbose:
                            _print_line(f"[inter-session] {op}: {payload}")
                    elif op == "pong":
                        pass
                    else:
                        if self.verbose:
                            _print_line(f"[inter-session] {op}: {payload}")
            finally:
                ping_task.cancel()
                self._inflight_token = _NO_INFLIGHT   # reply can't arrive now

    async def _ping_loop(self, ws) -> None:
        """Keepalive, plus name reconciliation: connect.py changes the
        persisted name (and renames us on the server); we re-resolve here
        and ask the server for the name we want. A same-name rename is a
        no-op server-side, so this is idempotent and self-healing."""
        while not self._stop.is_set():
            try:
                await asyncio.sleep(shared.PING_INTERVAL_S)
                await ws.send(json.dumps({"op": "ping"}))
                want = self._reconcile_request()
                if want:
                    await ws.send(json.dumps({"op": "rename", "name": want}))
            except (websockets.ConnectionClosed, asyncio.CancelledError):
                return


def _env_int(*keys, default: int) -> int:
    for k in keys:
        v = os.environ.get(k)
        if v:
            try:
                return int(v)
            except ValueError:
                continue
    return default


def _env_float(*keys, default: float) -> float:
    for k in keys:
        v = os.environ.get(k)
        if v:
            try:
                return float(v)
            except ValueError:
                continue
    return default


def main() -> int:
    # Resolution order for port / idle-shutdown:
    #   1. CLI arg (explicit override)
    #   2. CLAUDE_PLUGIN_OPTION_<KEY>  (set by CC when installed via /plugin install + userConfig)
    #   3. INTER_SESSION_<KEY>         (manual env override)
    #   4. Hard-coded default
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.environ.get("INTER_SESSION_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=_env_int(
        "CLAUDE_PLUGIN_OPTION_PORT", "INTER_SESSION_PORT", default=shared.DEFAULT_PORT,
    ))
    parser.add_argument("--name", default=os.environ.get("INTER_SESSION_NAME", ""))
    parser.add_argument("--label", default=os.environ.get("INTER_SESSION_LABEL", ""))
    parser.add_argument("--idle-shutdown-minutes", type=float, default=_env_float(
        "CLAUDE_PLUGIN_OPTION_IDLE_SHUTDOWN_MINUTES", "INTER_SESSION_IDLE_MINUTES",
        default=10,
    ))
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        stream=sys.stderr)

    if args.name and not shared.validate_name(args.name):
        _print_line(f"[inter-session] invalid name {args.name!r}")
        return 1
    if not shared.validate_label(args.label):
        _print_line(f"[inter-session] invalid label {args.label!r}")
        return 1

    # Plugin path: monitors.json passes no --name. Reuse the name persisted
    # for this Claude Code session (connect.py / an earlier --name wrote it);
    # first time in a session, derive one from the cwd basename so the
    # listener doesn't show as `(unnamed)`.
    cc_session_id = shared.resolve_cc_session_id()
    if args.name and cc_session_id and not shared.read_persisted_name(cc_session_id):
        # Seed only. A name persisted earlier (by connect.py) is the user's
        # latest intent; a re-armed fallback monitor must not undo it.
        try:
            shared.write_persisted_name(cc_session_id, args.name)
        except (OSError, ValueError):
            pass
    final_name, source = resolve_startup_name(args.name, cc_session_id, os.getcwd())
    if source == "persisted" and final_name != args.name:
        _print_line(
            f"[inter-session] no --name given; using {final_name!r}, the name "
            f"persisted for this Claude Code session"
        )
    elif source == "cwd":
        _print_line(
            f"[inter-session] no --name given; auto-named {final_name!r} from cwd "
            f"(set a fixed name with /inter-session connect <name>)"
        )

    client = Client(
        host=args.host, port=args.port, name=args.name, label=args.label,
        idle_shutdown_minutes=args.idle_shutdown_minutes,
        verbose=args.verbose, cc_session_id=cc_session_id,
    )

    loop = asyncio.new_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, client.stop)
        except NotImplementedError:
            pass
    try:
        return loop.run_until_complete(client.run())
    except ImportError as e:
        _print_line(f"[inter-session] dependencies missing — run /inter-session install-deps ({e})")
        return 0
    finally:
        loop.close()


if __name__ == "__main__":
    try:
        import websockets  # noqa: F401
    except ImportError:
        _print_line("[inter-session] dependencies missing — run /inter-session install-deps")
        sys.exit(0)
    sys.exit(main())
