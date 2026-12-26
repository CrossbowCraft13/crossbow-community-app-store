#!/usr/bin/env python3
"""Horizon Server dashboard + supervisor.

One small process in the container that:
  - seeds the persistent Horizon install (/horizon) from the baked image on first start,
  - runs the first-time `horizon-server init` from a browser form,
  - imports prepared game files (zip upload or a dropped folder) via `horizon-server import-resources`,
  - supervises `horizon-server run` (clean SIGTERM stops, restart on unexpected exit),
  - proxies the Horizon control API (/api/v1/*) and web panel (/panel/*) to the browser,
    always with the loopback Host header the API and panel require,
  - serves a single-page dashboard on :3000.

No third-party dependencies: Python 3 stdlib only.
"""

import base64
import hashlib
import hmac
import http.client
import json
import mmap
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import mcfetch
import playit

HORIZON_HOME = os.environ.get("HORIZON_HOME", "/horizon")
SEED_DIR = os.environ.get("HORIZON_SEED_DIR", "/seed")
DATA_DIR = os.environ.get("HORIZON_DATA_DIR", "/data")
# The servers home lives inside the long-standing /data/server mount: brand-new mount paths
# that docker creates on update come out root-owned, and this app runs as uid 1000.
SERVERS_BASE = os.environ.get("HORIZON_SERVERS_DIR", os.path.join(DATA_DIR, "server", "servers"))
SERVER_DIR = os.environ.get("HORIZON_SERVER_DIR", os.path.join(DATA_DIR, "server"))  # pre-multi-server layout
LEGACY_SERVERS_BASE = os.path.join(DATA_DIR, "servers")  # the 2026.12.15 layout
INBOX_DIR = os.environ.get("HORIZON_INBOX_DIR", "/data/inbox")
MC_DIR = os.environ.get("HORIZON_MC_DIR", os.path.join(HORIZON_HOME, "minecraft"))
MC_VERSION = os.environ.get("HORIZON_MC_VERSION", "26.3")
AUTO_PREPARE = os.environ.get("HORIZON_AUTO_PREPARE", "1") != "0"
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
DASH_PORT = int(os.environ.get("DASH_PORT", "3000"))
DASH_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")  # optional; Umbrel auth is in front

SHUTDOWN_GRACE = 190  # horizon-server saves the world on SIGTERM; upstream suggests --stop-timeout 180

STATE = {
    "children": {},        # name -> subprocess.Popen of `horizon-server run`
    "stopping": set(),     # names currently being stopped
    "respawn": {},         # name -> backoff seconds
    "last_alive": {},      # name -> time the child was last seen alive
    "spawn_ids": {},       # name -> int, to cancel stale toggle-apply threads
    "exits": {},           # name -> last child exit code
    "init": {"running": False, "returncode": None, "log": []},
    "import": {"running": False, "returncode": None, "log": []},
    "prepare": {"running": False, "stage": "", "log": [], "version": "", "returncode": None,
                "files_done": 0, "files_total": 0, "bytes_done": 0, "bytes_total": 0},
    "auto_prepare_tried": False,
}
STATE_LOCK = threading.Lock()

# ---- multi-server state
#
# Each server lives in its own folder (SERVERS_BASE/<name>) with its own server.toml,
# world, port and backups, and any number can run in parallel (each on its own port).
# "active" is the server the dashboard's tabs (console, settings, players…) look at.
# Global dashboard state (which server is active, each server's start/stop choice and
# gameplay toggles, the tunnel choice) lives in SERVERS_BASE/.dashboard.json.
DASH = {
    "playit_enabled": False,
    "active": "main",
    "servers": {},   # name -> {"desired": "running"|"stopped"|None, "toggles": {rule: bool}}
}
DASH_STATE_PATH = os.path.join(SERVERS_BASE, ".dashboard.json")
SERVER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")

# vanilla gamerule defaults, for the quick toggles (Horizon 26.3 snake_case names)
game_rule_defaults = {
    "keep_inventory": False,
    "advance_time": True,
    "spawn_mobs": True,
    "spawn_phantoms": True,
    "spawn_patrols": True,
    "spawn_wandering_traders": True,
    "mob_griefing": True,
    "show_advancement_messages": True,
    "immediate_respawn": False,
    "fall_damage": True,
    "drowning_damage": True,
    "pvp": True,
    "block_drops": True,
    "tnt_explodes": True,
}


def server_dir(name=None):
    return os.path.join(SERVERS_BASE, name or DASH["active"])


def active_server():
    return DASH["active"]


def valid_server_name(name):
    return bool(SERVER_NAME_RE.match(name or ""))


def read_dash_state():
    try:
        with open(DASH_STATE_PATH) as f:
            data = json.load(f)
        if isinstance(data.get("servers"), dict):
            DASH["servers"] = data["servers"]
            # drop toggle keys this build doesn't know (older or renamed rules)
            for st in DASH["servers"].values():
                if isinstance(st, dict) and isinstance(st.get("toggles"), dict):
                    st["toggles"] = {k: v for k, v in st["toggles"].items()
                                     if k in game_rule_defaults}
        if valid_server_name(data.get("active")):
            DASH["active"] = data["active"]
        DASH["playit_enabled"] = bool(data.get("playit_enabled"))
        return True
    except (OSError, ValueError):
        return False


def write_dash_state():
    try:
        os.makedirs(SERVERS_BASE, exist_ok=True)
        with open(DASH_STATE_PATH, "w") as f:
            json.dump(DASH, f)
    except OSError:
        pass


def server_state(name=None):
    return DASH["servers"].setdefault(name or DASH["active"], {"desired": None, "toggles": {}})


def load_desired():
    """The per-server start/stop choices (and the tunnel choice) survive container restarts."""
    read_dash_state()
    if not is_initialized(DASH["active"]):
        for name in sorted(DASH["servers"]):
            if is_initialized(name):
                DASH["active"] = name
                break
    return DASH["playit_enabled"]


def save_desired(playit_enabled=None):
    if playit_enabled is not None:
        DASH["playit_enabled"] = playit_enabled
    write_dash_state()


def set_desired(name, want):
    if want in ("running", "stopped"):
        server_state(name)["desired"] = want
        write_dash_state()


def migrate_servers():
    """Bring older layouts into SERVERS_BASE. Never allowed to crash startup: if anything
    here fails, the dashboard still comes up."""
    try:
        _migrate_servers_inner()
    except Exception as e:  # noqa: BLE001
        log("server migration skipped:", e)


def _migrate_servers_inner():
    read_dash_state()

    # 2026.12.15 kept servers in /data/servers — a mount that docker may have created
    # root-owned, so only ever read from it, and move what we can
    if os.path.isdir(LEGACY_SERVERS_BASE):
        try:
            for entry in os.listdir(LEGACY_SERVERS_BASE):
                if entry.startswith("."):
                    continue
                src = os.path.join(LEGACY_SERVERS_BASE, entry)
                dst = os.path.join(SERVERS_BASE, entry)
                if os.path.isdir(src) and not os.path.exists(dst):
                    os.makedirs(SERVERS_BASE, exist_ok=True)
                    shutil.move(src, dst)
                    log("migrated %s -> %s" % (src, dst))
        except OSError as e:
            log("could not pull servers from %s (%s); leaving them there" % (LEGACY_SERVERS_BASE, e))
        try:
            legacy_state = os.path.join(LEGACY_SERVERS_BASE, ".dashboard.json")
            if os.path.isfile(legacy_state) and not os.path.isfile(DASH_STATE_PATH):
                os.makedirs(SERVERS_BASE, exist_ok=True)
                shutil.move(legacy_state, DASH_STATE_PATH)
        except OSError:
            pass
        read_dash_state()

    # pre-multi-server installs kept one server directly in /data/server
    if os.path.isdir(SERVER_DIR) and not os.path.isdir(server_dir(DASH["active"])):
        dst = server_dir(DASH["active"])
        try:
            os.makedirs(dst, exist_ok=True)
            # /data/server is a bind-mount point: moving the folder itself fails with
            # EBUSY, so move its contents (the servers/ home we just created stays)
            for entry in os.listdir(SERVER_DIR):
                if entry == "servers":
                    continue
                shutil.move(os.path.join(SERVER_DIR, entry), os.path.join(dst, entry))
            log("migrated %s -> %s" % (SERVER_DIR, dst))
        except OSError as e:
            log("could not migrate the old server folder:", e)
        else:
            try:
                os.rmdir(SERVER_DIR)  # only works when it is not a mount point
            except OSError:
                pass
    if not DASH["servers"]:
        # the old single-server state file moved along with the folder
        legacy = os.path.join(server_dir(DASH["active"]), ".dashboard.json")
        if os.path.isfile(legacy):
            try:
                with open(legacy) as f:
                    data = json.load(f)
                want = data.get("desired")
                DASH["servers"].setdefault(DASH["active"], {
                    "desired": want if want in ("running", "stopped") else None,
                    "toggles": {}})
                DASH["playit_enabled"] = DASH["playit_enabled"] or bool(data.get("playit_enabled"))
                write_dash_state()
                os.rename(legacy, legacy + ".migrated")
            except (OSError, ValueError):
                pass

