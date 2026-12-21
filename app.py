"""LSL Experiment Manager.

    python app.py        then the page opens at  http://localhost:8770

One page with the Shimmer connector, live charts of every LSL stream (with
warnings drawn on them), the baseline form, and finished recordings as charts
and CSV files.  Everything it saves goes into the data folder beside this file.
"""

import csv
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
DATA, WEB = HERE / "data", HERE / "web"
PORT = int(next((word for word in sys.argv[1:] if word.isdigit()), 8770))

# lsl_api.cfg lists the addresses of the devices (KnownPeers) for networks where
# LSL does not find them by itself. It must be set before the LSL library loads.
if (HERE / "lsl_api.cfg").exists():
    os.environ.setdefault("LSLAPICFG", str(HERE / "lsl_api.cfg"))

import pylsl                        # noqa: E402
import csv_import                   # noqa: E402
import xdf                          # noqa: E402
from cast import Cast               # noqa: E402
from charts import Board            # noqa: E402
from monitor import Monitor         # noqa: E402
from recording import Recording     # noqa: E402
from shimmer import Shimmer         # noqa: E402

BASELINE = DATA / "baseline.csv"
PARTICIPANTS_DIR = DATA / "participants"
VIDEOS_DIR = DATA / "videos"
TYPES = {
    ".html": "text/html", ".css": "text/css", ".js": "text/javascript",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
}

settings = {"port": "", "rate": 128.0, "recordings": "", "participant": "", "participants": [], "streams": {},
            "cast_ip": "", "cast_eye": "left", "cast_record": True, "sequences": {}}
job = {"name": "", "step": "", "error": "", "folder": "", "files": []}   # opening a recording
busy = threading.Lock()
settings_lock = threading.Lock()
boards_lock = threading.Lock()
participant_boards = {}             # participant name -> (Board, meta)
review = None                       # the charts of the opened recording
shimmer = monitor = cast = None


def _safe_id(name):
    return re.sub(r"[^\w-]+", "_", str(name or "").strip()).strip("_")


def save_settings():
    with settings_lock:
        tmp = DATA / "settings.json.tmp"
        tmp.write_text(json.dumps(settings, indent=2), encoding="utf-8")
        os.replace(tmp, DATA / "settings.json")


def _participant_folder(name):
    safe = _safe_id(name)
    return PARTICIPANTS_DIR / safe if safe else None


def save_participant_board(participant, board, origin="", extra=None):
    """Persist a participant's session charts to data/participants/<id>/."""
    folder = _participant_folder(participant)
    if not folder or board is None:
        return
    with boards_lock:
        seq = settings["sequences"].get(participant)
        payload = {"participant": participant, "origin": origin, "sequence": seq}
        if extra:
            payload.update(extra)
        board.save(folder, extra=payload)
        loaded = Board.load(folder)
        if loaded[0] is not None:
            participant_boards[participant] = loaded
    log(f"saved charts for {participant}")


def _saved_track_summary(board):
    if board is None:
        return []
    out = []
    with board.lock:
        for track in board.tracks.values():
            count = sum(1 for m in board.markers if m[1] == track.name) if track.markers else len(track.labels)
            out.append({
                "name": track.name, "type": track.type, "markers": bool(track.markers),
                "count": count,
            })
    return out


def get_participant_board(participant):
    """Return (Board, meta) for `participant`, loading from disk if needed."""
    name = str(participant or "").strip()
    if not name:
        return None, None
    with boards_lock:
        if name in participant_boards:
            return participant_boards[name]
        folder = _participant_folder(name)
        if folder is None:
            return None, None
        loaded = Board.load(folder)
        if loaded[0] is not None:
            participant_boards[name] = loaded
            return loaded
    return None, None


def saved_participants():
    """Participant names that have saved chart data on disk or in memory."""
    saved = set()
    with boards_lock:
        saved.update(participant_boards)
        if PARTICIPANTS_DIR.is_dir():
            for meta_path in PARTICIPANTS_DIR.glob("*/meta.json"):
                try:
                    info = json.loads(meta_path.read_text(encoding="utf-8"))
                    who = str(info.get("participant") or meta_path.parent.name).strip()
                    if who:
                        saved.add(who)
                except Exception:
                    pass
    return sorted(saved)


