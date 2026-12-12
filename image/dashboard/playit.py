#!/usr/bin/env python3
"""playit.gg tunnel support.

Manages the playit daemon inside the container so the server can be joined without
port forwarding:
  - with a saved secret (from a pasted agent key or a completed claim), the daemon runs
    directly with `playit --secret <key>`;
  - without one, the daemon waits and `playit-cli setup` runs the claim flow: the dashboard
    shows the claim URL from its output, and once the user claims the agent on playit.gg the
    daemon is provisioned over IPC and the secret is saved for later boots.

Tunnels are created in the playit.gg web UI: a Minecraft Java tunnel whose local address is
127.0.0.1:25565 (the daemon runs in this container, next to the server).
"""

import os
import re
import subprocess
import threading
import time

PLAYIT_BIN = os.environ.get("PLAYIT_BIN", "/opt/playit/playit")
PLAYIT_CLI = os.environ.get("PLAYIT_CLI", "/opt/playit/playit-cli")
PLAYIT_DIR = os.environ.get("PLAYIT_DIR", "/horizon/playit")
SECRET_FILE = os.path.join(PLAYIT_DIR, "secret")          # our copy, raw key, chmod 600
PROVISION_FILE = os.path.join(PLAYIT_DIR, "playit-secret")  # what the daemon writes after a claim
SOCK = os.path.join(PLAYIT_DIR, "playit.sock")

CLAIM_URL_RE = re.compile(r"https://playit\.gg/claim/[A-Za-z0-9]+")

P = {
    "enabled": False,       # user asked for the tunnel
    "running": False,       # daemon process alive
    "claimed": False,       # a secret is saved
    "claim_url": None,
    "log": [],
    "respawn_delay": 5,
}
P_LOCK = threading.Lock()
_procs = {"daemon": None, "setup": None}


def _dlog(line):
    with P_LOCK:
        P["log"].append(line)
        P["log"] = P["log"][-300:]
    print("[playit] " + line, flush=True)


def read_secret():
    try:
        secret = open(SECRET_FILE).read().strip()
        return secret if secret else None
    except OSError:
        return None


def enabled():
    with P_LOCK:
        return P["enabled"]


def set_enabled(on):
    with P_LOCK:
        was = P["enabled"]
        P["enabled"] = on
    if on and not was:
        start()
    elif on and was:
        relink()  # "enable" on an already-enabled tunnel: fresh claim link / restart
    else:
        _kill()
        with P_LOCK:
            P["running"] = False
            P["claim_url"] = None
        _dlog("tunnel disabled")


def relink():
    """Restart the claim flow (a fresh link; old ones expire)."""
    _kill()
    with P_LOCK:
        P["respawn_delay"] = 5
    _dlog("refreshing the playit connection")
    start()


def set_secret(secret):
    if not re.fullmatch(r"[A-Za-z0-9]{20,}", secret or ""):
        return False
    os.makedirs(PLAYIT_DIR, exist_ok=True)
    fd = os.open(SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(secret.strip())
    with P_LOCK:
        P["claimed"] = True
        P["claim_url"] = None
    _dlog("agent secret saved; (re)starting the daemon")
    _kill()
    start()
    return True


def reset():
    _kill()
    for f in (SECRET_FILE, PROVISION_FILE):
        try:
            os.unlink(f)
        except OSError:
            pass
    with P_LOCK:
        P["claimed"] = False
        P["claim_url"] = None
    _dlog("playit identity reset; claim again to reconnect")
    if P["enabled"]:
        start()


def _spawn(args, name, on_line):
    log = open(os.path.join(PLAYIT_DIR, "%s.log" % name), "ab")
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, text=True, errors="replace")
    with P_LOCK:
        _procs[name] = proc

    def pump():
        for line in proc.stdout:
            line = line.rstrip("\n")
            with P_LOCK:
                P["log"].append(line)
                P["log"] = P["log"][-300:]
            on_line(line)
        with P_LOCK:
            _procs[name] = None
            if name == "daemon":
                P["running"] = False
    threading.Thread(target=pump, daemon=True).start()
    return proc