# ---------------------------------------------------------------- horizon home


def log(*parts):
    line = "[dashboard] " + " ".join(str(p) for p in parts)
    print(line, flush=True)


def horizon_install_dir():
    return os.path.join(HORIZON_HOME, ".local", "share", "horizon")


def horizon_bin_dir():
    return os.path.join(HORIZON_HOME, ".local", "bin")


def seed_horizon_home():
    """Copy the baked release into the persistent home once; create CLI shims."""
    seed_share = os.path.join(SEED_DIR, ".local", "share", "horizon")
    dst = horizon_install_dir()
    if not os.path.isdir(os.path.join(dst, "releases")) or not os.listdir(os.path.join(dst, "releases")):
        os.makedirs(os.path.join(HORIZON_HOME, ".local", "share"), exist_ok=True)
        log("seeding Horizon release into", dst)
        shutil.copytree(seed_share, dst, dirs_exist_ok=True, symlinks=True)
        # the baked symlinks (`current`, the release's .local/horizon-client) are absolute and
        # point at SEED_DIR: re-point them at the persistent home
        for root, dirs, files in os.walk(dst, followlinks=False):
            for name in dirs + files:
                p = os.path.join(root, name)
                if os.path.islink(p):
                    target = os.readlink(p)
                    if target.startswith(SEED_DIR):
                        os.unlink(p)
                        os.symlink(target.replace(SEED_DIR, HORIZON_HOME, 1), p)
    os.makedirs(horizon_bin_dir(), exist_ok=True)
    current = os.path.join(dst, "current")
    for tool in ("horizon-server", "horizon-prepare"):
        shim = os.path.join(horizon_bin_dir(), tool)
        with open(shim, "w") as f:
            f.write("#!/bin/sh\nexec '%s/%s' \"$@\"\n" % (current, tool))
        os.chmod(shim, 0o755)
    for d in (SERVERS_BASE, INBOX_DIR):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError as e:
            log("could not create %s: %s" % (d, e))


def horizon_bin():
    return os.path.join(horizon_bin_dir(), "horizon-server")


def current_release_tag():
    current = os.path.join(horizon_install_dir(), "current")
    try:
        return os.path.basename(os.path.realpath(current))
    except OSError:
        return ""


# ------------------------------------------------------------------- process mgmt


def server_toml_path(name=None):
    return os.path.join(server_dir(name), "server.toml")


def is_initialized(name=None):
    return os.path.isfile(server_toml_path(name))


def find_prepared_resources():
    """Places a prepared game-files folder (with registries.json) may live."""
    found = []
    dir_ = server_dir()
    candidates = [
        INBOX_DIR,
        os.path.join(dir_, "resources"),
        os.path.join(horizon_install_dir(), "game-files", "horizon-client"),
    ]
    for base in candidates:
        if not os.path.isdir(base):
            continue
        for root, dirs, files in os.walk(base):
            # don't walk deep into whole-world drops; two levels is plenty
            depth = os.path.relpath(root, base).count(os.sep)
            if depth >= 2:
                dirs[:] = []
            if "registries.json" in files:
                found.append(root)
                dirs[:] = []
    return found


def read_api_endpoint(name=None):
    """A running server writes .horizon/api.json in its folder: {"address": "127.0.0.1:N", "token": "..."}."""
    path = os.path.join(server_dir(name), ".horizon", "api.json")
    try:
        with open(path) as f:
            data = json.load(f)
        return data.get("address", ""), data.get("token", "")
    except (OSError, ValueError):
        return "", ""


def spawn_server(name=None):
    dir_ = server_dir(name)
    cmd = [horizon_bin(), "--dir", dir_, "run"]
    log("starting:", " ".join(cmd))
    os.makedirs(os.path.join(dir_, "logs"), exist_ok=True)
    out = open(os.path.join(dir_, "logs", "console.log"), "ab")
    proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=dir_)
    with STATE_LOCK:
        STATE["children"][name or DASH["active"]] = proc
    return proc


def supervisor_loop():
    """Keep every server whose desired state is 'running' up, each on its own port."""
    while True:
        maybe_auto_prepare()
        with STATE_LOCK:
            wanted = [n for n, st in DASH["servers"].items() if st.get("desired") == "running"]
        for name in wanted:
            if not is_initialized(name):
                continue
            with STATE_LOCK:
                proc = STATE["children"].get(name)
            code = proc.poll() if proc is not None else None
            if proc is None or code is not None:
                if code is not None:
                    with STATE_LOCK:
                        STATE["children"].pop(name, None)
                        STATE["exits"][name] = code
                    log("%s: horizon-server exited with %s" % (name, code))
                with STATE_LOCK:
                    delay = min(STATE["respawn"].get(name, 5) * (2 if code not in (None, 0) else 1), 60)
                    last = STATE["last_alive"].get(name, 0.0)
                    if time.time() - last < delay:
                        continue
                    STATE["respawn"][name] = delay
                spawn_server(name)
                with STATE_LOCK:
                    STATE["spawn_ids"][name] = STATE["spawn_ids"].get(name, 0) + 1
                threading.Thread(target=apply_toggles, args=(name, STATE["spawn_ids"][name]), daemon=True).start()
            else:
                with STATE_LOCK:
                    STATE["last_alive"][name] = time.time()
                    STATE["respawn"][name] = 5
        time.sleep(2)


def api_headers(addr, name=None):
    _, token = read_api_endpoint(name)
    return {"Authorization": "Bearer %s" % token, "Host": addr,
            "Content-Type": "application/json"}


def send_command(line, name=None):
    """Run a console command on a running server; returns (status, output-lines)."""
    addr, _ = read_api_endpoint(name)
    if not addr:
        return 503, []
    host, port = addr.rsplit(":", 1)
    status, _, data, _ = proxy_request("POST", host, int(port), "/api/v1/command",
                                       json.dumps({"line": line}).encode(), api_headers(addr, name))
    try:
        out = json.loads(data)
        return status, (out.get("output") or out.get("lines") or []) if status == 200 else []
    except ValueError:
        return status, []