def rename_participant_data(old, new):
    """Move saved charts when a participant is renamed."""
    old_dir, new_dir = _participant_folder(old), _participant_folder(new)
    with boards_lock:
        entry = participant_boards.pop(old, None)
        if old_dir and new_dir and old_dir != new_dir and old_dir.is_dir() and not new_dir.exists():
            try:
                old_dir.rename(new_dir)
                meta_path = new_dir / "meta.json"
                if meta_path.is_file():
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    meta["participant"] = new
                    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
                    if entry:
                        entry = (entry[0], meta)
            except OSError as error:
                log(f"could not rename chart folder {old} -> {new}: {error}")
        if entry:
            participant_boards[new] = entry
    if old in settings["sequences"]:
        settings["sequences"][new] = settings["sequences"].pop(old)
    if monitor and monitor.participant == old:
        monitor.participant = new


def ensure_participant(who):
    """Match or register a participant ID coming from a LabRecorder filename."""
    who = str(who or "").strip()
    if not who:
        return settings["participant"].strip()
    existing = next((p for p in settings["participants"] if p.lower() == who.lower()), None)
    if existing:
        if settings["participant"] != existing:
            settings["participant"] = existing
            save_settings()
        return existing
    settings["participants"].insert(0, who)
    settings["participant"] = who
    save_settings()
    return who


def latest_baselines():
    """Latest saved baseline row per participant from data/baseline.csv."""
    if not BASELINE.exists():
        return {}
    out = {}
    try:
        with open(BASELINE, newline="", encoding="utf-8") as file:
            for row in csv.DictReader(file):
                who = (row.get("participant") or "").strip()
                if not who:
                    continue
                out[who] = {
                    "time": row.get("time", ""),
                    "tension": int(float(row.get("tension", 5))),
                    "valence": float(row.get("valence", 0)),
                    "arousal": float(row.get("arousal", 0)),
                    "notes": row.get("notes", ""),
                }
    except Exception:
        pass
    return out


def recordings():
    """Where LabRecorder saves: the folder typed on the page, or data/recordings."""
    return Path(settings["recordings"] or DATA / "recordings")


def stored():
    """Every .xdf file the page can open: LabRecorder's, and those dropped on the page."""
    return [*recordings().rglob("*.xdf"), *(DATA / "imported").glob("*.xdf")]


def log(text):
    line = f"{datetime.now():%H:%M:%S}  {text}"
    print(line, flush=True)
    with open(DATA / "logs" / f"{datetime.now():%Y-%m-%d}.log", "a", encoding="utf-8") as file:
        file.write(line + "\n")


# ---- what the page asks for --------------------------------------------------

def poll(ask):
    """Chart data for the asked view, and the state of everything else."""
    src = ask.get("source")
    who = str(ask.get("participant") or settings["participant"]).strip()
    saved_board, saved_meta = get_participant_board(who)
    if src == "file":
        board = review
    elif src == "participant":
        board = saved_board
    else:
        board = monitor.board
    empty = {"a": 0, "b": 1, "end": 1, "tracks": [], "markers": []}
    points = min(max(int(ask.get("points", 600)), 50), 3000)
    answer = board.view(float(ask.get("a", 0)), ask.get("b"), points, ask.get("pick", {})) if board else empty
    files = sorted(stored(), key=lambda p: p.stat().st_mtime, reverse=True)
    copy = monitor.copy
    answer["state"] = {
        "shimmer": {"status": shimmer.status, "connected": shimmer.connected},
        "recording": monitor.recording.path.name if monitor.recording.active else "",
        "running": monitor.running, "zero": monitor.origin,
        "active_participant": monitor.participant if monitor.running else "",
        "saved_participants": saved_participants(),
        "saved_meta": {
            "participant": who,
            "saved_at": saved_meta.get("saved_at", ""),
            "origin": saved_meta.get("origin", ""),
            "end": saved_meta.get("end", 0.0),
            "tracks": _saved_track_summary(saved_board),
        } if saved_meta else None,
        "baselines": latest_baselines(),
        "copy": {"folder": str(copy.folder), "error": copy.error} if copy else None,
        "cast": cast.snapshot() if cast else None,
        "job": job,
        "files": [{"path": str(p), "name": p.name, "size": p.stat().st_size,
                   "time": datetime.fromtimestamp(p.stat().st_mtime).strftime("%d %b %H:%M"),
                   "exported": (DATA / "csv" / p.stem / "_export_info.json").exists()} for p in files[:8]],
        "settings": {key: settings[key] for key in ("port", "participant", "participants", "cast_ip", "cast_eye", "cast_record", "sequences")}
                    | {"recordings": str(recordings())},
    }
    return answer


