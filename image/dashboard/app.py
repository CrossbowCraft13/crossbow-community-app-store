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
import urllib.request
import zipfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import mcfetch
import playit

HORIZON_HOME = os.environ.get("HORIZON_HOME", "/horizon")
SEED_DIR = os.environ.get("HORIZON_SEED_DIR", "/seed")
SERVER_DIR = os.environ.get("HORIZON_SERVER_DIR", "/data/server")
INBOX_DIR = os.environ.get("HORIZON_INBOX_DIR", "/data/inbox")
MC_DIR = os.environ.get("HORIZON_MC_DIR", os.path.join(HORIZON_HOME, "minecraft"))
MC_VERSION = os.environ.get("HORIZON_MC_VERSION", "26.3")
AUTO_PREPARE = os.environ.get("HORIZON_AUTO_PREPARE", "1") != "0"
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
DASH_PORT = int(os.environ.get("DASH_PORT", "3000"))
DASH_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")  # optional; Umbrel auth is in front

SHUTDOWN_GRACE = 190  # horizon-server saves the world on SIGTERM; upstream suggests --stop-timeout 180

STATE = {
    "child": None,            # subprocess.Popen of `horizon-server run`
    "desired": "running",     # "running" | "stopped": what the user asked for (persisted)
    "respawn_delay": 5,
    "supervisor_exit": None,  # how the last child ended
    "init": {"running": False, "returncode": None, "log": []},
    "import": {"running": False, "returncode": None, "log": []},
    "prepare": {"running": False, "stage": "", "log": [], "version": "", "returncode": None,
                "files_done": 0, "files_total": 0, "bytes_done": 0, "bytes_total": 0},
    "auto_prepare_tried": False,
}
STATE_LOCK = threading.Lock()

DASH_STATE_PATH = os.path.join(SERVER_DIR, ".dashboard.json")


def load_desired():
    """The user's last start/stop choice (and tunnel choice) survive container restarts."""
    try:
        with open(DASH_STATE_PATH) as f:
            data = json.load(f)
        want = data.get("desired")
        if want in ("running", "stopped"):
            STATE["desired"] = want
        return bool(data.get("playit_enabled"))
    except (OSError, ValueError):
        return False


def save_desired(playit_enabled=None):
    try:
        data = {}
        if os.path.isfile(DASH_STATE_PATH):
            data = json.load(open(DASH_STATE_PATH))
        data["desired"] = STATE["desired"]
        if playit_enabled is not None:
            data["playit_enabled"] = playit_enabled
        with open(DASH_STATE_PATH, "w") as f:
            json.dump(data, f)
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
    os.makedirs(SERVER_DIR, exist_ok=True)
    os.makedirs(INBOX_DIR, exist_ok=True)


def horizon_bin():
    return os.path.join(horizon_bin_dir(), "horizon-server")


def current_release_tag():
    current = os.path.join(horizon_install_dir(), "current")
    try:
        return os.path.basename(os.path.realpath(current))
    except OSError:
        return ""


# ------------------------------------------------------------------- process mgmt


def server_toml_path():
    return os.path.join(SERVER_DIR, "server.toml")


def is_initialized():
    return os.path.isfile(server_toml_path())


def find_prepared_resources():
    """Places a prepared game-files folder (with registries.json) may live."""
    found = []
    candidates = [
        INBOX_DIR,
        os.path.join(SERVER_DIR, "resources"),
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


def read_api_endpoint():
    """The running supervisor writes .horizon/api.json: {"address": "127.0.0.1:N", "token": "..."}."""
    path = os.path.join(SERVER_DIR, ".horizon", "api.json")
    try:
        with open(path) as f:
            data = json.load(f)
        return data.get("address", ""), data.get("token", "")
    except (OSError, ValueError):
        return "", ""


def spawn_server():
    cmd = [horizon_bin(), "--dir", SERVER_DIR, "run"]
    log("starting:", " ".join(cmd))
    os.makedirs(os.path.join(SERVER_DIR, "logs"), exist_ok=True)
    out = open(os.path.join(SERVER_DIR, "logs", "console.log"), "ab")
    proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=SERVER_DIR)
    with STATE_LOCK:
        STATE["child"] = proc
    return proc


def supervisor_loop():
    """Keep `horizon-server run` up unless the user asked for it to stay down."""
    while True:
        maybe_auto_prepare()
        with STATE_LOCK:
            want = STATE["desired"] == "running"
            proc = STATE["child"]
        if want and proc is None:
            if not is_initialized():
                time.sleep(2)
                continue
            proc = spawn_server()
            with STATE_LOCK:
                STATE["respawn_delay"] = 5
        if proc is not None:
            code = proc.poll()
            if code is None:
                with STATE_LOCK:
                    STATE["respawn_delay"] = 5  # it came up: reset the backoff
            else:
                with STATE_LOCK:
                    STATE["child"] = None
                    STATE["supervisor_exit"] = code
                    proc = None
                log("horizon-server exited with", code)
                if want and code != 0:
                    with STATE_LOCK:
                        # back off when the server keeps refusing to start (e.g. no game files yet)
                        STATE["respawn_delay"] = min(STATE.get("respawn_delay", 5) * 2, 60)
                        delay = STATE["respawn_delay"]
                    log("respawning in %d s" % delay)
                    time.sleep(delay)
                continue
        time.sleep(1)


