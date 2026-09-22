"""Name this Claude Code session's listener on the bus — in place. role=control.

Plugin mode: CC arms `client.py` as a session-long plugin monitor with no
--name. This CLI is how the skill gives that monitor the name the user
wants: it persists the name for this CC session (so the monitor uses it on
start, on reconnect, and after /reload-plugins), waits briefly for a
monitor that is still arming, and renames a running listener through the
server's `rename` op without restarting anything. The listener itself is
the only writer of its `.session` file: it reconciles against the
persisted name on its keepalive tick, so registry, persisted name and
status file converge even if this CLI dies half-way.

Without --name it reuses the name remembered for this CC session, else
the running listener's current name, so a bare `connect` never renames.

Exit codes: 0 connected/renamed · 1 rename rejected (e.g. name_taken) ·
2 usage / invalid name / nothing to reuse · 3 name saved but no listener
is running.
"""

from __future__ import annotations

# Bootstrap: re-exec under the project's isolated venv if it exists.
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
import json
import time
import uuid

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import websockets

from bin import shared, discover

EXIT_OK = 0
EXIT_REJECTED = 1
EXIT_USAGE = 2
EXIT_NO_LISTENER = 3
POLL_S = 0.25


def _live_listener():
    """(state, path) of this CC session's listener if its process is alive."""
    state, path = discover.find_listener_state_with_path()
    if state is None:
        return None, None
    try:
        pid = int(state.get("listener_pid", 0) or 0)
    except (TypeError, ValueError):
        pid = 0
    if not shared.safe_pid_alive(pid):
        return None, None
    return state, path


def _rollback(cc_session_id: str, held: str, prev: str) -> None:
    """Undo the persist-first write after a rejected rename, so the
    rejected name can't take effect on a later reconnect. Re-persist the
    name the listener holds right now (`held` = the registry name from the
    control welcome — possibly a collision alias like alpha-2; never the
    `.session` cache, which may still show a name an earlier rename
    replaced), not the previous base: a fresh request for the base would
    be a claim on a name another session may hold, and could swap the two
    after a server restart."""
    try:
        if shared.validate_name(held):
            shared.write_persisted_name(cc_session_id, held)
        elif prev:
            shared.write_persisted_name(cc_session_id, prev)
        else:
            shared.persisted_name_path(cc_session_id).unlink()
    except (OSError, ValueError):
        pass


def _persist(cc_session_id: str, name: str) -> None:
    try:
        shared.write_persisted_name(cc_session_id, name)
    except OSError as e:
        print(f"warning: could not persist name: {e}", file=sys.stderr)


async def _rename(state: dict, new_name: str) -> tuple[bool, str, str]:
    """(ok, error, current): `current` is the listener's registry name from
    the control welcome — authoritative, unlike the `.session` cache, which
    lags until the listener's next reconcile tick. With an empty new_name
    no rename is sent (bare connect: just learn the current name)."""
    host = state.get("host", "127.0.0.1")
    port = state.get("port", shared.DEFAULT_PORT)
    if not shared.verify_server_identity(host, port):
        return False, f"server identity check failed ({host}:{port} not held by bin/server.py)", ""
    try:
        ws = await websockets.connect(f"ws://{host}:{port}/", max_size=shared.WS_FRAME_CAP)
    except OSError as e:
        return False, f"connect failed: {e}", ""
    try:
        await ws.send(json.dumps({
            "op": "hello",
            "session_id": str(uuid.uuid4()),
            "name": "",
            "label": "",
            "cwd": os.getcwd(),
            "pid": os.getpid(),
            "role": shared.Role.CONTROL.value,
            "for_session": state["session_id"],
            "nonce": state["nonce"],
            "token": state["token"],
        }))
        welcome = json.loads(await ws.recv())
        if welcome.get("op") == "error":
            return False, f"{welcome.get('code', '')}: {welcome.get('message', '')}", ""
        current = welcome.get("assigned_name", "")
        if not isinstance(current, str):
            current = ""
        if not new_name:
            return True, "", current
        await ws.send(json.dumps({"op": "rename", "name": new_name}))
        try:
            resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
        except asyncio.TimeoutError:
            return False, "no reply from server", current
        if resp.get("op") == "renamed":
            return True, "", current
        return False, f"{resp.get('code', '')}: {resp.get('message', '')}", current
    finally:
        await ws.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--name", default="",
                        help="bus name for this session (omit: reuse the remembered or current name)")
    parser.add_argument("--wait", type=float, default=5.0,
                        help="seconds to wait for a listener that is still starting (default 5)")
    args = parser.parse_args()

    cc_session_id = shared.resolve_cc_session_id()
    prev = shared.read_persisted_name(cc_session_id)
    name = args.name or prev          # bare connect: reuse the remembered name
    if name and not shared.validate_name(name):
        print(f"invalid name {name!r}: must match {shared.NAME_RE.pattern}", file=sys.stderr)
        return EXIT_USAGE
    if name:
        # Persist first: a monitor that arms during the wait, or a listener
        # that reconnects while we rename, comes up under this name.
        _persist(cc_session_id, name)

    state, path = _live_listener()
    if state is None:
        deadline = time.time() + max(args.wait, 0.0)
        while state is None and time.time() < deadline:
            time.sleep(POLL_S)
            state, path = _live_listener()
        if state is None:
            if not name:
                print("no name remembered for this Claude Code session and no inter-session "
                      "monitor running; run connect.py --name <name>", file=sys.stderr)
                return EXIT_USAGE
            print(f"name {name!r} saved for this Claude Code session; "
                  "no inter-session monitor is running yet (it will use the name when it starts)")
            return EXIT_NO_LISTENER

    pid = state.get("listener_pid", "")
    # Always go through the server: the registry is authoritative and the
    # `.session` name can lag it (a same-name rename is a no-op there).
    ok, err, current = asyncio.run(_rename(state, name))
    if not ok:
        _rollback(cc_session_id, current, prev)
        print(f"rename to {name!r} rejected: {err}", file=sys.stderr)
        return EXIT_REJECTED
    if not name:
        # Nothing remembered: adopt the live name so reconnects keep it.
        if not current:
            print("listener has no name yet; run connect.py --name <name>", file=sys.stderr)
            return EXIT_USAGE
        _persist(cc_session_id, current)
        name = current
    if current == name:
        print(f"connected as {name!r} (listener_pid={pid})")
    else:
        print(f"renamed {current!r} -> {name!r} (listener_pid={pid})")
    return EXIT_OK


if __name__ == "__main__":
    try:
        import websockets  # noqa: F401
    except ImportError:
        print("dependencies missing — run /inter-session install-deps", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    sys.exit(main())