def change_settings(ask):
    if "rename" in ask and isinstance(ask["rename"], list) and len(ask["rename"]) == 2:
        old_name, new_name = str(ask["rename"][0]).strip(), str(ask["rename"][1]).strip()
        if old_name and new_name and old_name != new_name:
            rename_participant_data(old_name, new_name)
    for key in ("port", "participant", "recordings", "cast_ip", "cast_eye"):
        if key in ask:
            settings[key] = str(ask[key]).strip()
    if "cast_record" in ask:
        settings["cast_record"] = bool(ask["cast_record"])
    if "participants" in ask:
        settings["participants"] = [str(name).strip() for name in ask["participants"] if str(name).strip()]
    if "sequence" in ask:
        who = str(ask.get("participant") or settings["participant"]).strip()
        try:
            seq = int(ask["sequence"])
            if who and 1 <= seq <= 8:
                settings["sequences"][who] = seq
        except (TypeError, ValueError):
            pass
    if settings["recordings"] == str(DATA / "recordings"):
        settings["recordings"] = ""         # the default is not stored, so the folder can be moved
    save_settings()
    shimmer.port = settings["port"]
    if monitor.recording.folder != recordings():
        monitor.recording = Recording(recordings())
    return {}


def save_baseline(ask):
    row = {"time": datetime.now().isoformat(timespec="seconds"),
           "participant": str(ask["participant"]).strip(),
           "tension": int(ask["tension"]), "valence": float(ask["valence"]), "arousal": float(ask["arousal"]),
           "notes": str(ask.get("notes", "")).strip()}
    new = not BASELINE.exists()
    with open(BASELINE, "a", newline="", encoding="utf-8") as file:
        rows = csv.DictWriter(file, list(row))
        if new:
            rows.writeheader()
        rows.writerow(row)
    log(f"baseline saved for {row['participant'] or '(no participant)'}")
    return {"saved": row["time"][11:]}


def baseline_of(participant, when):
    """The saved baseline of this participant that is closest in time to the recording."""
    if not BASELINE.exists():
        return None
    with open(BASELINE, newline="", encoding="utf-8") as file:
        rows = [row for row in csv.DictReader(file) if row["participant"].lower() == participant.lower()]
    return min(rows, key=lambda row: abs(datetime.fromisoformat(row["time"]) - when), default=None)


def open_recording(ask):
    """Open one of the stored recordings: by its path, or by name and size (a file dropped on the page)."""
    wanted = [p for p in stored() if str(p) == ask.get("path")
              or (p.name, p.stat().st_size) == (ask.get("name"), ask.get("size"))]
    if not wanted:
        return {"upload": True}             # not here yet: the page sends the file itself
    path = wanted[0]
    if not busy.acquire(blocking=False):
        return {"error": "Another recording is still being opened."}
    threading.Thread(target=_open, args=(path,), daemon=True).start()
    return {}


def _open(path):
    global review
    try:
        job.update(name=path.name, step="reading the file", error="", folder="", files=[])
        streams, started = xdf.load(path)
        review = xdf.board(streams)
        job["step"] = "writing the CSV files"
        who = re.search(r"sub-([^_.]+)", path.name)
        baseline = baseline_of(who.group(1), started) if who else None
        if who:
            matched = next((p for p in settings["participants"] if p.lower() == who.group(1).lower()), None)
            if matched and get_participant_board(matched)[0] is None:
                save_participant_board(matched, review, f"the first sample in {path.name}")
        folder = DATA / "csv" / path.stem
        files = xdf.export(streams, folder, path.name, baseline)
        job.update(step="done", folder=str(folder), files=files)
        log(f"{path.name}: {len(files)} files written to {folder}")
    except Exception as error:
        job.update(step="", error=f"{type(error).__name__}: {error}")
        log(f"{path.name}: could not be opened - {error!r}")
    finally:
        busy.release()