def apply_toggles(name, spawn_id, timeout=420):
    """Once the server's API is up, push its saved gameplay toggles (gamerules) to it."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        with STATE_LOCK:
            if STATE["spawn_ids"].get(name) != spawn_id:
                return  # the server restarted while we waited; a new thread takes over
        addr, _ = read_api_endpoint(name)
        if addr:
            host, port = addr.rsplit(":", 1)
            status, _, _, _ = proxy_request("GET", host, int(port), "/api/v1/status", None,
                                            api_headers(addr, name))
            if status == 200:
                with STATE_LOCK:
                    toggles = dict(server_state(name).get("toggles") or {})
                for rule, value in toggles.items():
                    send_command("gamerule %s %s" % (rule, "true" if value else "false"), name)
                if toggles:
                    log("%s: applied gameplay toggles: %s" % (name, ", ".join(sorted(toggles))))
                return
        time.sleep(5)


def stop_child(name=None, graceful=True):
    """SIGTERM: horizon-server saves the game, then exits. Waited on by the caller thread."""
    name = name or DASH["active"]
    with STATE_LOCK:
        proc = STATE["children"].get(name)
        if proc is None or name in STATE["stopping"]:
            return
        STATE["stopping"].add(name)
    try:
        try:
            proc.terminate()
        except OSError:
            pass
        if graceful:
            try:
                proc.wait(timeout=SHUTDOWN_GRACE)
            except subprocess.TimeoutExpired:
                log("%s: did not stop in time; killing" % name)
                proc.kill()
        with STATE_LOCK:
            STATE["children"].pop(name, None)
            STATE["stopping"].discard(name)
    finally:
        with STATE_LOCK:
            STATE["stopping"].discard(name)


def run_capture(args, state_key, cwd=None):
    """Run a horizon-server command, capturing output for the dashboard."""
    cwd = cwd or server_dir()
    with STATE_LOCK:
        STATE[state_key] = {"running": True, "returncode": None, "log": []}
    def work():
        lines = []
        try:
            proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, cwd=cwd, text=True, errors="replace")
            for line in proc.stdout:
                lines.append(line.rstrip("\n"))
                with STATE_LOCK:
                    STATE[state_key]["log"] = lines[-500:]
            proc.wait()
            code = proc.returncode
        except Exception as e:  # noqa: BLE001
            lines.append("dashboard error: %s" % e)
            code = -1
        with STATE_LOCK:
            STATE[state_key] = {"running": False, "returncode": code, "log": lines[-500:]}
    threading.Thread(target=work, daemon=True).start()


def run_import(target, delete_after=None):
    """Import a prepared game-files folder, then optionally remove the staging dir."""
    run_capture([horizon_bin(), "--dir", server_dir(), "import-resources", target], "import")
    if delete_after:
        def cleanup():
            while True:
                time.sleep(1)
                with STATE_LOCK:
                    if not STATE["import"]["running"]:
                        break
                shutil.rmtree(delete_after, ignore_errors=True)
                log("removed staging copy at", delete_after)
                return
        threading.Thread(target=cleanup, daemon=True).start()


# ------------------------------------------------------------------- auto-prepare


def java_version_ok():
    java = shutil.which("java")
    if not java:
        return False, "no java on PATH"
    try:
        out = subprocess.run(["java", "-version"], capture_output=True, text=True, timeout=30)
        text = (out.stderr or out.stdout or "")
        match = re.search(r'"(\d+)(?:\.[\d.]+)?"', text)
        major = int(match.group(1)) if match else 0
        return major >= 25, "java reports major version %d" % major
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)


def _dlog(state, line):
    state["log"].append(line)
    state["log"] = state["log"][-400:]
    print("[prepare] " + line, flush=True)


def _pinned_version():
    """The Minecraft version and version-JSON sha1 the current release's research lock pins."""
    try:
        lock = json.load(open(os.path.join(horizon_install_dir(), "current", "research-lock.json")))
        mc = lock.get("minecraft", {})
        return mc.get("version") or MC_VERSION, mc.get("manifest_sha1")
    except (OSError, ValueError, KeyError):
        return MC_VERSION, None


def run_prepare(version_id=MC_VERSION):
    """Download a Minecraft install from Mojang's public CDN and prepare Horizon's game files,
    in the background. One at a time."""
    with STATE_LOCK:
        if STATE["prepare"]["running"]:
            return False
        STATE["prepare"].update(running=True, stage="starting", returncode=None, log=[],
                                files_done=0, files_total=0, bytes_done=0, bytes_total=0,
                                version=version_id)

    prep = STATE["prepare"]  # shared dict; mcfetch updates it directly
    pinned = _pinned_version()
    if version_id == MC_VERSION:
        version_id = pinned[0]  # prepare the exact version this Horizon release was built for

    def work():
        try:
            ok, why = java_version_ok()
            if not ok:
                raise RuntimeError("horizon-prepare needs a Java 25 runtime: " + why)
            free = shutil.disk_usage(HORIZON_HOME).free
            if free < 3 * 1024**3:
                _dlog(prep, "warning: only %.1f GB free — the download and the prepared files "
                            "take a few GB" % (free / 1e9))
            _dlog(prep, "fetching Minecraft %s from Mojang's public download servers" % version_id)
            mcfetch.fetch_minecraft(MC_DIR, version_id, prep, pinned_sha1=pinned[1])
            _dlog(prep, "preparing Horizon's game files with horizon-prepare (runs Java "
                        "exporters; takes a few minutes)")
            with STATE_LOCK:
                prep["stage"] = "preparing"
            args = [os.path.join(horizon_bin_dir(), "horizon-prepare"), "--prepare",
                    "--server-jar", os.path.join(MC_DIR, "server.jar"),
                    "--minecraft-dir", MC_DIR]
            _dlog(prep, "$ " + " ".join(args))
            proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, text=True, errors="replace")
            for line in proc.stdout:
                with STATE_LOCK:
                    _dlog(prep, line.rstrip("\n"))
            proc.wait()
            code = proc.returncode
            if code == 0:
                with STATE_LOCK:
                    prep["stage"] = "done"
                    STATE["respawn"] = {}  # servers waiting on these files retry at once
                _dlog(prep, "game files prepared — starting the server")
            else:
                with STATE_LOCK:
                    prep["stage"] = "failed"
                _dlog(prep, "horizon-prepare failed with code %d — see the log above; you can "
                            "also upload prepared files manually" % code)
            with STATE_LOCK:
                prep["returncode"] = code
        except Exception as e:  # noqa: BLE001
            with STATE_LOCK:
                prep["stage"] = "failed"
                prep["returncode"] = -1
                _dlog(prep, "error: %s" % e)
        finally:
            with STATE_LOCK:
                prep["running"] = False

    threading.Thread(target=work, daemon=True).start()
    return True


def maybe_auto_prepare():
    """Seamless mode: after a first-run init, if no game files are in place, fetch and prepare
    them in the background on our own. Once per container start."""
    if not AUTO_PREPARE or not is_initialized() or find_prepared_resources():
        return
    with STATE_LOCK:
        if STATE["auto_prepare_tried"] or STATE["prepare"]["running"]:
            return
        STATE["auto_prepare_tried"] = True
    log("no prepared game files: downloading Minecraft %s and preparing them "
        "automatically (HORIZON_AUTO_PREPARE=0 to disable)" % MC_VERSION)
    run_prepare(MC_VERSION)


def run_init(params, name=None):
    dir_ = server_dir(name)
    os.makedirs(dir_, exist_ok=True)
    args = [horizon_bin(), "--dir", dir_, "init", "--yes"]
    if params.get("eula"):
        args.append("--eula")
    if params.get("world"):
        args += ["--world", str(params["world"])[:64]]
    if params.get("seed"):
        args += ["--seed", str(params["seed"])[:64]]
    port = params.get("port") or 25565
    try:
        port = int(port)
        if not (0 < port < 65536):
            raise ValueError
    except (TypeError, ValueError):
        port = 25565
    args += ["--port", str(port)]
    if params.get("whitelist", True):
        args.append("--whitelist")
        for name in params.get("players", [])[:20]:
            name = str(name).strip()
            if name:
                args += ["--player", name]
    else:
        args.append("--no-whitelist")
    op = str(params.get("op", "")).strip()
    if op:
        args += ["--op", op]
    if params.get("offline"):
        args.append("--offline")
    log("init:", " ".join(args))
    return run_sync(args, dir_)


def run_sync(args, cwd):
    """Run a quick horizon-server command to completion (server init is file work)."""
    try:
        proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, cwd=cwd, text=True, errors="replace", timeout=120)
        return proc.returncode, proc.stdout.splitlines()[-30:]
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, ["dashboard error: %s" % e]


# ------------------------------------------------------------------- server.toml helpers


def taken_ports(exclude=None):
    """Ports configured across all servers (each parallel server needs its own)."""
    ports = set()
    names = set(DASH["servers"])
    if os.path.isdir(SERVERS_BASE):
        names |= {n for n in os.listdir(SERVERS_BASE)
                  if os.path.isdir(os.path.join(SERVERS_BASE, n)) and not n.startswith(".")}
    for n in names:
        if n != exclude:
            p = server_port(n)
            if p:
                ports.add(p)
    return ports


