#!/usr/bin/env python3
"""Fetch a Minecraft: Java Edition install (launcher layout) from Mojang's public CDN.

Downloads what `horizon-prepare --prepare --minecraft-dir` needs:
  versions/<id>/<id>.json + <id>.jar (the client), libraries/, assets/.
Everything comes from Mojang's own distribution points (piston-meta, piston-data,
libraries.minecraft.net, resources.download.minecraft.net) with sha1 verification,
the way the official launcher fetches them. Resumable: files whose sha1 already
matches are skipped, so an interrupted run just continues.
"""

import concurrent.futures as futures
import hashlib
import json
import os
import threading
import urllib.request
import urllib.error

MANIFEST_URL = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
ASSET_BASE = "https://resources.download.minecraft.net"
USER_AGENT = "horizon-server-docker-dashboard/1.0"

CHUNK = 256 * 1024


class FetchError(Exception):
    pass


def _log(state, line):
    state["log"].append(line)
    state["log"] = state["log"][-400:]
    print("[mcfetch] " + line, flush=True)


def _http(url, sha1=None, dest=None, tries=3):
    """GET a URL, optionally sha1-verified, optionally to a file (atomic)."""
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=60) as resp:
                if dest is None:
                    data = resp.read()
                    if sha1 and hashlib.sha1(data).hexdigest() != sha1:
                        raise FetchError("sha1 mismatch for %s" % url)
                    return data
                tmp = dest + ".part"
                h = hashlib.sha1()
                with open(tmp, "wb") as f:
                    while True:
                        chunk = resp.read(CHUNK)
                        if not chunk:
                            break
                        f.write(chunk)
                        h.update(chunk)
                if sha1 and h.hexdigest() != sha1:
                    os.unlink(tmp)
                    raise FetchError("sha1 mismatch for %s" % url)
                os.replace(tmp, dest)
                return None
        except Exception as e:  # noqa: BLE001
            last = e
    raise FetchError("%s: %s" % (url, last))


def _wanted(lib, os_name="linux"):
    """Mojang's library rules, the launcher's logic in miniature."""
    rules = lib.get("rules")
    if not rules:
        return True
    allowed = False
    for rule in rules:
        match = True
        os_rule = rule.get("os")
        if os_rule:
            match = os_rule.get("name") == os_name
        if rule["action"] == "allow" and match:
            allowed = True
        elif rule["action"] == "disallow" and match:
            return False
    return allowed


def _version_json(version_id, pinned_sha1=None):
    """The version JSON, exactly the one Horizon's research lock pins (Mojang republishes old
    version JSONs; horizon-prepare verifies the sha1)."""
    if pinned_sha1:
        return json.loads(_http(
            "https://piston-meta.mojang.com/v1/packages/%s/%s.json" % (pinned_sha1, version_id),
            sha1=pinned_sha1).decode()), version_id
    manifest = json.loads(_http(MANIFEST_URL).decode())
    entry = next((v for v in manifest["versions"] if v["id"] == version_id), None)
    if entry is None:
        entry = next((v for v in manifest["versions"] if v["id"].startswith(version_id)), None)
        if entry is None:
            entry = next(v for v in manifest["versions"] if v["id"] == manifest["latest"]["release"])
        version_id = entry["id"]
    return json.loads(_http(entry["url"], sha1=entry.get("sha1")).decode()), version_id


def fetch_minecraft(mc_dir, version_id, state, pinned_sha1=None, workers=24):
    """Build a launcher-layout install of `version_id` under mc_dir. Returns the version id used."""
    os.makedirs(mc_dir, exist_ok=True)
    state.update(running=True, stage="version list", files_done=0, files_total=0, bytes_done=0)

    vjson, version_id = _version_json(version_id, pinned_sha1)
    state["version"] = version_id
    vdir = os.path.join(mc_dir, "versions", version_id)
    os.makedirs(vdir, exist_ok=True)

    # jobs: (url, dest, sha1, size)
    jobs = []

    vjson_path = os.path.join(vdir, "%s.json" % version_id)
    with open(vjson_path, "w") as f:
        json.dump(vjson, f)

    client = vjson.get("downloads", {}).get("client", {})
    if client.get("url"):
        jobs.append((client["url"], os.path.join(vdir, "%s.jar" % version_id),
                     client.get("sha1"), client.get("size", 0)))
    server = vjson.get("downloads", {}).get("server", {})
    if server.get("url"):
        jobs.append((server["url"], os.path.join(mc_dir, "server.jar"),
                     server.get("sha1"), server.get("size", 0)))
    else:
        raise FetchError("Mojang's %s JSON lists no server download" % version_id)

    lib_root = os.path.join(mc_dir, "libraries")
    for lib in vjson.get("libraries", []):
        if not _wanted(lib):
            continue
        artifact = lib.get("downloads", {}).get("artifact")
        if artifact and artifact.get("url"):
            jobs.append((artifact["url"], os.path.join(lib_root, artifact["path"]),
                         artifact.get("sha1"), artifact.get("size", 0)))

    ai = vjson.get("assetIndex", {})
    if ai.get("url"):
        idx_path = os.path.join(mc_dir, "assets", "indexes", "%s.json" % ai.get("id", version_id))
        os.makedirs(os.path.dirname(idx_path), exist_ok=True)
        if not (os.path.isfile(idx_path) and
                hashlib.sha1(open(idx_path, "rb").read()).hexdigest() == ai.get("sha1")):
            _log(state, "downloading the asset index")
            data = _http(ai["url"], sha1=ai.get("sha1"))
            with open(idx_path, "wb") as f:
                f.write(data)
        index = json.load(open(idx_path))
        obj_root = os.path.join(mc_dir, "assets", "objects")
        for _, obj in index.get("objects", {}).items():
            h = obj["hash"]
            dest = os.path.join(obj_root, h[:2], h)
            jobs.append(("%s/%s/%s" % (ASSET_BASE, h[:2], h), dest, h, obj.get("size", 0)))

    state["files_total"] = len(jobs)
    state["bytes_total"] = sum(j[3] or 0 for j in jobs)
    _log(state, "%d files to fetch (%.0f MB)" % (len(jobs), state["bytes_total"] / 1e6))

    lock = threading.Lock()

    def done_one(size):
        with lock:
            state["files_done"] += 1
            state["bytes_done"] += size or 0

    def job(job_tuple):
        url, dest, sha, size = job_tuple
        if os.path.isfile(dest):
            h = hashlib.sha1()
            with open(dest, "rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
            if not sha or h.hexdigest() == sha:
                done_one(size)
                return
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        _http(url, sha1=sha, dest=dest)
        done_one(size)

    errors = []
    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for future in futures.as_completed({pool.submit(job, j): j for j in jobs}):
            try:
                future.result()
            except Exception as e:  # noqa: BLE001
                errors.append(str(e))
                if len(errors) <= 5:
                    _log(state, "failed: %s" % e)
    if errors:
        raise FetchError("%d downloads failed (network?); the run is resumable — try again" % len(errors))

    state["stage"] = "downloaded"
    _log(state, "downloaded %s to %s" % (version_id, mc_dir))
    return version_id