def forget(ask):
    monitor.forget(ask["name"])
    return {}


def session(ask):
    """The Start / Stop button above the charts. Requires a selected participant to start."""
    if ask.get("run"):
        who = str(ask.get("participant") or settings["participant"]).strip()
        if not who or who not in settings["participants"]:
            return {"error": "Add or select a participant on the left before starting."}
        if settings["participant"] != who:
            settings["participant"] = who
            save_settings()
        monitor.start(who)
    else:
        monitor.stop()
    return {}


def show_folder(ask):
    """Open the folder of the CSV files, videos, or data folder in the file manager."""
    what = ask.get("what")
    if what == "videos":
        VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
        folder = str(VIDEOS_DIR)
    elif what == "csv" and job["folder"]:
        folder = job["folder"]
    else:
        folder = str(DATA)
    if sys.platform == "win32":
        os.startfile(folder)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", folder])
    return {}


def cast_control(ask):
    """Start, stop, or connect wireless ADB for the VR casting view panel."""
    action = ask.get("action", "")
    if "address" in ask:
        settings["cast_ip"] = str(ask["address"]).strip()
        save_settings()
    if "eye" in ask and ask["eye"] in ("left", "right", "both"):
        settings["cast_eye"] = ask["eye"]
        save_settings()
    if "record" in ask:
        settings["cast_record"] = bool(ask["record"])
        save_settings()
    if action == "start":
        who = str(ask.get("participant") or settings["participant"]).strip()
        return cast.start(settings["cast_eye"], settings["cast_ip"],
                          record=bool(settings.get("cast_record", True)), participant=who)
    if action == "stop":
        return cast.stop()
    if action == "connect":
        return cast.connect(settings["cast_ip"])
    if action == "wifi":
        reply = cast.enable_wifi()
        if reply.get("ip"):
            settings["cast_ip"] = reply["ip"]
            save_settings()
        return reply
    return {"error": f"Unknown cast action: {action}"}


def _video_path(name):
    safe = Path(str(name or "")).name
    if not safe or safe != str(name) or not safe.lower().endswith((".mp4", ".webm", ".mkv")):
        return None
    target = (VIDEOS_DIR / safe).resolve()
    return target if VIDEOS_DIR.resolve() in target.parents else None


def cast_rec_start(ask):
    """Begin saving a browser-shared window/tab recording (e.g. scrcpy) chunk-by-chunk."""
    VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
    who = str(ask.get("participant") or settings["participant"]).strip()
    prefix = _safe_id(who) or "cast"
    ext = "mp4" if str(ask.get("ext", "")).lower() == "mp4" else "webm"
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    video = VIDEOS_DIR / f"{prefix}_{stamp}.{ext}"
    n = 2
    while video.exists():
        video = VIDEOS_DIR / f"{prefix}_{stamp}_{n}.{ext}"
        n += 1
    video.write_bytes(b"")
    meta = video.with_suffix(".json")
    meta.write_text(json.dumps({
        "file": video.name,
        "participant": who,
        "mode": "share",
        "mime": str(ask.get("mime", "")),
        "label": str(ask.get("label", "")),
        "started_wall": datetime.now().isoformat(timespec="milliseconds"),
        "started_lsl": round(pylsl.local_clock(), 6),
    }, indent=2), encoding="utf-8")
    log(f"cast: recording shared window -> {video.name}")
    return {"ok": True, "file": video.name}