def stop_child():
    with STATE_LOCK:
        proc = STATE["child"]
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()  # SIGTERM: horizon-server saves the game, then exits
    except OSError:
        return
    try:
        proc.wait(timeout=SHUTDOWN_GRACE)
    except subprocess.TimeoutExpired:
        log("horizon-server did not stop in time; killing")
        proc.kill()


def run_capture(args, state_key):
    """Run a horizon-server command, capturing output for the dashboard."""
    with STATE_LOCK:
        STATE[state_key] = {"running": True, "returncode": None, "log": []}
    def work():
        lines = []
        try:
            proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, cwd=SERVER_DIR, text=True, errors="replace")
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
    run_capture([horizon_bin(), "--dir", SERVER_DIR, "import-resources", target], "import")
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
                    STATE["respawn_delay"] = 5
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


def run_init(params):
    args = [horizon_bin(), "--dir", SERVER_DIR, "init", "--yes"]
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
    run_capture(args, "init")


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
            with STATE_LOCK:
                STATE["desired"] = "running"
                STATE["respawn_delay"] = 5
            save_desired()
            return self.send_json({"ok": True})
        if method == "POST" and path == "/api/dash/stop":
            with STATE_LOCK:
                STATE["desired"] = "stopped"
            save_desired()
            # the API (in the supervisor) saves the world and stops; it exits when done
            status, _, data, _ = self.api_call("POST", "/api/v1/stop", b"{}")
            if status != 200 and status not in (502, 503):
                return self.send_error_json(status, data.decode(errors="replace"))
            return self.send_json({"ok": True})
        if method == "POST" and path == "/api/dash/restart":
            with STATE_LOCK:
                STATE["desired"] = "running"
                STATE["respawn_delay"] = 5
            save_desired()
            status, _, data, _ = self.api_call("POST", "/api/v1/restart", b"{}")
            if status == 200 or status in (502, 503):  # 503: the supervisor is down; the loop starts it
                return self.send_json({"ok": True})
            return self.send_error_json(status, data.decode(errors="replace"))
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
        return self.send_error_json(404, "no such dashboard endpoint")

    def dash_state(self):
        with STATE_LOCK:
            child = STATE["child"]
            init = dict(STATE["init"])
            supervisor_exit = STATE["supervisor_exit"]
        api_addr, _ = read_api_endpoint()
        with playit.P_LOCK:
            pstate = {k: playit.P[k] for k in ("enabled", "running", "claimed", "claim_url", "log")}
        pstate["log"] = pstate["log"][-8:]
        state = {
            "initialized": is_initialized(),
            "release": current_release_tag(),
            "init": init,
            "import": None,
            "resources": find_prepared_resources(),
            "api_address": api_addr,
            "supervisor_exit": supervisor_exit,
            "password_required": bool(DASH_PASSWORD),
            "playit": pstate,
        }
        with STATE_LOCK:
            state["import"] = dict(STATE["import"])
        state["supervisor_alive"] = child is not None and child.poll() is None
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

    def api_call(self, method, path, body=None, extra_headers=None, stream=False):
        addr, token = read_api_endpoint()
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
            PANEL_ORIGIN["origin"] = rest[:slash]
        self.send_json({"url": "/panel" + (rest[slash:] if slash >= 0 else "/")})

    def proxy_panel(self, method, path):
        # the panel address comes from the last login link; fall back to the default bind
        origin = PANEL_ORIGIN.get("origin") or "127.0.0.1:8130"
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
            run_init(params)
        return self.send_json({"ok": True})

    # -- game files

    def import_scan(self):
        found = find_prepared_resources()
        if not found:
            return self.send_json({"ok": False, "message": "no folder with prepared game files (registries.json) "
                                  "found under %s or %s" % (os.path.join(SERVER_DIR, "resources"), INBOX_DIR)})
        run_capture([horizon_bin(), "--dir", SERVER_DIR, "import-resources", found[0]], "import")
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


PANEL_ORIGIN = {"origin": None}


# ------------------------------------------------------------- zip extraction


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
            dest = os.path.join(SERVER_DIR, "resources", "upload-%d" % int(time.time()))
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
    log("SIGTERM: stopping the server cleanly (saves the world)")
    with STATE_LOCK:
        STATE["desired"] = "stopped"
    stop_child()
    sys.exit(0)


def main():
    signal.signal(signal.SIGTERM, handle_sigterm)
    signal.signal(signal.SIGINT, handle_sigterm)
    seed_horizon_home()
    playit_enabled = load_desired()
    playit.boot(playit_enabled)
    threading.Thread(target=supervisor_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", DASH_PORT), Handler)
    log("dashboard listening on 0.0.0.0:%s (Horizon %s)" % (DASH_PORT, current_release_tag()))
    server.serve_forever()


if __name__ == "__main__":
    main()
