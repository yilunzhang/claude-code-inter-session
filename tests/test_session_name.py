"""Per-CC-session name persistence + in-place connect/rename (bin/connect.py).

Plugin mode: CC arms `monitors.json`'s client.py as a persistent monitor
with no --name. The name a session wants is persisted under
`<data_dir>/names/<cc_session_id>` so the plugin monitor reuses it on
start, on reconnect, and after /reload-plugins; `connect.py --name X`
renames the already-running listener in place instead of restarting it.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from bin import shared, client as client_mod

REPO = Path(__file__).resolve().parent.parent
BIN_DIR = REPO / "skills" / "inter-session" / "bin"


# ---------------------------------------------------------------- helpers

def _base_env(data_dir: Path) -> dict:
    env = os.environ.copy()
    env["INTER_SESSION_DATA_DIR"] = str(data_dir)
    env["PYTHONPATH"] = str(REPO)
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    return env


FAST_TICK = "0.5"   # keepalive/reconcile cadence for reconcile tests


def _spawn_listener(port, data_dir, ppid, *, name=None, cc_session_id=None, tick=None):
    env = _base_env(data_dir)
    env["INTER_SESSION_PPID_OVERRIDE"] = str(ppid)
    if cc_session_id is not None:
        env["CLAUDE_CODE_SESSION_ID"] = cc_session_id
    if tick is not None:
        env["INTER_SESSION_PING_INTERVAL_S"] = tick
    argv = [sys.executable, "-u", str(BIN_DIR / "client.py"),
            "--port", str(port), "--idle-shutdown-minutes", "1"]
    if name is not None:
        argv += ["--name", name]
    return subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True)


def _wait_state(data_dir: Path, ppid: int, *, name=None, timeout=8.0):
    """Wait for <ppid>.session to exist (and carry `name` if given)."""
    path = data_dir / "clients" / f"{ppid}.session"
    end = time.time() + timeout
    while time.time() < end:
        if path.exists():
            try:
                st = json.loads(path.read_text())
                if name is None or st.get("name") == name:
                    return st
            except (OSError, json.JSONDecodeError):
                pass
        time.sleep(0.1)
    return None


def _run_connect(data_dir, ppid, args, *, cc_session_id="sess-1", timeout=20):
    env = _base_env(data_dir)
    env["INTER_SESSION_PPID_OVERRIDE"] = str(ppid)
    if cc_session_id is not None:
        env["CLAUDE_CODE_SESSION_ID"] = cc_session_id
    return subprocess.run(
        [sys.executable, str(BIN_DIR / "connect.py"), *args],
        env=env, capture_output=True, text=True, timeout=timeout,
    )


def _run_list(data_dir, ppid):
    env = _base_env(data_dir)
    env["INTER_SESSION_PPID_OVERRIDE"] = str(ppid)
    return subprocess.run([sys.executable, str(BIN_DIR / "list.py")],
                          env=env, capture_output=True, text=True, timeout=20)


def _kill_server(data_dir: Path, port: int):
    pid_path = data_dir / f"server.{port}.pid"
    if pid_path.exists():
        try:
            os.kill(int(pid_path.read_text().strip()), 9)
        except (OSError, ValueError):
            pass


def _stop(*procs):
    for p in procs:
        p.terminate()
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            p.kill()


# ------------------------------------------------ shared: cc session id

class TestResolveCcSessionId:
    def test_env_var_wins(self, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "a6462ac7-6110-41e5-a6c4-b500eb5c84f5")
        assert shared.resolve_cc_session_id() == "a6462ac7-6110-41e5-a6c4-b500eb5c84f5"

    def test_env_var_rejected_if_unsafe(self, monkeypatch, tmp_path):
        # The id becomes a filename under names/; a path separator must not
        # let a hostile env escape the directory.
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "../../etc/passwd")
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("INTER_SESSION_PPID_OVERRIDE", "77001")
        assert shared.resolve_cc_session_id() == "pid-77001"

    def test_falls_back_to_cc_session_registry(self, monkeypatch, tmp_path):
        """Without the env var, read ~/.claude/sessions/<cc-pid>.json, the
        registry CC itself writes for every interactive session."""
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("INTER_SESSION_PPID_OVERRIDE", "77002")
        reg = tmp_path / ".claude" / "sessions"
        reg.mkdir(parents=True)
        (reg / "77002.json").write_text(json.dumps({"pid": 77002, "sessionId": "reg-sess-9"}))
        assert shared.resolve_cc_session_id() == "reg-sess-9"

    def test_pid_key_when_nothing_else_available(self, monkeypatch, tmp_path):
        """Non-CC harness: still a file channel that connect.py and the
        listener both compute, for the life of that process."""
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("INTER_SESSION_PPID_OVERRIDE", "77003")
        assert shared.resolve_cc_session_id() == "pid-77003"


# ------------------------------------------------ shared: persisted name

class TestPersistedName:
    def test_roundtrip(self, tmp_data_dir):
        shared.write_persisted_name("sess-a", "hosted-agent-leader")
        assert shared.read_persisted_name("sess-a") == "hosted-agent-leader"

    def test_missing_is_empty(self, tmp_data_dir):
        assert shared.read_persisted_name("never-written") == ""

    def test_file_is_private(self, tmp_data_dir):
        shared.write_persisted_name("sess-b", "x")
        mode = stat.S_IMODE(shared.persisted_name_path("sess-b").stat().st_mode)
        assert mode == 0o600

    def test_invalid_name_rejected_on_write(self, tmp_data_dir):
        with pytest.raises(ValueError):
            shared.write_persisted_name("sess-c", "Not Valid")
        assert not shared.persisted_name_path("sess-c").exists()

    def test_corrupt_content_reads_as_empty(self, tmp_data_dir):
        shared.write_persisted_name("sess-d", "ok")
        shared.persisted_name_path("sess-d").write_text("Bad Name\n")
        assert shared.read_persisted_name("sess-d") == ""

    def test_unsafe_session_id_rejected(self, tmp_data_dir):
        with pytest.raises(ValueError):
            shared.write_persisted_name("../x", "ok")
        assert shared.read_persisted_name("../x") == ""

    def test_overwrite_replaces(self, tmp_data_dir):
        shared.write_persisted_name("sess-e", "one")
        shared.write_persisted_name("sess-e", "two")
        assert shared.read_persisted_name("sess-e") == "two"


# ------------------------------------------------ client: startup name

class TestResolveStartupName:
    """Precedence: persisted for this CC session > explicit --name > cwd.
    main() seeds the persisted file from --name only when nothing is
    persisted yet, so --name loses only after connect.py renamed the session."""

    def test_persisted_beats_explicit(self, tmp_data_dir):
        shared.write_persisted_name("s", "renamed-later")
        assert client_mod.resolve_startup_name("explicit", "s", "/tmp/proj") == ("renamed-later", "persisted")

    def test_explicit_when_nothing_persisted(self, tmp_data_dir):
        assert client_mod.resolve_startup_name("explicit", "s", "/tmp/proj") == ("explicit", "explicit")

    def test_explicit_when_no_session_id(self, tmp_data_dir):
        assert client_mod.resolve_startup_name("explicit", "", "/tmp/proj") == ("explicit", "explicit")

    def test_persisted_beats_cwd(self, tmp_data_dir):
        shared.write_persisted_name("s", "persisted")
        assert client_mod.resolve_startup_name("", "s", "/tmp/proj") == ("persisted", "persisted")

    def test_cwd_when_nothing_persisted(self, tmp_data_dir):
        assert client_mod.resolve_startup_name("", "s", "/tmp/My Proj") == ("my-proj", "cwd")

    def test_cwd_when_no_session_id(self, tmp_data_dir):
        shared.write_persisted_name("s", "persisted")
        assert client_mod.resolve_startup_name("", "", "/tmp/proj") == ("proj", "cwd")

    def test_empty_when_no_source(self, tmp_data_dir):
        assert client_mod.resolve_startup_name("", "", "/") == ("", "")


@pytest.mark.slow
class TestListenerUsesPersistedName:
    def test_plugin_style_start_reuses_persisted_name(self, tmp_data_dir, free_port):
        """monitors.json passes no --name; the listener must come up under
        the name persisted for its CC session, not the cwd auto-name."""
        env_dir = tmp_data_dir
        shared.write_persisted_name("sess-p1", "hosted-agent-leader")
        proc = _spawn_listener(free_port, env_dir, 60001, cc_session_id="sess-p1")
        try:
            st = _wait_state(env_dir, 60001)
            assert st is not None, "listener never connected"
            assert st["name"] == "hosted-agent-leader"
        finally:
            _stop(proc)
            _kill_server(env_dir, free_port)

    def test_explicit_name_is_persisted(self, tmp_data_dir, free_port):
        proc = _spawn_listener(free_port, tmp_data_dir, 60002,
                               name="zed", cc_session_id="sess-p2")
        try:
            assert _wait_state(tmp_data_dir, 60002, name="zed") is not None
            assert shared.read_persisted_name("sess-p2") == "zed"
        finally:
            _stop(proc)
            _kill_server(tmp_data_dir, free_port)

    def test_no_session_id_falls_back_to_cwd_and_persists_nothing(self, tmp_data_dir, free_port):
        proc = _spawn_listener(free_port, tmp_data_dir, 60003)
        try:
            st = _wait_state(tmp_data_dir, 60003)
            assert st is not None
            assert st["name"] == shared.auto_name_from_cwd()
            assert not (tmp_data_dir / "names").exists() or not any((tmp_data_dir / "names").iterdir())
        finally:
            _stop(proc)
            _kill_server(tmp_data_dir, free_port)

    def test_rename_without_cc_session_id_survives_reconnect(self, tmp_data_dir, free_port):
        """No CLAUDE_CODE_SESSION_ID and no CC registry: the pid-keyed file
        channel still lets the listener learn of a controller rename, so a
        reconnect doesn't revert the registry to the old --name."""
        proc = _spawn_listener(free_port, tmp_data_dir, 60009, name="old", tick=FAST_TICK)
        try:
            assert _wait_state(tmp_data_dir, 60009, name="old") is not None
            r = _run_connect(tmp_data_dir, 60009, ["--name", "new"], cc_session_id=None)
            assert r.returncode == 0, r.stderr
            assert _wait_state(tmp_data_dir, 60009, name="new", timeout=8) is not None
            _kill_server(tmp_data_dir, free_port)
            assert _wait_state(tmp_data_dir, 60009, name="new", timeout=12) is not None
            assert "old" not in _run_list(tmp_data_dir, 60009).stdout.split()
        finally:
            _stop(proc)
            _kill_server(tmp_data_dir, free_port)

    def test_explicit_name_does_not_override_a_persisted_one(self, tmp_data_dir, free_port):
        """Re-armed fallback monitor still carries --name old after an
        in-place rename to new: it must come up as new and leave the
        persisted name alone."""
        shared.write_persisted_name("sess-p6", "new")
        proc = _spawn_listener(free_port, tmp_data_dir, 60006, name="old", cc_session_id="sess-p6")
        try:
            st = _wait_state(tmp_data_dir, 60006)
            assert st is not None and st["name"] == "new"
            assert shared.read_persisted_name("sess-p6") == "new"
        finally:
            _stop(proc)
            _kill_server(tmp_data_dir, free_port)

    def test_reconnect_after_rename_beats_explicit_name(self, tmp_data_dir, free_port):
        """Fallback monitor armed with --name old, then renamed in place: a
        reconnect must present the renamed name, not --name."""
        proc = _spawn_listener(free_port, tmp_data_dir, 60005, name="old", cc_session_id="sess-p5")
        try:
            assert _wait_state(tmp_data_dir, 60005, name="old") is not None
            r = _run_connect(tmp_data_dir, 60005, ["--name", "new"], cc_session_id="sess-p5")
            assert r.returncode == 0, r.stderr
            _kill_server(tmp_data_dir, free_port)
            st = _wait_state(tmp_data_dir, 60005, name="new", timeout=12)
            assert st is not None, "listener re-registered under its --name instead of the renamed name"
            listed = _run_list(tmp_data_dir, 60005)
            assert "new" in listed.stdout.split() and "old" not in listed.stdout.split()
        finally:
            _stop(proc)
            _kill_server(tmp_data_dir, free_port)

    def test_collision_aliases_do_not_swap_after_server_restart(self, tmp_data_dir, free_port):
        """A=alpha, B=alpha-2 (same base). After a server restart B
        reconnects first; it must keep alpha-2 and A must get alpha back,
        or a message addressed to one lands in the other."""
        import signal
        a = _spawn_listener(free_port, tmp_data_dir, 60007, name="alpha")
        st_a = _wait_state(tmp_data_dir, 60007, name="alpha")
        assert st_a is not None
        b = _spawn_listener(free_port, tmp_data_dir, 60008, name="alpha")
        try:
            st_b = _wait_state(tmp_data_dir, 60008, name="alpha-2")
            assert st_b is not None
            os.kill(a.pid, signal.SIGSTOP)          # B must win the re-election
            _kill_server(tmp_data_dir, free_port)
            end = time.time() + 12
            while time.time() < end:
                cur = _wait_state(tmp_data_dir, 60008, timeout=0.5)
                if cur and cur["created_at"] != st_b["created_at"]:
                    break
                time.sleep(0.2)
            else:
                raise AssertionError("B never re-registered")
            assert cur["name"] == "alpha-2"
            os.kill(a.pid, signal.SIGCONT)
            end = time.time() + 12
            while time.time() < end:
                cur_a = _wait_state(tmp_data_dir, 60007, timeout=0.5)
                if cur_a and cur_a["created_at"] != st_a["created_at"]:
                    break
                time.sleep(0.2)
            else:
                raise AssertionError("A never re-registered")
            assert cur_a["name"] == "alpha"
        finally:
            try:
                os.kill(a.pid, signal.SIGCONT)
            except OSError:
                pass
            _stop(a, b)
            _kill_server(tmp_data_dir, free_port)

    def test_reconnect_picks_up_updated_persisted_name(self, tmp_data_dir, free_port):
        """After an in-place rename the persisted name changes; a later
        reconnect (server restart) must re-register under the new name,
        not the one the process started with."""
        shared.write_persisted_name("sess-p4", "one")
        proc = _spawn_listener(free_port, tmp_data_dir, 60004, cc_session_id="sess-p4")
        try:
            assert _wait_state(tmp_data_dir, 60004, name="one") is not None
            shared.write_persisted_name("sess-p4", "two")
            _kill_server(tmp_data_dir, free_port)
            st = _wait_state(tmp_data_dir, 60004, name="two", timeout=12)
            assert st is not None, "listener did not re-register under the updated name"
            assert proc.poll() is None
        finally:
            _stop(proc)
            _kill_server(tmp_data_dir, free_port)