def cast_rec_stop(ask):
    """Finalize a browser-shared recording and store its end LSL timestamp."""
    target = _video_path(ask.get("file"))
    if not target:
        return {"error": "Invalid video filename."}
    meta = target.with_suffix(".json")
    size = target.stat().st_size if target.exists() else 0
    if size == 0:
        target.unlink(missing_ok=True)
        meta.unlink(missing_ok=True)
        return {"ok": True, "file": "", "bytes": 0}
    if meta.is_file():
        info = json.loads(meta.read_text(encoding="utf-8"))
        info["ended_wall"] = datetime.now().isoformat(timespec="milliseconds")
        info["ended_lsl"] = round(pylsl.local_clock(), 6)
        info["bytes"] = size
        meta.write_text(json.dumps(info, indent=2), encoding="utf-8")
    log(f"cast: video saved {target.name} ({size / 1e6:.1f} MB)")
    return {"ok": True, "file": target.name, "bytes": size}


def import_participant_csv(participant, tmp_path, filename="", target="", kind=""):
    """Import a single CSV file (xdf->csv or safety copy) into `participant`'s saved charts or baseline."""
    who = str(participant or settings["participant"]).strip()
    if not who or who not in settings["participants"]:
        return {"error": "Add or select a participant on the left before importing CSV files."}
    board, meta = get_participant_board(who)
    if board is None:
        board, meta = Board(), {}
    result = csv_import.import_into_board(board, tmp_path, filename=filename, target=target, kind=kind, meta=meta)
    if result["kind"] == "baseline":
        saved = save_baseline({"participant": who, **result["baseline"]})
        return {"ok": True, "kind": "baseline", "participant": who, "baseline": result["baseline"], **saved}
    extra = {}
    if result.get("lsl_zero") is not None:
        extra["lsl_zero"] = result["lsl_zero"]
    origin = (meta or {}).get("origin") or "imported CSV files"
    save_participant_board(who, board, origin=origin, extra=extra)
    log(f"imported {filename or 'csv'} -> {', '.join(result['tracks'])} ({result['rows']} rows) for {who}")
    return {"ok": True, "participant": who, **result}


def delete_participant_track(ask):
    """Delete one saved track from a participant's persisted charts."""
    who = str(ask.get("participant") or settings["participant"]).strip()
    name = str(ask.get("name") or "").strip()
    if not who or not name:
        return {"error": "Missing participant or track name."}
    board, meta = get_participant_board(who)
    if board is None:
        return {"ok": True}
    csv_import.remove_track(board, name)
    if not board.tracks:
        with boards_lock:
            participant_boards.pop(who, None)
            folder = _participant_folder(who)
            if folder and folder.is_dir():
                shutil.rmtree(folder, ignore_errors=True)
        log(f"removed last saved track ({name}) for {who}")
    else:
        extra = {"lsl_zero": meta["lsl_zero"]} if meta and "lsl_zero" in meta else None
        save_participant_board(who, board, origin=(meta or {}).get("origin", ""), extra=extra)
        log(f"removed saved track {name} for {who}")
    return {"ok": True}


ROUTES = {"/api/poll": poll, "/api/settings": change_settings, "/api/baseline": save_baseline,
          "/api/open": open_recording, "/api/forget": forget, "/api/folder": show_folder,
          "/api/session": session, "/api/cast": cast_control,
          "/api/cast/rec/start": cast_rec_start, "/api/cast/rec/stop": cast_rec_stop,
          "/api/participant/track/delete": delete_participant_track}


# ---- the web server ----------------------------------------------------------