# ------------------------------------------------------- server import / export

# folders that are rebuilt or shared (game files, backups, logs) — not worth shipping
EXPORT_EXCLUDE = {"backups", "logs", "resources", ".horizon", "cache", "replaced-backups"}


def next_free_port(start=25565):
    used = taken_ports()
    port = start
    while port in used:
        port += 1
    return port


def slugify(name):
    s = re.sub(r"[^a-z0-9-]+", "-", (name or "").lower()).strip("-")
    return s[:24]


def export_server_zip(name):
    """Zip one server (world, settings, icon, player lists — no backups/logs/game files)
    into a temp file; the caller streams and unlinks it."""
    dir_ = server_dir(name)
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip", dir="/tmp")
    tmp.close()
    with zipfile.ZipFile(tmp.name, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
        for root, dirs, files in os.walk(dir_):
            dirs[:] = sorted(d for d in dirs if d not in EXPORT_EXCLUDE)
            for fn in sorted(files):
                p = os.path.join(root, fn)
                arc = os.path.relpath(p, dir_)
                zf.write(p, arc)
    return tmp.name


def inspect_server_zip(zip_path):
    """Look inside an uploaded/dropped zip: does it carry a server, and under which folder
    name? Returns (ok, message, {"world_dir": str|None, "has_toml": bool})."""
    try:
        zf = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile:
        return False, "that file is not a valid zip archive", {}
    with zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
        if not names:
            return False, "the zip is empty", {}
        # if everything sits in one top folder, look past it
        tops = {n.split("/")[0] for n in names}
        prefix = tops.pop() + "/" if len(tops) == 1 and any("/" in n for n in names) else ""
        names = [n[len(prefix):] for n in names]
        has_toml = "server.toml" in names
        has_props = "server.properties" in names
        world_dirs = sorted({n.split("/")[0] for n in names if n.endswith("/level.dat")})
        world_name = None
        if has_toml:
            m = re.search(r'^\s*name\s*=\s*"([^"]+)"', zf.read(prefix + "server.toml").decode(errors="replace"), re.M)
            if m:
                world_name = m.group(1).strip()
        if not world_name and has_props:
            m = re.search(r"^level-name=(.*)$", zf.read(prefix + "server.properties").decode(errors="replace"), re.M)
            if m:
                world_name = m.group(1).strip()
        if not world_name and world_dirs:
            world_name = world_dirs[0]
        if world_name and world_name not in world_dirs:
            world_dirs.append(world_name)
        if not (has_toml or (has_props and world_dirs)):
            return False, ("this zip does not look like a server: it needs server.toml (a Horizon "
                           "export) or a world folder with server.properties (a vanilla server)"), {}
        return True, "", {"world_dir": world_name, "world_dirs": world_dirs,
                           "has_toml": has_toml, "prefix": prefix}


def unpack_server_zip(zip_path, name, eula):
    """Extract a server zip into SERVERS_BASE/<name>, generating server.toml for vanilla
    folders. Returns (ok, message, assigned_port)."""
    ok, msg, info = inspect_server_zip(zip_path)
    if not ok:
        return False, msg, None
    dir_ = server_dir(name)
    os.makedirs(dir_, exist_ok=True)
    try:
        zf = zipfile.ZipFile(zip_path)
        with zf:
            prefix = info["prefix"]
            for zinfolike in zf.infolist():
                rel = zinfolike.filename[len(prefix):] if prefix and zinfolike.filename.startswith(prefix) else zinfolike.filename
                if not rel or rel.endswith("/"):
                    continue
                target = os.path.normpath(os.path.join(dir_, rel))
                if not target.startswith(dir_ + os.sep):
                    continue  # refuse zip paths that escape the folder
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with zf.open(zinfolike) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
        port = next_free_port()
        if not info["has_toml"]:
            # a vanilla server folder: get a valid server.toml from horizon's own init,
            # then point it at the imported world and a free port
            tmpdir = tempfile.mkdtemp(prefix="import-init-", dir="/tmp")
            try:
                init_args = [horizon_bin(), "--dir", tmpdir, "init", "--yes"]
                if eula:
                    init_args.append("--eula")
                proc = subprocess.run(init_args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      text=True, errors="replace", timeout=120)
                if proc.returncode != 0:
                    return False, "could not prepare the imported server: " + proc.stdout[-300:], None
                shutil.copy(os.path.join(tmpdir, "server.toml"), os.path.join(dir_, "server.toml"))
                if not os.path.isfile(os.path.join(dir_, "eula.txt")):
                    shutil.copy(os.path.join(tmpdir, "eula.txt"), os.path.join(dir_, "eula.txt"))
            finally:
                shutil.rmtree(tmpdir, ignore_errors=True)
            set_toml_value("world", "name", '"%s"' % info["world_dir"], name)
            set_toml_value("server", "port", str(port), name)
            # keep the imported world playable: survival defaults unless server.properties said otherwise
            try:
                props = open(os.path.join(dir_, "server.properties")).read()
                m = re.search(r"^gamemode=(.*)$", props, re.M)
                if m and m.group(1).strip() in ("survival", "creative", "adventure", "spectator"):
                    set_toml_value("world", "game_mode", '"%s"' % m.group(1).strip(), name)
                m = re.search(r"^difficulty=(.*)$", props, re.M)
                if m and m.group(1).strip() in ("peaceful", "easy", "normal", "hard"):
                    set_toml_value("world", "difficulty", '"%s"' % m.group(1).strip(), name)
            except OSError:
                pass
        else:
            imported_port = server_port(name)
            if imported_port and imported_port not in taken_ports(exclude=name):
                port = imported_port
            else:
                set_toml_value("server", "port", str(port), name)
        return True, "", port
    except Exception as e:  # noqa: BLE001
        shutil.rmtree(dir_, ignore_errors=True)
        return False, "import failed: %s" % e, None


def register_imported_server(name, port):
    DASH["servers"][name] = {"desired": "stopped", "toggles": {}}
    write_dash_state()


def inbox_server_zips():
    """Zips dropped into the inbox folder that look like a server export."""
    out = []
    try:
        for fn in sorted(os.listdir(INBOX_DIR)):
            if not fn.lower().endswith(".zip"):
                continue
            path = os.path.join(INBOX_DIR, fn)
            try:
                ok, _, _ = inspect_server_zip(path)
            except OSError:
                ok = False
            out.append({"file": fn, "bytes": os.path.getsize(path), "server": ok})
    except OSError:
        pass
    return out


def server_port(name=None):
    try:
        with open(server_toml_path(name)) as f:
            m = re.search(r"^\s*port\s*=\s*(\d+)", f.read(), re.M)
        return int(m.group(1)) if m else 25565
    except OSError:
        return None


def get_low_memory(name=None):
    try:
        with open(server_toml_path(name)) as f:
            m = re.search(r"^\s*low_memory\s*=\s*(true|false)", f.read(), re.M | re.I)
        return m.group(1).lower() == "true" if m else False
    except OSError:
        return False


def set_low_memory(low, name=None):
    """Flip [engine].low_memory in server.toml (the config API refuses engine.* changes)."""
    set_toml_value("engine", "low_memory", "true" if low else "false", name)


def set_toml_value(section, key, value_literal, name=None):
    """Set one key under [section] in server.toml, keeping comments and order
    (same spirit as horizon's own toml_edit writes)."""
    path = server_toml_path(name)
    with open(path) as f:
        text = f.read()
    pattern = re.compile(
        r"(^\[" + re.escape(section) + r"\][^\n]*\n(?:(?!^\[)[^\n]*\n)*?^\s*"
        + re.escape(key) + r"\s*=\s*)([^\n#]*?)(\s*(?:#.*)?)$",
        re.M | re.S)
    new, n = pattern.subn(lambda m: m.group(1) + value_literal + m.group(3), text, count=1)
    if n == 0 and key not in text:
        if re.search(r"^\[" + re.escape(section) + r"\]", text, re.M):
            new = re.sub(r"^(\[" + re.escape(section) + r"\][^\n]*\n)",
                         lambda m: m.group(1) + key + " = " + value_literal + "\n",
                         text, count=1, flags=re.M)
        else:
            new = text.rstrip("\n") + "\n\n[" + section + "]\n" + key + " = " + value_literal + "\n"
    if new != text:
        with open(path, "w") as f:
            f.write(new)
    return new != text


def get_backups_cfg(name=None):
    """[backups] every / keep from server.toml (the source of truth; Horizon's supervisor
    reads them each time)."""
    out = {"every": "0", "keep": 12}
    try:
        with open(server_toml_path(name)) as f:
            text = f.read()
        m = re.search(r'^\s*every\s*=\s*"?"?([^"\n#]*)"?"?', text, re.M)
        if m:
            out["every"] = m.group(1).strip() or "0"
        m = re.search(r"^\s*keep\s*=\s*(\d+)", text, re.M)
        if m:
            out["keep"] = int(m.group(1))
    except OSError:
        pass
    return out


# ------------------------------------------------------------------- motd codes

_MOTD_CODE_CHARS = set("0123456789abcdefklmnorxABCDEFKLMNORX#")


def normalize_motd(text):
    """Accept MOTDs copied from generators like motd.gg: literal § codes, the escaped
    \u00a7 form server.properties uses, and &-codes (&a, &l, …). All become § codes."""
    if not isinstance(text, str):
        return text
    text = re.sub(r"\\u00a7", "§", text, flags=re.I)
    out = []
    for i, ch in enumerate(text):
        if ch == "&" and i + 1 < len(text) and text[i + 1] in _MOTD_CODE_CHARS:
            out.append("§")  # only the & becomes §; the code letter stays (&a -> §a)
        else:
            out.append(ch)
    return "".join(out)


# ------------------------------------------------------------------- proxying


def proxy_request(method, target_host, target_port, path, body, headers, stream_response=False):
    conn = http.client.HTTPConnection(target_host, target_port, timeout=600 if stream_response else 60)
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read() if not stream_response else None
        return resp.status, resp.headers, data, resp if stream_response else None
    except (OSError, http.client.HTTPException) as e:
        return 502, {}, json.dumps({"error": str(e)}).encode(), None


class Handler(BaseHTTPRequestHandler):
    server_version = "horizon-dashboard"
    protocol_version = "HTTP/1.1"

    # -- helpers

    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, status, message):
        self.send_json({"error": message}, status)

    def read_body(self, limit=64 * 1024 * 1024):
        length = int(self.headers.get("Content-Length") or 0)
        if length > limit:
            return None
        return self.rfile.read(length) if length else b""

    def authorized(self):
        if not DASH_PASSWORD:
            return True
        token = ""
        cookie = self.headers.get("Cookie", "")
        m = re.search(r"(?:^|;\s*)dash_session=([^;]+)", cookie)
        if m:
            token = m.group(1)
        expected = hmac.new(b"horizon-dashboard", DASH_PASSWORD.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(token, expected)

    # -- routing

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_PATCH(self):
        self.route("PATCH")

    def do_DELETE(self):
        self.route("DELETE")

    def route(self, method):
        try:
            path = self.path.split("?", 1)[0]
            if path.startswith("/api/dash/"):
                if not self.authorized():
                    return self.send_error_json(401, "sign in first")
                return self.handle_dash(method, path)
            if path.startswith("/api/v1/"):
                if not self.authorized():
                    return self.send_error_json(401, "sign in first")
                return self.proxy_api(method)
            if path.startswith("/panel/"):
                if not self.authorized():
                    return self.send_error_json(401, "sign in first")
                return self.proxy_panel(method, self.path)
            if method == "GET":
                return self.handle_static(path)
            return self.send_error_json(405, "method not allowed")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            try:
                self.send_error_json(500, "dashboard error: %s" % e)
            except OSError:
                pass

    # -- dashboard API

    def handle_dash(self, method, path):
        if method == "GET" and path == "/api/dash/state":
            return self.send_json(self.dash_state())
        if method in ("GET", "POST") and path == "/api/dash/panel-login":
            return self.panel_login()
        if method == "POST" and path == "/api/dash/init":
            return self.handle_init()
        if method == "GET" and path == "/api/dash/init-log":
            with STATE_LOCK:
                return self.send_json(STATE["init"])
        if method == "POST" and path == "/api/dash/import-scan":
            return self.import_scan()
        if method == "POST" and path == "/api/dash/import-upload":
            return self.import_upload()
        if method == "GET" and path == "/api/dash/import-log":
            with STATE_LOCK:
                return self.send_json(STATE["import"])
        if method == "POST" and path == "/api/dash/prepare-auto":
            params = json.loads(self.read_body() or b"{}")
            started = run_prepare(str(params.get("version") or MC_VERSION))
            return self.send_json({"ok": started, "message": "" if started else "a prepare run is already in progress"})
        if method == "GET" and path == "/api/dash/prepare-log":
            with STATE_LOCK:
                return self.send_json(STATE["prepare"])
        if method == "POST" and path == "/api/dash/start":
            return self.server_control("start")
        if method == "POST" and path == "/api/dash/stop":
            return self.server_control("stop")
        if method == "POST" and path == "/api/dash/restart":
            return self.server_control("restart")
        if method == "POST" and path == "/api/dash/playit":
            params = json.loads(self.read_body() or b"{}")
            action = params.get("action")
            if action == "enable":
                secret = str(params.get("secret") or "").strip()
                if secret and not playit.set_secret(secret):
                    return self.send_error_json(400, "that doesn't look like a playit agent secret")
                playit.set_enabled(True)
                save_desired(playit_enabled=True)
                return self.send_json({"ok": True})
            if action == "relink":
                playit.set_enabled(True)
                playit.relink()
                return self.send_json({"ok": True})
            if action == "disable":
                playit.set_enabled(False)
                save_desired(playit_enabled=False)
                return self.send_json({"ok": True})
            if action == "set-secret":
                secret = str(params.get("secret") or "").strip()
                if not playit.set_secret(secret):
                    return self.send_error_json(400, "that doesn't look like a playit agent secret")
                save_desired(playit_enabled=True)
                return self.send_json({"ok": True})
            if action == "reset":
                playit.reset()
                return self.send_json({"ok": True})
            return self.send_error_json(400, "unknown playit action")
        if method == "GET" and path == "/api/dash/playit-log":
            with playit.P_LOCK:
                return self.send_json(dict(playit.P))
        if method == "POST" and path == "/api/dash/login":
            return self.handle_login()
        if method == "GET" and path == "/api/dash/servers":
            return self.send_json(self.servers_info())
        if method == "GET" and path == "/api/dash/servers/inbox-zips":
            return self.send_json({"zips": inbox_server_zips()})
        if method == "GET" and path == "/api/dash/servers/export":
            return self.server_export()
        if method == "POST" and path == "/api/dash/servers/import":
            return self.server_import_upload()
        if method == "POST" and path == "/api/dash/servers/import-inbox":
            return self.server_import_inbox()
        if method == "POST" and path == "/api/dash/servers/create":
            return self.server_create()
        if method == "POST" and path == "/api/dash/servers/switch":
            return self.server_switch()
        if method == "POST" and path == "/api/dash/servers/delete":
            return self.server_delete()
        if method == "POST" and path == "/api/dash/toggles":
            return self.handle_toggles()
        if method == "POST" and path == "/api/dash/memory":
            return self.handle_memory()
        if method == "POST" and path == "/api/dash/autobackup":
            return self.handle_autobackup()
        if path == "/api/dash/icon":
            return self.handle_icon(method)
        return self.send_error_json(404, "no such dashboard endpoint")

    def handle_icon(self, method):
        """The per-server image (server-icon.png). Any size picture is accepted: the
        dashboard scales it to the 64x64 the game shows players before it gets here."""
        path = os.path.join(server_dir(), "server-icon.png")
        if method == "GET":
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                return self.send_error_json(404, "no server image set")
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return self.wfile.write(data)
        if method == "POST":
            params = json.loads(self.read_body(4 * 1024 * 1024) or b"{}")
            image = str(params.get("image") or "")
            if image.startswith("data:image/"):
                image = image.split(",", 1)[-1]
            try:
                data = base64.b64decode(image, validate=True)
            except Exception:  # noqa: BLE001
                return self.send_error_json(400, "that is not an image we could read")
            if not data.startswith(b"\x89PNG"):
                return self.send_error_json(400, "expected a PNG from the image scaler")
            os.makedirs(server_dir(), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
            return self.send_json({"ok": True})
        if method == "DELETE":
            try:
                os.unlink(path)
            except OSError:
                pass
            return self.send_json({"ok": True})
        return self.send_error_json(405, "method not allowed")

    # -- multiple servers

    def server_control(self, action):
        """start/stop/restart a named server (default: the one the dashboard is looking at)."""
        params = json.loads(self.read_body() or b"{}")
        name = str(params.get("name") or DASH["active"])
        if not valid_server_name(name) or not os.path.isdir(server_dir(name)):
            return self.send_error_json(400, "no such server")
        if action == "start":
            if server_port(name) in taken_ports(exclude=name):
                return self.send_error_json(400, "another server already uses port %s — pick a different port in its settings" % server_port(name))
            set_desired(name, "running")
            return self.send_json({"ok": True})
        if action == "stop":
            set_desired(name, "stopped")
            # the API (in the server's own supervisor) saves the world and stops
            status, _, data, _ = self.api_call("POST", "/api/v1/stop", b"{}", name=name)
            if status not in (200, 502, 503):
                return self.send_error_json(status, data.decode(errors="replace"))
            return self.send_json({"ok": True})
        if action == "restart":
            set_desired(name, "running")
            status, _, data, _ = self.api_call("POST", "/api/v1/restart", b"{}", name=name)
            if status == 200 or status in (502, 503):  # 503: not running; the loop starts it
                return self.send_json({"ok": True})
            return self.send_error_json(status, data.decode(errors="replace"))
        return self.send_error_json(400, "unknown action")

    def servers_info(self):
        return {"active": DASH["active"], "servers": self.server_rows()}

    def server_rows(self):
        read_dash_state()
        names = set(DASH["servers"])
        if os.path.isdir(SERVERS_BASE):
            names |= {n for n in os.listdir(SERVERS_BASE)
                      if os.path.isdir(os.path.join(SERVERS_BASE, n)) and not n.startswith(".")}
        rows = []
        for n in sorted(names):
            addr, _ = read_api_endpoint(n)
            sample = None
            if addr:
                host, port = addr.rsplit(":", 1)
                status, _, data, _ = proxy_request("GET", host, int(port), "/api/v1/status", None,
                                                   api_headers(addr, n))
                if status == 200:
                    try:
                        s = json.loads(data)
                        sm = s.get("sample") or {}
                        g = sm.get("game") or {}
                        sample = {
                            "tps": g.get("tps"),
                            "players": len(g["players"]) if isinstance(g.get("players"), list) else g.get("players"),
                            "ram": sm.get("rss_bytes"),
                        }
                    except ValueError:
                        sample = None
            rows.append({
                "name": n,
                "active": n == DASH["active"],
                "initialized": is_initialized(n),
                "desired": server_state(n).get("desired"),
                "running": addr != "",
                "port": server_port(n),
                "sample": sample,
            })
        return rows

    def server_create(self):
        params = json.loads(self.read_body() or b"{}")
        name = str(params.get("name") or "").strip().lower().replace(" ", "-")
        if not valid_server_name(name):
            return self.send_error_json(400, "the name may only use a-z, 0-9 and dashes (1-24 chars)")
        if os.path.exists(server_dir(name)) or name in DASH["servers"]:
            return self.send_error_json(400, "a server named '%s' already exists" % name)
        if not params.get("eula"):
            return self.send_error_json(400, "the Minecraft EULA must be accepted to run a server")
        try:
            port = int(params.get("port") or 25565)
        except (TypeError, ValueError):
            port = 25565
        if not (1024 < port < 65536):
            return self.send_error_json(400, "the port must be between 1025 and 65535")
        if port in taken_ports():
            return self.send_error_json(400, "another server already uses port %d — each parallel server needs its own port" % port)
        code, lines = run_init(params, name)
        if code != 0:
            shutil.rmtree(server_dir(name), ignore_errors=True)
            return self.send_error_json(500, "server creation failed: %s" % ("\n".join(lines[-5:]) or "unknown error"))
        DASH["servers"][name] = {"desired": "stopped", "toggles": {}}
        write_dash_state()
        return self.send_json({"ok": True, "name": name})

    def server_export(self):
        qs = urllib.parse.parse_qs(self.path.split("?", 1)[-1])
        name = (qs.get("name") or [DASH["active"]])[0]
        if not valid_server_name(name) or not is_initialized(name):
            return self.send_error_json(400, "no such server")
        tmp = export_server_zip(name)
        try:
            size = os.path.getsize(tmp)
            stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition",
                             'attachment; filename="%s-server-%s.zip"' % (name, stamp))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with open(tmp, "rb") as f:
                shutil.copyfileobj(f, self.wfile)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def save_upload_temp(self, max_bytes=8 * 1024**3):
        """Stream the request body to a temp file; returns (boundary, tmp_path)."""
        ctype = self.headers.get("Content-Type", "")
        m = re.search(r'boundary="?([^";]+)"?', ctype)
        if "multipart/form-data" not in ctype or not m:
            return None, None
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > max_bytes:
            return None, None
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".upload", dir="/tmp")
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            tmp.write(chunk)
            remaining -= len(chunk)
        tmp.close()
        return m.group(1).encode(), tmp.name

    def server_import_upload(self):
        boundary, tmp_path = self.save_upload_temp()
        if not tmp_path:
            return self.send_error_json(400, "expected a multipart form upload")
        try:
            fields, zip_path = unpack_multipart(self_path=None, body_path=tmp_path, boundary=boundary)
            if not zip_path:
                msg = fields.get("error") or fields.get("upload_error") or "the upload has no zip file part"
                return self.send_error_json(400, msg)
            name = slugify(fields.get("name") or os.path.basename(zip_path).rsplit(".", 1)[0]) or "imported"
            return self.finish_server_import(zip_path, name, fields.get("eula") == "1", delete_zip=zip_path)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def server_import_inbox(self):
        params = json.loads(self.read_body() or b"{}")
        fn = os.path.basename(str(params.get("file") or ""))
        zip_path = os.path.join(INBOX_DIR, fn)
        if not fn.lower().endswith(".zip") or not os.path.isfile(zip_path):
            return self.send_error_json(400, "no such file in the inbox")
        name = slugify(params.get("name") or fn.rsplit(".", 1)[0]) or "imported"
        return self.finish_server_import(zip_path, name, bool(params.get("eula")), delete_zip=False)

    def finish_server_import(self, zip_path, name, eula, delete_zip):
        if not valid_server_name(name):
            return self.send_error_json(400, "the name may only use a-z, 0-9 and dashes (1-24 chars)")
        if os.path.exists(server_dir(name)) or name in DASH["servers"]:
            return self.send_error_json(400, "a server named '%s' already exists" % name)
        ok, msg, port = unpack_server_zip(zip_path, name, eula)
        if delete_zip and zip_path.startswith("/tmp/"):
            try:
                os.unlink(zip_path)
            except OSError:
                pass
        if not ok:
            return self.send_error_json(400, msg)
        register_imported_server(name, port)
        return self.send_json({"ok": True, "name": name, "port": port,
                               "message": "imported as '%s' on port %s — press Start when ready" % (name, port)})

    def server_switch(self):
        """Select which server the dashboard's tabs look at (does not start or stop anything)."""
        params = json.loads(self.read_body() or b"{}")
        name = str(params.get("name") or "")
        if not valid_server_name(name) or not os.path.isdir(server_dir(name)):
            return self.send_error_json(400, "no such server")
        DASH["active"] = name
        write_dash_state()
        return self.send_json({"ok": True, "active": name})

    def server_delete(self):
        params = json.loads(self.read_body() or b"{}")
        name = str(params.get("name") or "")
        if not valid_server_name(name) or not (os.path.isdir(server_dir(name)) or name in DASH["servers"]):
            return self.send_error_json(400, "no such server")
        if read_api_endpoint(name)[0]:
            return self.send_error_json(400, "stop '%s' before deleting it" % name)
        if name == DASH["active"] and len(DASH["servers"]) > 1:
            DASH["active"] = next(n for n in sorted(DASH["servers"]) if n != name)
        shutil.rmtree(server_dir(name), ignore_errors=True)
        DASH["servers"].pop(name, None)
        PANEL_ORIGIN.pop(name, None)
        write_dash_state()
        return self.send_json({"ok": True, "active": DASH["active"]})

    def handle_toggles(self):
        params = json.loads(self.read_body() or b"{}")
        rule = str(params.get("rule") or "")
        value = bool(params.get("value"))
        if rule not in game_rule_defaults:
            return self.send_error_json(400, "unknown gameplay toggle")
        name = DASH["active"]
        server_state(name)["toggles"][rule] = value
        write_dash_state()
        sent = False
        if read_api_endpoint(name)[0]:
            status, lines = send_command("gamerule %s %s" % (rule, "true" if value else "false"), name)
            sent = status == 200
        return self.send_json({"ok": True, "applied_now": sent,
                               "note": "" if sent else "applies when the server starts"})

    def handle_memory(self):
        params = json.loads(self.read_body() or b"{}")
        mode = params.get("mode")
        if mode not in ("auto", "low"):
            return self.send_error_json(400, "mode must be 'auto' or 'low'")
        set_low_memory(mode == "low")
        return self.send_json({"ok": True, "mode": mode,
                               "note": "applies at the next server restart"})

    def handle_autobackup(self):
        params = json.loads(self.read_body() or b"{}")
        every = str(params.get("every") or "0").strip().lower()
        if every != "0" and not re.fullmatch(r"[0-9]+[mhd]", every):
            return self.send_error_json(400, "interval looks wrong — use e.g. 30m, 6h or 1d")
        try:
            keep = max(1, min(int(params.get("keep") or 12), 100))
        except (TypeError, ValueError):
            keep = 12
        # prefer the config API (applies at once); fall back to a direct file write
        status, _, _, _ = self.api_call("PATCH", "/api/v1/config",
                                        json.dumps({"changes": {
                                            "backups.every": every,
                                            "backups.keep": keep}}).encode())
        if status != 200 or every not in get_backups_cfg():
            set_toml_value("backups", "every", '"%s"' % every)
            set_toml_value("backups", "keep", str(keep))
        return self.send_json({"ok": True, "every": every, "keep": keep,
                               "note": "" if status == 200 else "applies at the next server restart"})

    def dash_state(self):
        with STATE_LOCK:
            init = dict(STATE["init"])
        api_addr, _ = read_api_endpoint()
        with playit.P_LOCK:
            pstate = {k: playit.P[k] for k in ("enabled", "running", "claimed", "claim_url", "log")}
        pstate["log"] = pstate["log"][-8:]
        state = {
            "initialized": is_initialized(),
            "active": DASH["active"],
            "release": current_release_tag(),
            "init": init,
            "import": None,
            "resources": find_prepared_resources(),
            "api_address": api_addr,
            "password_required": bool(DASH_PASSWORD),
            "app_version": os.environ.get("APP_VERSION", "dev"),
            "playit": pstate,
            "toggles": dict(server_state().get("toggles") or {}),
            "rules": game_rule_defaults,
            "memory_mode": "low" if get_low_memory() else "auto",
            "servers": self.server_rows(),
            "autobackup": get_backups_cfg(),
        }
        with STATE_LOCK:
            state["import"] = dict(STATE["import"])
        with STATE_LOCK:
            state["prepare"] = dict(STATE["prepare"])
        state["api_up"] = False
        if api_addr:
            try:
                status, _, data, _ = self.api_call("GET", "/api/v1/status")
                state["api_up"] = status == 200
                if status == 200:
                    state["status"] = json.loads(data)
            except Exception:  # noqa: BLE001
                state["api_up"] = False
        return state

    def api_call(self, method, path, body=None, extra_headers=None, stream=False, name=None):
        addr, token = read_api_endpoint(name)
        if not addr:
            return 503, {}, b'{"error": "the server is not running"}', None
        host, port = addr.rsplit(":", 1)
        headers = {
            "Authorization": "Bearer %s" % token,
            "Host": addr,          # the API refuses any other Host
            "Content-Type": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)
        return proxy_request(method, host, int(port), path, body, headers, stream_response=stream)

    def proxy_api(self, method):
        body = self.read_body(16 * 1024 * 1024) if method in ("POST", "PATCH", "DELETE") else None
        if method == "PATCH" and self.path.split("?", 1)[0] == "/api/v1/config" and body:
            # make pasted MOTD generator output (motd.gg and friends) work: & codes and
            # \u00a7 escapes become § codes before the server stores them
            try:
                payload = json.loads(body)
                motd = (payload.get("changes") or {}).get("server.motd")
                if isinstance(motd, str):
                    payload["changes"]["server.motd"] = normalize_motd(motd)
                    body = json.dumps(payload).encode()
            except ValueError:
                pass
        stream = "text/event-stream" in (self.headers.get("Accept") or "")
        status, headers, data, conn = self.api_call(method, self.path, body,
                                                    {"Accept": self.headers.get("Accept", "*/*")},
                                                    stream=stream)
        if conn is not None and status == 200:
            # stream server-sent events straight through
            self.send_response(status)
            self.send_header("Content-Type", headers.get("Content-Type", "text/event-stream"))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            try:
                while True:
                    chunk = conn.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError, http.client.HTTPException):
                pass
            finally:
                conn.close()
            return
        # plain JSON answer
        out_headers = {"Content-Type": headers.get("Content-Type", "application/json")}
        self.send_response(status)
        for k, v in out_headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data or b"")))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if data:
            self.wfile.write(data)

    def panel_login(self):
        status, _, data, _ = self.api_call("POST", "/api/v1/panel/login", b"{}")
        if status != 200:
            return self.send_error_json(status, "could not get a panel login link (is the server running?): %s"
                                        % data.decode(errors="replace"))
        url = json.loads(data).get("url", "")
        # http://127.0.0.1:8130/<path>?<query>  ->  /panel/<path>?<query>  (our proxy sets the Host)
        rest = url.split("://", 1)[-1]
        slash = rest.find("/")
        if slash > 0:
            PANEL_ORIGIN[DASH["active"]] = rest[:slash]
        self.send_json({"url": "/panel" + (rest[slash:] if slash >= 0 else "/")})

    def proxy_panel(self, method, path):
        # the panel address comes from the server's last login link; fall back to the default bind
        origin = PANEL_ORIGIN.get(DASH["active"]) or "127.0.0.1:8130"
        host, port = origin.rsplit(":", 1)
        body = self.read_body(16 * 1024 * 1024) if method in ("POST", "PATCH", "DELETE") else None
        headers = {"Host": origin}  # the panel refuses any other Host
        for h in ("Content-Type", "Accept", "Cookie", "Origin", "Referer"):
            if self.headers.get(h):
                headers[h] = self.headers[h]
        status, rh, data, conn = proxy_request(method, host, int(port), path[len("/panel"):], body,
                                               headers, stream_response=True)
        if conn is None:
            return self.send_error_json(status, data.decode(errors="replace"))
        self.send_response(status)
        for k in ("Content-Type", "Location", "Set-Cookie"):
            v = rh.get(k)
            if v:
                self.send_header(k, v)
        # stream to the end of the response and close: no framing games
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        try:
            while True:
                chunk = conn.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError, http.client.HTTPException):
            pass
        finally:
            conn.close()

    def handle_login(self):
        body = json.loads(self.read_body() or b"{}")
        if not DASH_PASSWORD:
            return self.send_json({"ok": True})
        if hmac.compare_digest(str(body.get("password", "")), DASH_PASSWORD):
            token = hmac.new(b"horizon-dashboard", DASH_PASSWORD.encode(), hashlib.sha256).hexdigest()
            self.send_response(200)
            self.send_header("Set-Cookie", "dash_session=%s; Path=/; HttpOnly; SameSite=Lax" % token)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok": true}')
        else:
            self.send_error_json(401, "wrong password")

    def handle_init(self):
        if not is_initialized():
            params = json.loads(self.read_body() or b"{}")
            if not params.get("eula"):
                return self.send_error_json(400, "the Minecraft EULA must be accepted to run a server")
            code, lines = run_init(params)
            with STATE_LOCK:
                STATE["init"] = {"running": False, "returncode": code, "log": lines}
            if code != 0:
                return self.send_error_json(500, "server creation failed: " + "\n".join(lines[-3:]))
        return self.send_json({"ok": True})

    # -- game files

    def import_scan(self):
        found = find_prepared_resources()
        if not found:
            return self.send_json({"ok": False, "message": "no folder with prepared game files (registries.json) "
                                  "found under %s or %s" % (os.path.join(server_dir(), "resources"), INBOX_DIR)})
        run_capture([horizon_bin(), "--dir", server_dir(), "import-resources", found[0]], "import")
        return self.send_json({"ok": True, "message": "importing %s" % found[0]})

    def import_upload(self):
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            return self.send_error_json(400, "expected a multipart zip upload")
        boundary = None
        m = re.search(r'boundary="?([^";]+)"?', ctype)
        if m:
            boundary = m.group(1).encode()
        if not boundary:
            return self.send_error_json(400, "multipart boundary missing")

        length = int(self.headers.get("Content-Length") or 0)
        if length > 4 * 1024 * 1024 * 1024:
            return self.send_error_json(400, "upload too large")
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".upload", dir="/tmp")
        try:
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                tmp.write(chunk)
                remaining -= len(chunk)
            tmp.close()

            ok, result = extract_prepared_zip(tmp.name, boundary)
            if not ok:
                return self.send_error_json(400, result)
            run_import(result, delete_after=os.path.dirname(result))
            return self.send_json({"ok": True, "message": "importing uploaded files from %s" % result})
        finally:
            os.unlink(tmp.name)

    # -- static

    def handle_static(self, path):
        if path in ("/", "/index.html"):
            fname = "index.html"
        elif re.fullmatch(r"/[A-Za-z0-9_.-]+", path or ""):
            fname = path[1:]
        else:
            fname = ""
        fpath = os.path.join(STATIC_DIR, fname) if fname else ""
        if not fpath or not os.path.isfile(fpath):
            return self.send_error_json(404, "not found")
        ctype = "text/html" if fpath.endswith(".html") else "application/octet-stream"
        if fpath.endswith(".svg"):
            ctype = "image/svg+xml"
        with open(fpath, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):  # keep the container log quiet
        pass


