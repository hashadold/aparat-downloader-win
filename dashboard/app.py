"""Aparat downloader dashboard - local web UI.

Run:  python app.py        (opens http://127.0.0.1:8765)
"""
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from datetime import datetime
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_from_directory

import aparat_core as core

FROZEN = bool(getattr(sys, "frozen", False))  # True inside the packaged Windows .exe (PyInstaller)
BASE = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
RES = Path(getattr(sys, "_MEIPASS", BASE))  # bundled read-only files (static/)
if FROZEN:  # installed app: keep user data out of the program folder
    DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "AparatDownloader" / "data"
else:
    DATA_DIR = BASE / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA_DIR / "state.json"
HOST, PORT = "127.0.0.1", 8765  # local only: never exposed to the network
MAX_WORKERS = 4
ID_RE = re.compile(r"^[\w-]+$")
ALLOWED_QUALITIES = {0, 240, 360, 480, 720, 1080}

DEFAULT_SETTINGS = {
    "download_dir": str(Path.home() / "Videos" / "Aparat") if FROZEN else "downloads", "parallel": 2, "min_size_mb": 3, "default_quality": 720,
    "speed_limit_kbps": 0,  # per download, 0 = unlimited
    "schedule_enabled": False, "schedule_start": 0, "schedule_end": 6,  # allowed hours [start, end)
}

LOCK = threading.RLock()
COND = threading.Condition(LOCK)
STATE = {"jobs": [], "settings": dict(DEFAULT_SETTINGS)}
Q = queue.Queue()
CANCEL = set()  # (job_id, video_id) pairs asked to stop
RUNTIME = {"paused": False, "active": 0}

if (BASE / "ffmpeg.exe").exists():  # optional: ffmpeg next to the exe enables the HLS fallback
    core.FFMPEG_LOCATION = str(BASE)

app = Flask(__name__, static_folder=str(RES / "static"), static_url_path="/static")
logging.getLogger("werkzeug").setLevel(logging.WARNING)