def _kill():
    for name in ("setup", "daemon"):
        proc = _procs.get(name)
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass
        _procs[name] = None
    with P_LOCK:
        P["running"] = False
        P["claim_url"] = None


def start():
    """Start the tunnel (claim flow when no secret is saved). Runs in the background."""
    os.makedirs(PLAYIT_DIR, exist_ok=True)
    try:
        os.unlink(SOCK)
    except OSError:
        pass
    secret = read_secret()
    with P_LOCK:
        P["claimed"] = secret is not None

    if secret:
        _dlog("starting playit daemon with the saved agent secret")
        _spawn([PLAYIT_BIN, "--secret", secret, "--socket-path", SOCK], "daemon", _on_daemon_line)
        with P_LOCK:
            P["running"] = True
    else:
        # the daemon waits; playit-cli setup drives the claim and provisions it over IPC
        _dlog("starting playit daemon; waiting for you to claim the agent")
        _spawn([PLAYIT_BIN, "--secret-path", PROVISION_FILE, "--socket-path", SOCK],
               "daemon", _on_daemon_line)
        with P_LOCK:
            P["running"] = True

        def on_setup(line):
            m = CLAIM_URL_RE.search(line)
            if m:
                with P_LOCK:
                    P["claim_url"] = m.group(0)

        _spawn([PLAYIT_CLI, "--socket-path", SOCK, "setup"], "setup", on_setup)

        def watch_claim():
            # once the claim is provisioned, the daemon writes the secret file: keep our copy,
            # then run the daemon directly with it (it ignores the file on boot)
            waited = 0
            while waited < 3600:
                time.sleep(3)
                waited += 3
                proc = _procs.get("setup")
                if proc is None or proc.poll() is not None:
                    with P_LOCK:
                        url = P["claim_url"]
                    if proc is not None and proc.poll() != 0 and not read_secret():
                        _dlog("claim setup ended without a claim; press the claim link again "
                              "for a fresh one")
                    return
                if os.path.isfile(PROVISION_FILE):
                    try:
                        content = open(PROVISION_FILE).read().strip()
                    except OSError:
                        continue
                    m = re.search(r'(?i)secret_key\s*=\s*"([^"]+)"', content)
                    secret = m.group(1) if m else (content if re.fullmatch(
                        r"[A-Za-z0-9]{20,}", content) else None)
                    if secret:
                        fd = os.open(SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                        with os.fdopen(fd, "w") as f:
                            f.write(secret)
                        _dlog("agent claimed: secret saved")
                        _kill()
                        start()
                        return
        threading.Thread(target=watch_claim, daemon=True).start()


def _on_daemon_line(line):
    if "tunnel" in line.lower() and ("online" in line.lower() or "created" in line.lower()):
        _dlog(line)


def supervisor():
    """Keep the daemon (and an unclaimed setup flow) alive while enabled."""
    while True:
        time.sleep(2)
        with P_LOCK:
            if not P["enabled"]:
                continue
            daemon = _procs.get("daemon")
            daemon_alive = daemon is not None and daemon.poll() is None
            setup = _procs.get("setup")
            setup_alive = setup is not None and setup.poll() is None
        if not daemon_alive and not setup_alive:
            with P_LOCK:
                P["respawn_delay"] = min(P["respawn_delay"] * 2, 60)
                delay = P["respawn_delay"]
            _dlog("daemon not running; restarting in %d s" % delay)
            time.sleep(delay)
            start()
        elif daemon_alive and setup_alive:
            with P_LOCK:
                P["respawn_delay"] = 5


def boot(playit_enabled):
    """Called once from the dashboard: enable the tunnel if the user left it on."""
    os.makedirs(PLAYIT_DIR, exist_ok=True)
    with P_LOCK:
        P["enabled"] = bool(playit_enabled)
        P["claimed"] = read_secret() is not None
    if P["enabled"]:
        start()
        threading.Thread(target=supervisor, daemon=True).start()