PANEL_ORIGIN = {}   # server name -> panel "127.0.0.1:PORT" from its last login link


# ------------------------------------------------------------- zip extraction


def unpack_multipart(self_path=None, body_path=None, boundary=None):
    """Walk a saved multipart body: small form fields come back as a dict, the first
    file part (a zip) is streamed to its own temp file. Returns (fields, zip_path|None)."""
    fields = {}
    zip_path = None
    f = open(body_path, "rb")
    mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
    try:
        start_marker = b"--" + boundary
        if mm[:len(start_marker)] != start_marker:
            return {"error": "not a valid multipart upload"}, None
        delim = b"\r\n--" + boundary
        pos = len(start_marker)
        while True:
            head_end = mm.find(b"\r\n\r\n", pos)
            if head_end < 0:
                break
            headers = mm[pos:head_end].decode(errors="replace").lower()
            content_start = head_end + 4
            next_delim = mm.find(delim, content_start)
            if next_delim < 0:
                break
            fn_m = re.search(r'filename="([^"]*)"', headers)
            name_m = re.search(r'name="([^"]*)"', headers)
            if fn_m:
                # stream the file part out in chunks (it can be gigabytes)
                suffix = ".zip" if fn_m.group(1).lower().endswith(".zip") else ".upload"
                out = tempfile.NamedTemporaryFile(delete=False, suffix=suffix, dir="/tmp")
                cursor = content_start
                while cursor < next_delim:
                    out.write(mm[cursor:min(cursor + 1024 * 1024, next_delim)])
                    cursor += 1024 * 1024
                out.close()
                zip_path = out.name
                if not fn_m.group(1).lower().endswith(".zip"):
                    os.unlink(zip_path)
                    zip_path = None
                    fields["upload_error"] = "please upload a .zip file"
            elif name_m:
                fields[name_m.group(1)] = mm[content_start:next_delim].decode(errors="replace").strip()
            pos = next_delim + len(delim)
            if mm[pos:pos + 2] == b"--":
                break
            pos += 2  # skip \r\n before the next part's headers
        return fields, zip_path
    finally:
        mm.close()
        f.close()