# ------------------------------------------------ connect.py CLI

@pytest.mark.slow
class TestConnectCli:
    def test_renames_running_listener_in_place(self, tmp_data_dir, free_port):
        proc = _spawn_listener(free_port, tmp_data_dir, 61001,
                               name="csr", cc_session_id="sess-c1")
        try:
            assert _wait_state(tmp_data_dir, 61001, name="csr") is not None
            r = _run_connect(tmp_data_dir, 61001, ["--name", "hosted-agent-leader"],
                             cc_session_id="sess-c1")
            assert r.returncode == 0, r.stderr
            assert "renamed" in r.stdout and "hosted-agent-leader" in r.stdout
            # listener process untouched
            assert proc.poll() is None
            # server registry and persisted name agree immediately …
            assert shared.read_persisted_name("sess-c1") == "hosted-agent-leader"
            listed = _run_list(tmp_data_dir, 61001)
            assert "hosted-agent-leader" in listed.stdout
            assert "csr" not in listed.stdout.split()
            # … and the listener (sole writer of .session) catches up on its
            # keepalive tick, announcing the rename on stdout.
            st = _wait_state(tmp_data_dir, 61001, name="hosted-agent-leader",
                             timeout=shared.PING_INTERVAL_S + 8)
            assert st is not None
            assert st["listener_pid"] == proc.pid
            line = ""
            end = time.time() + 5
            while time.time() < end and "renamed" not in line:
                line = proc.stdout.readline()
            assert "renamed 'csr' -> 'hosted-agent-leader'" in line
        finally:
            _stop(proc)
            _kill_server(tmp_data_dir, free_port)

    def test_same_name_is_a_noop(self, tmp_data_dir, free_port):
        proc = _spawn_listener(free_port, tmp_data_dir, 61002,
                               name="same", cc_session_id="sess-c2")
        try:
            assert _wait_state(tmp_data_dir, 61002, name="same") is not None
            r = _run_connect(tmp_data_dir, 61002, ["--name", "same"], cc_session_id="sess-c2")
            assert r.returncode == 0, r.stderr
            assert "connected as 'same'" in r.stdout
            assert shared.read_persisted_name("sess-c2") == "same"
        finally:
            _stop(proc)
            _kill_server(tmp_data_dir, free_port)

    def test_taken_name_is_rejected_and_not_persisted(self, tmp_data_dir, free_port):
        a = _spawn_listener(free_port, tmp_data_dir, 61003, name="alpha", cc_session_id="sess-a")
        b = _spawn_listener(free_port, tmp_data_dir, 61004, name="beta", cc_session_id="sess-b")
        try:
            assert _wait_state(tmp_data_dir, 61003, name="alpha") is not None
            assert _wait_state(tmp_data_dir, 61004, name="beta") is not None
            r = _run_connect(tmp_data_dir, 61004, ["--name", "alpha"], cc_session_id="sess-b")
            assert r.returncode == 1
            assert "name_taken" in r.stderr
            st = json.loads((tmp_data_dir / "clients" / "61004.session").read_text())
            assert st["name"] == "beta"
            assert shared.read_persisted_name("sess-b") == "beta"
        finally:
            _stop(a, b)
            _kill_server(tmp_data_dir, free_port)

    def test_no_listener_saves_name_and_exits_3(self, tmp_data_dir, free_port):
        r = _run_connect(tmp_data_dir, 61005, ["--name", "later", "--wait", "0.3"],
                         cc_session_id="sess-c5")
        assert r.returncode == 3
        assert "no inter-session monitor" in r.stdout
        assert shared.read_persisted_name("sess-c5") == "later"

    def test_waits_for_a_listener_arming_concurrently(self, tmp_data_dir, free_port):
        """Plugin mode race: the skill runs connect.py while CC is still
        spawning the plugin monitor. connect.py must wait for it and the
        monitor must come up under the name connect.py just saved."""
        env = _base_env(tmp_data_dir)
        env["INTER_SESSION_PPID_OVERRIDE"] = "61006"
        env["CLAUDE_CODE_SESSION_ID"] = "sess-c6"
        cli = subprocess.Popen(
            [sys.executable, str(BIN_DIR / "connect.py"), "--name", "early", "--wait", "8"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        time.sleep(0.5)
        proc = _spawn_listener(free_port, tmp_data_dir, 61006, cc_session_id="sess-c6")
        try:
            out, err = cli.communicate(timeout=20)
            assert cli.returncode == 0, err
            assert "connected as 'early'" in out
            st = _wait_state(tmp_data_dir, 61006, name="early", timeout=3)
            assert st is not None
        finally:
            _stop(proc)
            _kill_server(tmp_data_dir, free_port)

    def test_rejected_after_persist_first_restores_previous_name(self, tmp_data_dir, free_port):
        """No listener yet → connect.py persists the wanted name → the monitor
        arms, finds it taken and auto-suffixes → the rename is rejected. The
        rejected name must not stay persisted (every later reconnect would
        collide again); what stays is the alias the listener holds."""
        a = _spawn_listener(free_port, tmp_data_dir, 61008, name="alpha", cc_session_id="sess-a8")
        try:
            assert _wait_state(tmp_data_dir, 61008, name="alpha") is not None
            env = _base_env(tmp_data_dir)
            env["INTER_SESSION_PPID_OVERRIDE"] = "61009"
            env["CLAUDE_CODE_SESSION_ID"] = "sess-b9"
            cli = subprocess.Popen(
                [sys.executable, str(BIN_DIR / "connect.py"), "--name", "alpha", "--wait", "10"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            time.sleep(0.5)
            b = _spawn_listener(free_port, tmp_data_dir, 61009, cc_session_id="sess-b9")
            try:
                out, err = cli.communicate(timeout=30)
                assert cli.returncode == 1, (out, err)
                assert "name_taken" in err
                st = json.loads((tmp_data_dir / "clients" / "61009.session").read_text())
                assert st["name"] == "alpha-2"
                assert shared.read_persisted_name("sess-b9") == "alpha-2"
            finally:
                _stop(b)
        finally:
            _stop(a)
            _kill_server(tmp_data_dir, free_port)

    def test_bare_connect_reuses_remembered_name(self, tmp_data_dir, free_port):
        """A later `connect` with no name must not invent one: it reuses
        the remembered name."""
        proc = _spawn_listener(free_port, tmp_data_dir, 61011, name="leader", cc_session_id="sess-c11")
        try:
            assert _wait_state(tmp_data_dir, 61011, name="leader") is not None
            r = _run_connect(tmp_data_dir, 61011, [], cc_session_id="sess-c11")
            assert r.returncode == 0, r.stderr
            assert "connected as 'leader'" in r.stdout
            assert shared.read_persisted_name("sess-c11") == "leader"
        finally:
            _stop(proc)
            _kill_server(tmp_data_dir, free_port)

    def test_bare_connect_adopts_live_name_when_nothing_remembered(self, tmp_data_dir, free_port):
        proc = _spawn_listener(free_port, tmp_data_dir, 61012, cc_session_id="sess-c12")   # cwd auto-name
        try:
            st = _wait_state(tmp_data_dir, 61012)
            assert st is not None
            r = _run_connect(tmp_data_dir, 61012, [], cc_session_id="sess-c12")
            assert r.returncode == 0, r.stderr
            assert f"connected as '{st['name']}'" in r.stdout
            assert shared.read_persisted_name("sess-c12") == st["name"]
        finally:
            _stop(proc)
            _kill_server(tmp_data_dir, free_port)

    def test_bare_connect_with_nothing_to_reuse_exits_2(self, tmp_data_dir):
        r = _run_connect(tmp_data_dir, 61013, ["--wait", "0.2"], cc_session_id="sess-c13")
        assert r.returncode == 2
        assert "no name remembered" in r.stderr
        assert shared.read_persisted_name("sess-c13") == ""

    def test_rejected_rename_rolls_back_to_the_registry_name_not_the_cache(self, tmp_data_dir, free_port):
        """`connect beta` succeeded; before the listener's next tick (its
        .session still says alpha) `connect gamma` is rejected. The rollback
        must keep beta (the registry name), not resurrect alpha."""
        holder = _spawn_listener(free_port, tmp_data_dir, 61014, name="gamma")
        assert _wait_state(tmp_data_dir, 61014, name="gamma") is not None
        proc = _spawn_listener(free_port, tmp_data_dir, 61015, name="alpha",
                               cc_session_id="sess-c15", tick="30")
        try:
            assert _wait_state(tmp_data_dir, 61015, name="alpha") is not None
            r = _run_connect(tmp_data_dir, 61015, ["--name", "beta"], cc_session_id="sess-c15")
            assert r.returncode == 0, r.stderr
            r = _run_connect(tmp_data_dir, 61015, ["--name", "gamma"], cc_session_id="sess-c15")
            assert r.returncode == 1
            assert "rename to 'gamma' rejected" in r.stderr
            assert shared.read_persisted_name("sess-c15") == "beta"
            out = _run_list(tmp_data_dir, 61015).stdout.split()
            assert "beta" in out and "alpha" not in out
        finally:
            _stop(holder, proc)
            _kill_server(tmp_data_dir, free_port)

    def test_invalid_name_exits_2(self, tmp_data_dir):
        r = _run_connect(tmp_data_dir, 61007, ["--name", "Not-Valid"])
        assert r.returncode == 2
        assert not (tmp_data_dir / "names").exists()


@pytest.mark.slow
class TestReconcileRequests:
    """The listener reconciles against the persisted *request* (file write),
    not the name string: a repeated request for the same string, a claim of
    the collision base, or a request persisted by a controller that died
    before its RPC must all reach the server; a rejected request must not
    be retried until a new one is written."""

    def _wait_registry(self, data_dir, ppid, name, timeout=8.0):
        end = time.time() + timeout
        while time.time() < end:
            out = _run_list(data_dir, ppid).stdout.split()
            if name in out:
                return True
            time.sleep(0.3)
        return False

    def test_request_persisted_by_dead_controller_is_applied(self, tmp_data_dir, free_port):
        """connect beta succeeded on the server; before the next tick a
        second controller persisted alpha and died without its RPC. The
        listener holds alpha locally, yet must still push alpha to the
        registry (local equality proves nothing)."""
        proc = _spawn_listener(free_port, tmp_data_dir, 63001, name="alpha",
                               cc_session_id="sess-r1", tick="3")
        try:
            assert _wait_state(tmp_data_dir, 63001, name="alpha") is not None
            r = _run_connect(tmp_data_dir, 63001, ["--name", "beta"], cc_session_id="sess-r1")
            assert r.returncode == 0, r.stderr
            assert self._wait_registry(tmp_data_dir, 63001, "beta", timeout=2)
            shared.write_persisted_name("sess-r1", "alpha")      # the dying controller
            assert self._wait_registry(tmp_data_dir, 63001, "alpha", timeout=12)
            assert "beta" not in _run_list(tmp_data_dir, 63001).stdout.split()
        finally:
            _stop(proc)
            _kill_server(tmp_data_dir, free_port)

    def test_claiming_the_collision_base_is_applied_locally(self, tmp_data_dir, free_port):
        """B holds alpha-2 (base alpha). A leaves; `connect alpha` for B
        succeeds on the server and must become B's local name too, and
        survive a reconnect."""
        a = _spawn_listener(free_port, tmp_data_dir, 63002, name="alpha")
        assert _wait_state(tmp_data_dir, 63002, name="alpha") is not None
        b = _spawn_listener(free_port, tmp_data_dir, 63003, name="alpha",
                            cc_session_id="sess-r3", tick=FAST_TICK)
        try:
            assert _wait_state(tmp_data_dir, 63003, name="alpha-2") is not None
            _stop(a)
            time.sleep(0.5)
            r = _run_connect(tmp_data_dir, 63003, ["--name", "alpha"], cc_session_id="sess-r3")
            assert r.returncode == 0, r.stderr
            assert _wait_state(tmp_data_dir, 63003, name="alpha", timeout=8) is not None
            _kill_server(tmp_data_dir, free_port)
            st = _wait_state(tmp_data_dir, 63003, name="alpha", timeout=12)
            assert st is not None
            assert "alpha-2" not in _run_list(tmp_data_dir, 63003).stdout.split()
        finally:
            _stop(a, b)
            _kill_server(tmp_data_dir, free_port)

    def test_rejection_is_scoped_to_that_request(self, tmp_data_dir, free_port):
        """`connect beta` rejected while another session holds beta; later
        beta is free and `connect beta` succeeds — the listener must apply
        it locally instead of remembering 'beta was rejected'."""
        holder = _spawn_listener(free_port, tmp_data_dir, 63004, name="beta")
        assert _wait_state(tmp_data_dir, 63004, name="beta") is not None
        proc = _spawn_listener(free_port, tmp_data_dir, 63005, name="alpha",
                               cc_session_id="sess-r2", tick=FAST_TICK)
        try:
            assert _wait_state(tmp_data_dir, 63005, name="alpha") is not None
            # Persist beta directly so the listener's own reconcile is what
            # gets rejected (connect.py would restore alpha immediately).
            shared.write_persisted_name("sess-r2", "beta")
            time.sleep(2.5)
            assert json.loads((tmp_data_dir / "clients" / "63005.session").read_text())["name"] == "alpha"
            shared.write_persisted_name("sess-r2", "alpha")      # the restore
            time.sleep(1.5)
            _stop(holder)
            time.sleep(0.5)
            r = _run_connect(tmp_data_dir, 63005, ["--name", "beta"], cc_session_id="sess-r2")
            assert r.returncode == 0, r.stderr
            assert _wait_state(tmp_data_dir, 63005, name="beta", timeout=8) is not None
        finally:
            _stop(holder, proc)
            _kill_server(tmp_data_dir, free_port)

    def test_rejected_reconcile_does_not_poison_alias_after_restart(self, tmp_data_dir, free_port):
        """A=alpha, B=alpha-2 (persisted alpha). B's request for occupied
        gamma is rejected and rolled back. The server restarts BEFORE B's
        next tick could acknowledge the rollback (tick=30 s), with B first:
        B must stay alpha-2 and A must get alpha. The rollback therefore
        re-persists the alias B holds, never a fresh claim on `alpha`."""
        import signal
        c = _spawn_listener(free_port, tmp_data_dir, 63006, name="gamma")
        assert _wait_state(tmp_data_dir, 63006, name="gamma") is not None
        a = _spawn_listener(free_port, tmp_data_dir, 63007, name="alpha")
        st_a = _wait_state(tmp_data_dir, 63007, name="alpha")
        assert st_a is not None
        b = _spawn_listener(free_port, tmp_data_dir, 63008, name="alpha",
                            cc_session_id="sess-r4", tick="30")
        try:
            st_b = _wait_state(tmp_data_dir, 63008, name="alpha-2")
            assert st_b is not None
            r = _run_connect(tmp_data_dir, 63008, ["--name", "gamma"], cc_session_id="sess-r4")
            assert r.returncode == 1
            assert shared.read_persisted_name("sess-r4") == "alpha-2"
            os.kill(a.pid, signal.SIGSTOP)
            _kill_server(tmp_data_dir, free_port)
            end = time.time() + 12
            while time.time() < end:
                cur = _wait_state(tmp_data_dir, 63008, timeout=0.5)
                if cur and cur["created_at"] != st_b["created_at"]:
                    break
                time.sleep(0.2)
            else:
                raise AssertionError("B never re-registered")
            assert cur["name"] == "alpha-2"
            os.kill(a.pid, signal.SIGCONT)
            assert _wait_state(tmp_data_dir, 63007, name="alpha", timeout=12) is not None
        finally:
            try:
                os.kill(a.pid, signal.SIGCONT)
            except OSError:
                pass
            _stop(a, b, c)
            _kill_server(tmp_data_dir, free_port)


class TestReconcileOneInFlight:
    """A reply must be matched to the request it answers: while one
    reconcile is outstanding no second one is sent, and the disconnect
    clears it (test-only Client, no network)."""

    def _client(self, tmp_data_dir, sid):
        return client_mod.Client(name="", cc_session_id=sid, ppid=64001)

    def test_second_request_waits_for_first_reply(self, tmp_data_dir, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        c = self._client(tmp_data_dir, "sess-i1")
        shared.write_persisted_name("sess-i1", "beta")
        c._accept_name("alpha", None)
        assert c._reconcile_request() == "beta"          # T1 in flight
        shared.write_persisted_name("sess-i1", "gamma")  # T2 arrives before the reply
        assert c._reconcile_request() is None            # must wait
        # reply for T1 lands: acknowledged with T1, not T2
        t1 = c._inflight_token
        c._accept_name("beta", t1)
        c._inflight_token = client_mod._NO_INFLIGHT
        assert c._reconcile_request() == "gamma"         # T2 now goes out

    def test_disconnect_clears_inflight(self, tmp_data_dir, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        c = self._client(tmp_data_dir, "sess-i2")
        shared.write_persisted_name("sess-i2", "beta")
        c._accept_name("alpha", None)
        assert c._reconcile_request() == "beta"
        c._inflight_token = client_mod._NO_INFLIGHT      # what the serve loop's finally does
        assert c._reconcile_request() == "beta"          # re-sent on the next connection