# ------------------------------------------------------------------ storage --
def save():
    with LOCK:
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(STATE, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(STATE_FILE)


def load():
    if not STATE_FILE.exists():
        return
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    STATE["settings"].update(data.get("settings", {}))
    STATE["jobs"] = data.get("jobs", [])
    for job in STATE["jobs"]:  # anything that was running when the app closed is marked interrupted
        for v in job["videos"]:
            if v["status"] in ("queued", "capturing", "downloading"):
                v.update(status="cancelled", error="Interrupted (app was closed)", speed=0, eta=None)


def dl_root():
    p = Path(STATE["settings"]["download_dir"])
    if not p.is_absolute():
        p = BASE / p
    p.mkdir(parents=True, exist_ok=True)
    return p


def find_job(jid):
    return next((j for j in STATE["jobs"] if j["id"] == jid), None)


def find_video(job, vid):
    return next((v for v in job["videos"] if v["id"] == vid), None)


def fresh_video(v, prefix=""):
    return {
        "id": v["id"],
        "url": f"https://www.aparat.com/v/{v['id']}",
        "title": (v.get("title") or "")[:200],
        "prefix": prefix,
        "status": "queued",
        "phase": "",
        "pct": 0,
        "done": 0,
        "total": 0,
        "speed": 0,
        "eta": None,
        "size": 0,
        "file": "",
        "error": "",
        "quality": None,
        "skipped": False,
    }


def reset_for_retry(v):
    v.update(status="queued", phase="", pct=0, done=0, total=0, speed=0, eta=None, error="")


# ----------------------------------------------------------------- security --
@app.before_request
def guard():
    """Block DNS-rebinding (Host check) and cross-site POSTs (custom header forces a CORS preflight)."""
    host = (request.host or "").split(":")[0].lower()
    if host not in ("127.0.0.1", "localhost"):
        abort(403)
    if request.method not in ("GET", "HEAD") and request.headers.get("X-Dash") != "1":
        abort(403)


def in_window(now_hour=None):
    s = STATE["settings"]
    if not s.get("schedule_enabled"):
        return True
    h = datetime.now().hour if now_hour is None else now_hour
    a, b = int(s.get("schedule_start", 0)), int(s.get("schedule_end", 0))
    if a == b:
        return True
    return (a <= h < b) if a < b else (h >= a or h < b)  # a > b means the window crosses midnight


# ------------------------------------------------------------------ workers --
def process(jid, vid):
    with LOCK:
        job = find_job(jid)
        v = find_video(job, vid) if job else None
        if not v or v["status"] != "queued":
            return
        v.update(status="capturing", phase="starting", error="", pct=0, speed=0, eta=None)
        folder = dl_root() / job["folder"]
        quality = job["quality"]
        min_mb = STATE["settings"]["min_size_mb"]
        rate = int(STATE["settings"].get("speed_limit_kbps", 0)) * 1024
        vdata = {"id": v["id"], "url": v["url"], "title": v["title"], "prefix": v["prefix"]}
        root = dl_root()

    def on_progress(p):
        with LOCK:
            v.update(p)
            v["status"] = "capturing" if p.get("phase") == "capturing" else "downloading"

    def should_cancel():
        return (jid, vid) in CANCEL

    try:
        res = core.download_video(vdata, folder, quality, min_mb, on_progress, should_cancel, rate)
        try:
            rel = str(res["file"].relative_to(root)).replace("\\", "/")
        except ValueError:
            rel = job["folder"] + "/" + res["file"].name
        with LOCK:
            v.update(
                status="done", phase="", pct=100, speed=0, eta=None, size=res["size"], file=rel,
                skipped=res["skipped"], error="",
            )
            if res.get("quality"):
                v["quality"] = res["quality"]
    except core.Cancelled:
        with LOCK:
            v.update(status="cancelled", phase="", speed=0, eta=None, error="")
    except Exception as exc:  # noqa: BLE001
        with LOCK:
            v.update(status="error", phase="", speed=0, eta=None, error=str(exc)[:300])
    finally:
        CANCEL.discard((jid, vid))
        save()


def worker():
    while True:
        jid, vid = Q.get()
        with COND:
            while RUNTIME["paused"] or RUNTIME["active"] >= STATE["settings"]["parallel"] or not in_window():
                COND.wait(0.5)
            RUNTIME["active"] += 1
        try:
            process(jid, vid)
        finally:
            with COND:
                RUNTIME["active"] -= 1
                COND.notify_all()


def enqueue(job, only_failed=False):
    for v in job["videos"]:
        if only_failed and v["status"] not in ("error", "cancelled"):
            continue
        if only_failed:
            CANCEL.discard((job["id"], v["id"]))
            reset_for_retry(v)
        if v["status"] == "queued":
            Q.put((job["id"], v["id"]))


def cancel_video(job, v):
    if v["status"] == "queued":
        v.update(status="cancelled", error="")
    elif v["status"] in ("capturing", "downloading"):
        CANCEL.add((job["id"], v["id"]))


# ---------------------------------------------------------------------- API --
@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/state")
def api_state():
    with LOCK:
        speed = sum(v["speed"] or 0 for j in STATE["jobs"] for v in j["videos"] if v["status"] == "downloading")
        return jsonify(
            jobs=STATE["jobs"], settings=STATE["settings"], paused=RUNTIME["paused"],
            active=RUNTIME["active"], speed=speed,
            schedule_waiting=bool(STATE["settings"].get("schedule_enabled")) and not in_window(),
        )


@app.post("/api/inspect")
def api_inspect():
    url = ((request.get_json(silent=True) or {}).get("url") or "").strip()
    if not re.match(r"^https?://(www\.)?aparat\.com/", url):
        return jsonify(error="Not an Aparat link"), 400
    try:
        return jsonify(core.inspect(url))
    except Exception as exc:  # noqa: BLE001
        return jsonify(error=str(exc)[:300]), 500


@app.post("/api/jobs")
def api_create_job():
    d = request.get_json(silent=True) or {}
    raw = [v for v in (d.get("videos") or []) if isinstance(v, dict) and ID_RE.match(str(v.get("id", "")))]
    if not raw:
        return jsonify(error="No videos selected"), 400
    try:
        quality = int(d.get("quality", 0))
    except (TypeError, ValueError):
        quality = 0
    if quality not in ALLOWED_QUALITIES:
        quality = 0
    folder = core.safe_name(d.get("folder") or d.get("title") or "") or "Aparat"
    numbered = bool(d.get("numbered"))
    max_index = max([int(v.get("index") or 0) for v in raw] + [len(raw)])
    width = max(2, len(str(max_index)))
    videos, seen = [], set()
    for pos, v in enumerate(raw, 1):
        if v["id"] in seen:
            continue
        seen.add(v["id"])
        idx = int(v.get("index") or pos)
        videos.append(fresh_video(v, f"{idx:0{width}d} - " if numbered else ""))
    ch = d.get("channel") if isinstance(d.get("channel"), dict) else {}
    ch_url = str(ch.get("url") or "")
    src = str(d.get("source_url") or "")
    job = {
        "id": uuid.uuid4().hex[:8],
        "title": (d.get("title") or folder)[:200],
        "kind": d.get("kind") or "playlist",
        "source_url": src if src.startswith("https://www.aparat.com/") else "",
        "channel": {"name": str(ch.get("name") or "")[:100],
                    "url": ch_url if ch_url.startswith("https://www.aparat.com/") else ""},
        "folder": folder,
        "quality": quality,
        "created": time.time(),
        "videos": videos,
    }
    with LOCK:
        STATE["jobs"].insert(0, job)
        save()
        enqueue(job)
    return jsonify(id=job["id"])


@app.post("/api/jobs/<jid>/retry")
def api_job_retry(jid):
    with LOCK:
        job = find_job(jid) or abort(404)
        enqueue(job, only_failed=True)
        save()
    return jsonify(ok=True)


@app.post("/api/jobs/<jid>/cancel")
def api_job_cancel(jid):
    with LOCK:
        job = find_job(jid) or abort(404)
        for v in job["videos"]:
            cancel_video(job, v)
        save()
    return jsonify(ok=True)


def delete_rel(rel):
    """Delete one downloaded file (path relative to the download dir) and tidy up."""
    root = dl_root().resolve()
    target = (root / rel).resolve()
    if root not in target.parents or target.suffix.lower() not in core.VIDEO_EXTS:
        return False
    if target.is_file():
        target.unlink()
    if target.parent != root:
        try:
            target.parent.rmdir()  # only succeeds when the folder is empty
        except OSError:
            pass
    with LOCK:
        for j in STATE["jobs"]:
            for v in j["videos"]:
                if v["file"] == rel:
                    v.update(status="cancelled", file="", size=0, pct=0, error="File was deleted")
        save()
    return True


@app.delete("/api/jobs/<jid>")
def api_job_delete(jid):
    with LOCK:
        job = find_job(jid) or abort(404)
        for v in job["videos"]:
            cancel_video(job, v)
        rels = [v["file"] for v in job["videos"] if v["file"]] if request.args.get("files") == "1" else []
    for rel in rels:
        delete_rel(rel)
    with LOCK:
        if job in STATE["jobs"]:
            STATE["jobs"].remove(job)
        save()
    return jsonify(ok=True, deleted_files=len(rels))


@app.post("/api/jobs/clear-done")
def api_clear_done():
    with LOCK:
        STATE["jobs"] = [j for j in STATE["jobs"] if not all(v["status"] == "done" for v in j["videos"])]
        save()
    return jsonify(ok=True)


@app.delete("/api/files")
def api_file_delete():
    rel = ((request.get_json(silent=True) or {}).get("rel") or "").strip()
    if not rel or not delete_rel(rel):
        return jsonify(error="Cannot delete this file"), 400
    return jsonify(ok=True)


@app.post("/api/shutdown")
def api_shutdown():
    save()
    threading.Timer(0.5, lambda: os._exit(0)).start()
    return jsonify(ok=True)


@app.post("/api/jobs/<jid>/videos/<vid>/retry")
def api_video_retry(jid, vid):
    with LOCK:
        job = find_job(jid) or abort(404)
        v = find_video(job, vid) or abort(404)
        if v["status"] in ("error", "cancelled"):
            CANCEL.discard((jid, vid))
            reset_for_retry(v)
            Q.put((jid, vid))
        save()
    return jsonify(ok=True)


@app.post("/api/jobs/<jid>/videos/<vid>/cancel")
def api_video_cancel(jid, vid):
    with LOCK:
        job = find_job(jid) or abort(404)
        v = find_video(job, vid) or abort(404)
        cancel_video(job, v)
        save()
    return jsonify(ok=True)


@app.post("/api/queue/pause")
def api_pause():
    with COND:
        RUNTIME["paused"] = bool((request.get_json(silent=True) or {}).get("paused"))
        COND.notify_all()
    return jsonify(paused=RUNTIME["paused"])


@app.get("/api/library")
def api_library():
    root = dl_root()
    groups, total = [], 0

    def scan(folder, label):
        nonlocal total
        files = []
        for p in sorted(folder.iterdir(), key=lambda x: x.name.lower()):
            if p.is_file() and p.suffix.lower() in core.VIDEO_EXTS:
                st = p.stat()
                total += st.st_size
                files.append(
                    {"name": p.name, "rel": str(p.relative_to(root)).replace("\\", "/"), "size": st.st_size, "mtime": st.st_mtime}
                )
        if files:
            groups.append({"folder": label, "files": files, "size": sum(f["size"] for f in files)})

    for d in sorted([p for p in root.iterdir() if p.is_dir()], key=lambda x: x.name.lower()):
        scan(d, d.name)
    scan(root, "")
    return jsonify(groups=groups, total=total, root=str(root))


@app.get("/files/<path:rel>")
def serve_file(rel):
    return send_from_directory(dl_root(), rel, conditional=True)  # conditional -> Range support for the player


@app.post("/api/open")
def api_open():
    folder = ((request.get_json(silent=True) or {}).get("folder") or "").strip()
    root = dl_root().resolve()
    target = (root / folder).resolve()
    if target != root and root not in target.parents:
        abort(400)
    if not target.exists():
        return jsonify(error="Folder does not exist yet"), 404
    if sys.platform.startswith("win"):
        os.startfile(str(target))  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])
    return jsonify(ok=True)


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        s = dict(STATE["settings"])
        try:
            if "parallel" in d:
                s["parallel"] = min(MAX_WORKERS, max(1, int(d["parallel"])))
            if "min_size_mb" in d:
                s["min_size_mb"] = min(100.0, max(0.0, float(d["min_size_mb"])))
            if "default_quality" in d and int(d["default_quality"]) in ALLOWED_QUALITIES:
                s["default_quality"] = int(d["default_quality"])
            if "speed_limit_kbps" in d:
                s["speed_limit_kbps"] = max(0, int(d["speed_limit_kbps"]))
            if "schedule_enabled" in d:
                s["schedule_enabled"] = bool(d["schedule_enabled"])
            for k in ("schedule_start", "schedule_end"):
                if k in d:
                    s[k] = min(23, max(0, int(d[k])))
            if d.get("download_dir"):
                s["download_dir"] = str(d["download_dir"]).strip()
                p = Path(s["download_dir"])
                (p if p.is_absolute() else BASE / p).mkdir(parents=True, exist_ok=True)
        except (ValueError, OSError) as exc:
            return jsonify(error=str(exc)[:200]), 400
        with COND:
            STATE["settings"] = s
            save()
            COND.notify_all()
    return jsonify(STATE["settings"])


@app.post("/api/update-ytdlp")
def api_update():
    if FROZEN:
        return jsonify(ok=False, output="Not available in the packaged app. Download a newer version of the app instead.")
    try:
        r = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-U", "yt-dlp"], capture_output=True, text=True, timeout=300
        )
        out = (r.stdout + r.stderr).strip().splitlines()[-3:]
        return jsonify(ok=r.returncode == 0, output="\n".join(out), note="Restart the app to use the new version")
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, output=str(exc)[:300])


# --------------------------------------------------------------------- main --
def init_background():
    """Load saved state and start the download workers (also used by the Windows launcher)."""
    load()
    for _ in range(MAX_WORKERS):
        threading.Thread(target=worker, daemon=True).start()


def main():
    init_background()
    url = f"http://{HOST}:{PORT}"
    print(f"Dashboard running at {url}  (Ctrl+C to stop)")
    if "--no-browser" not in sys.argv:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    app.run(host=HOST, port=PORT, threaded=True)


if __name__ == "__main__":
    main()