class Page(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def allowed(self):
        """Only this computer's own browser, and for changes only this page."""
        local = self.headers.get("Host", "").rsplit(":", 1)[0] in ("localhost", "127.0.0.1")
        if local and (self.command == "GET" or self.headers.get("X-App") == "1"):
            return True
        self.send_error(403)

    def send(self, body, kind="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.allowed():
            return
        path = urlparse(self.path).path
        if path == "/api/cast/stream":
            return self._stream_cast()
        file = (WEB / (path.lstrip("/") or "index.html")).resolve()
        if WEB not in file.parents or not file.is_file():
            return self.send_error(404)
        self.send(file.read_bytes(), TYPES.get(file.suffix, "application/octet-stream"))

    def _stream_cast(self):
        if not cast or not cast.active:
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        last_seq = 0
        try:
            while True:
                last_seq, jpeg = cast.next_frame(last_seq, timeout=1.5)
                if jpeg is None:
                    break
                if not jpeg:
                    continue
                header = (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(jpeg)}\r\n\r\n".encode()
                )
                self.wfile.write(header + jpeg + b"\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def do_POST(self):
        if not self.allowed():
            return
        url, length = urlparse(self.path), int(self.headers.get("Content-Length", 0))
        try:
            if url.path == "/api/cast/rec/chunk":
                target = _video_path(parse_qs(url.query).get("file", [""])[0])
                if not target or not target.exists():
                    return self.send({"error": "Recording file not found."})
                with open(target, "ab") as file:
                    while length > 0:
                        part = self.rfile.read(min(length, 1 << 20))
                        if not part:
                            break
                        file.write(part)
                        length -= len(part)
                    file.flush()
                return self.send({"ok": True})
            if url.path == "/api/participant/csv":
                qs = parse_qs(url.query)
                who = qs.get("participant", [""])[0]
                name = Path(qs.get("name", ["upload.csv"])[0]).name
                target = qs.get("target", [""])[0]
                kind = qs.get("kind", [""])[0]
                if not name.lower().endswith(".csv"):
                    return self.send({"error": "Only .csv files can be imported here."})
                tmp_dir = DATA / "imported"
                tmp_dir.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(prefix="_csv_", suffix=".csv", dir=str(tmp_dir))
                tmp_path = Path(tmp_name)
                try:
                    with os.fdopen(fd, "wb") as file:
                        while length > 0:
                            part = self.rfile.read(min(length, 1 << 20))
                            if not part:
                                break
                            file.write(part)
                            length -= len(part)
                    return self.send(import_participant_csv(who, tmp_path, filename=name, target=target, kind=kind))
                finally:
                    tmp_path.unlink(missing_ok=True)
            if url.path == "/api/upload":       # a dropped .xdf file is kept in data/imported
                name = Path(parse_qs(url.query)["name"][0]).name
                if not name.lower().endswith(".xdf"):
                    return self.send({"error": "Only .xdf files can be opened."})
                target = DATA / "imported" / name
                with open(target, "wb") as file:
                    while length > 0:
                        part = self.rfile.read(min(length, 1 << 20))
                        if not part:
                            break
                        file.write(part)
                        length -= len(part)
                return self.send(open_recording({"path": str(target)}))
            self.send(ROUTES[url.path](json.loads(self.rfile.read(length) or b"{}")))
        except Exception as error:
            self.send({"error": f"{type(error).__name__}: {error}"})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = sys.platform != "win32"   # on Windows it would let a second copy share the port

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError, OSError)):
            return
        super().handle_error(request, client_address)


def main():
    global shimmer, monitor, cast
    for folder in ("logs", "markers", "csv", "recordings", "imported", "participants", "videos"):
        (DATA / folder).mkdir(parents=True, exist_ok=True)
    if (DATA / "settings.json").exists():
        settings.update(json.loads((DATA / "settings.json").read_text(encoding="utf-8")))
    if settings["participant"] and settings["participant"] not in settings["participants"]:
        settings["participants"].insert(0, settings["participant"])     # typed before there was a list
    try:
        server = Server(("127.0.0.1", PORT), Page)
    except OSError:
        sys.exit(f"Port {PORT} is in use - is the app already running?")

    def remember(port):
        if settings["port"] != port:
            settings["port"] = port
            save_settings()

    shimmer = Shimmer(settings["port"], settings["rate"], log, remember)
    monitor = Monitor(
        recordings(), DATA / "markers", DATA / "backup", settings["streams"], log, save_settings,
        on_save=save_participant_board, on_participant=ensure_participant,
    )
    cast = Cast(VIDEOS_DIR, log)
    log(f"LSL Experiment Manager is running at http://localhost:{PORT}   (Ctrl-C stops it)")
    if "--no-browser" not in sys.argv:
        webbrowser.open(f"http://localhost:{PORT}")
    def _handle_stop(_sig, _frame):
        raise KeyboardInterrupt

    for sig_name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_stop)
            except (OSError, ValueError):
                pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        log("stopping")
        server.server_close()
        if cast:
            cast.stop()
        if monitor.running:
            monitor.stop()      # closes the safety copy
        shimmer.close()


if __name__ == "__main__":
    main()