def extract_prepared_zip(zip_path, boundary):
    """Stream one file part out of the saved multipart body, then unpack it safely."""
    delim = b"\r\n--" + boundary
    f = open(zip_path, "rb")
    mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
    try:
        # body = "--<boundary>\r\n<headers>\r\n\r\n<content>\r\n--<boundary>--"
        if mm[:len(boundary) + 2] != b"--" + boundary:
            return False, "not a valid multipart upload"
        line_end = mm.find(b"\r\n")
        head_start = line_end + 2
        head_end = mm.find(b"\r\n\r\n", head_start)
        if head_end < 0:
            return False, "malformed multipart upload"
        content_start = head_end + 4
        content_end = mm.rfind(delim)
        if content_end <= content_start:
            return False, "empty upload"
        content = mm[content_start:content_end]

        # figure out the filename from the part headers
        headers = mm[head_start:head_end].decode(errors="replace").lower()
        fname_m = re.search(r'filename="([^"]*)"', headers)
        zip_name = fname_m.group(1) if fname_m else "game-files.zip"
        if not zip_name.lower().endswith(".zip"):
            return False, "please upload a .zip of your prepared 26.3 folder"

        out_path = os.path.join("/tmp", "upload-%d.zip" % int(time.time()))
        with open(out_path, "wb") as out:
            out.write(content)

        # find where registries.json lives inside the zip
        try:
            zf = zipfile.ZipFile(out_path)
        except zipfile.BadZipFile:
            os.unlink(out_path)
            return False, "that file is not a valid zip archive"
        with zf:
            names = zf.namelist()
            reg = [n for n in names if n.endswith("/registries.json") or n == "registries.json"]
            if not reg:
                zf.close()
                os.unlink(out_path)
                return False, ("the zip has no registries.json: it should be a zip of the prepared "
                               "26.3 folder (from horizon-prepare --prepare on your own computer)")
            top = os.path.dirname(reg[0])
            dest = os.path.join(server_dir(), "resources", "upload-%d" % int(time.time()))
            os.makedirs(dest, exist_ok=True)
            for info in zf.infolist():
                name = info.filename
                if name.endswith("/"):
                    continue
                target = os.path.normpath(os.path.join(dest, name))
                if not target.startswith(dest + os.sep):
                    continue  # refuse paths outside resources/
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as out2:
                    shutil.copyfileobj(src, out2)
        return True, (os.path.join(dest, *top.split("/")) if top else dest)
    finally:
        mm.close()
        f.close()


# ------------------------------------------------------------------------ main


def handle_sigterm(signum, frame):
    log("SIGTERM: stopping the running servers cleanly (saves the worlds)")
    with STATE_LOCK:
        running = [n for n, p in STATE["children"].items() if p.poll() is None]
    for n in running:
        stop_child(n, graceful=False)  # SIGTERM each; horizon-server saves and exits
    for n in running:
        try:
            STATE["children"].get(n).wait(timeout=SHUTDOWN_GRACE)
        except (subprocess.TimeoutExpired, OSError):
            pass
    sys.exit(0)


def main():
    signal.signal(signal.SIGTERM, handle_sigterm)
    signal.signal(signal.SIGINT, handle_sigterm)
    seed_horizon_home()
    migrate_servers()
    playit_enabled = load_desired()
    playit.boot(playit_enabled)
    threading.Thread(target=supervisor_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", DASH_PORT), Handler)
    log("dashboard listening on 0.0.0.0:%s (Horizon %s)" % (DASH_PORT, current_release_tag()))
    server.serve_forever()


if __name__ == "__main__":
    main()
