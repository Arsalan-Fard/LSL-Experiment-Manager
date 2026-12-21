"""Live Meta Quest casting into the page over ADB (USB or local Wi-Fi, no internet needed).

Streams H.264 from the headset with `adb exec-out screenrecord`, crops to one eye
(or keeps both) with `ffmpeg`, and publishes JPEG frames for `/api/cast/stream`.
"""

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pylsl

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

EYE_FILTERS = {
    "left": "crop=iw/2:ih:0:0,scale=960:-2",
    "right": "crop=iw/2:ih:iw/2:0,scale=960:-2",
    "both": "scale=1280:-2",
}


def find_adb():
    """Locate adb across PATH, Homebrew, Meta Developer Hub, and Android SDK."""
    hit = shutil.which("adb")
    if hit:
        return hit
    candidates = []
    if sys.platform == "darwin":
        candidates += [
            "/opt/homebrew/bin/adb",
            "/usr/local/bin/adb",
            "/Applications/Meta VR Developer Hub.app/Contents/Resources/bin/adb",
            "/Applications/Meta Quest Developer Hub.app/Contents/Resources/bin/adb",
            str(Path.home() / "Library/Android/sdk/platform-tools/adb"),
        ]
    elif sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            candidates.append(str(Path(local) / "Android/Sdk/platform-tools/adb.exe"))
        candidates.append(str(Path.home() / "AppData/Local/Android/Sdk/platform-tools/adb.exe"))
    else:
        candidates += ["/usr/bin/adb", str(Path.home() / "Android/Sdk/platform-tools/adb")]
    for path in candidates:
        if path and Path(path).is_file():
            return path
    return None


def find_ffmpeg():
    """Locate ffmpeg across PATH, Homebrew, and common Windows installs."""
    hit = shutil.which("ffmpeg")
    if hit:
        return hit
    candidates = []
    if sys.platform == "darwin":
        candidates += ["/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"]
    elif sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            candidates += sorted(
                glob.glob(str(Path(local) / "Microsoft/WinGet/Packages/*FFmpeg*/*/bin/ffmpeg.exe")),
                reverse=True,
            )
        candidates += [r"C:\ffmpeg\bin\ffmpeg.exe", r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"]
    else:
        candidates += ["/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg"]
    for path in candidates:
        if path and Path(path).is_file():
            return path
    return None


def _run(cmd, timeout=6):
    try:
        res = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, creationflags=NO_WINDOW
        )
        return res.returncode, (res.stdout or "").strip(), (res.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return -1, "", "timed out"
    except OSError as exc:
        return -1, "", str(exc)


def _norm_addr(address):
    addr = (address or "").strip()
    if not addr:
        return ""
    return addr if ":" in addr else f"{addr}:5555"


def _parse_devices(stdout):
    out = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) >= 2:
            out.append({"serial": parts[0], "state": parts[1]})
    return out


class Cast:
    """Single shared ADB -> ffmpeg -> MJPEG (+ optional MP4 recording) caster."""

    def __init__(self, videos_dir, log=print):
        self.videos_dir = Path(videos_dir)
        self.log = log
        self.cond = threading.Condition()
        self.active = False
        self.eye = "left"
        self.device = ""
        self.status = "Idle"
        self.error = ""
        self.recording = ""         # filename currently being recorded
        self.last_recording = ""    # filename of last completed recording
        self.frame = b""
        self.seq = 0
        self.frame_count = 0
        self.started_at = 0.0
        self.last_frame_at = 0.0
        self._gen = 0
        self._adb_proc = None
        self._ff_proc = None
        self._reader_thread = None
        self._adb = find_adb()
        self._ffmpeg = find_ffmpeg()

    def _tools(self):
        if not self._adb:
            self._adb = find_adb()
        if not self._ffmpeg:
            self._ffmpeg = find_ffmpeg()
        return self._adb, self._ffmpeg

    def devices(self):
        adb, _ = self._tools()
        if not adb:
            return []
        rc, out, _ = _run([adb, "devices"], timeout=5)
        return _parse_devices(out) if rc == 0 else []

    def connect(self, address):
        adb, _ = self._tools()
        if not adb:
            return self._fail("adb was not found on this computer.")
        addr = _norm_addr(address)
        if not addr:
            return self._fail("Enter the Quest IP address first (e.g. 10.99.162.140).")
        rc, out, err = _run([adb, "connect", addr], timeout=6)
        msg = out or err or "Could not connect"
        ok = rc == 0 and ("connected" in msg.lower()) and ("unable" not in msg.lower()) and ("failed" not in msg.lower())
        if not ok:
            return self._fail(msg)
        with self.cond:
            self.error = ""
        self.log(f"cast: {msg}")
        return {"ok": True, "address": addr, "message": msg}

    def enable_wifi(self):
        """Switch a USB-connected Quest to ADB over Wi-Fi and return its IP."""
        adb, _ = self._tools()
        if not adb:
            return self._fail("adb was not found on this computer.")
        devs = self.devices()
        usb = [d for d in devs if d["state"] == "device" and ":" not in d["serial"]]
        if not usb:
            if any(d["state"] == "unauthorized" for d in devs):
                return self._fail("Quest is unauthorized — put the headset on and tap Allow USB debugging.")
            return self._fail("Plug the Quest in with USB first (and wake the headset) to enable Wi-Fi ADB.")
        serial = usb[0]["serial"]
        rc, out, err = _run([adb, "-s", serial, "tcpip", "5555"], timeout=6)
        if rc != 0:
            return self._fail(err or out or "adb tcpip 5555 failed.")
        time.sleep(1.0)
        rc, out, err = _run([adb, "-s", serial, "shell", "ip", "-f", "inet", "addr", "show", "wlan0"], timeout=5)
        match = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", out)
        if not match:
            return self._fail("Enabled Wi-Fi ADB, but could not read the Quest Wi-Fi IP (is Wi-Fi on?).")
        ip = match.group(1)
        _run([adb, "connect", f"{ip}:5555"], timeout=6)
        with self.cond:
            self.error = ""
        self.log(f"cast: enabled Wi-Fi ADB on {serial} -> {ip}:5555")
        return {"ok": True, "ip": ip, "message": f"Wi-Fi ADB ready on {ip}:5555 (you can unplug USB)."}

    def start(self, eye="left", address="", record=True, participant=""):
        adb, ffmpeg = self._tools()
        if not adb:
            return self._fail("adb not found. Install Android Platform Tools or Meta Developer Hub.")
        if not ffmpeg:
            return self._fail("ffmpeg not found (needed for direct Quest cast). Install ffmpeg, or use 'Share window / tab'.")

        eye = eye if eye in EYE_FILTERS else "left"
        addr = _norm_addr(address)
        devs = self.devices()
        if addr and not any(d["serial"] == addr and d["state"] == "device" for d in devs):
            _run([adb, "connect", addr], timeout=6)
            devs = self.devices()

        online = [d["serial"] for d in devs if d["state"] == "device"]
        if addr and addr in online:
            serial = addr
        elif online:
            # Prefer USB if plugged in (lowest latency), otherwise the first Wi-Fi device.
            usb = [s for s in online if ":" not in s]
            serial = usb[0] if usb else online[0]
        else:
            if any(d["state"] == "unauthorized" for d in devs):
                return self._fail("Quest is unauthorized — put the headset on and tap Allow USB debugging.")
            return self._fail("No Quest found over ADB. Connect USB or enter the Quest IP.")

        self.stop()
        # Clean up any leftover screenrecord on the Quest before starting a new one.
        _run([adb, "-s", serial, "shell", "pkill", "-f", "screenrecord"], timeout=2)

        vf = EYE_FILTERS[eye]
        video_path = None
        meta_path = None
        if record:
            self.videos_dir.mkdir(parents=True, exist_ok=True)
            prefix = re.sub(r"[^\w-]+", "_", (participant or "").strip()).strip("_") or "cast"
            stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            video_path = self.videos_dir / f"{prefix}_{stamp}.mp4"
            n = 2
            while video_path.exists():
                video_path = self.videos_dir / f"{prefix}_{stamp}_{n}.mp4"
                n += 1
            meta_path = video_path.with_suffix(".json")
            meta_path.write_text(json.dumps({
                "file": video_path.name,
                "participant": participant or "",
                "mode": "adb",
                "device": serial,
                "eye": eye,
                "started_wall": datetime.now().isoformat(timespec="milliseconds"),
                "started_lsl": round(pylsl.local_clock(), 6),
            }, indent=2), encoding="utf-8")

        record_cmd = (
            "while true; do "
            "screenrecord --bit-rate=4m --output-format=h264 --time-limit 180 -; "
            "done"
        )
        if video_path is not None:
            ff_cmd = [
                ffmpeg, "-hide_banner", "-loglevel", "error",
                "-fflags", "discardcorrupt", "-probesize", "32768",
                "-analyzeduration", "100000", "-flags", "low_delay",
                "-f", "h264", "-i", "pipe:0",
                "-filter_complex", f"[0:v]{vf},fps=15,split=2[v_live][v_rec]",
                "-map", "[v_live]", "-pix_fmt", "yuvj420p", "-strict", "unofficial",
                "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "6", "pipe:1",
                "-map", "[v_rec]", "-pix_fmt", "yuv420p", "-c:v", "libx264",
                "-preset", "ultrafast", "-tune", "zerolatency", "-crf", "24", "-g", "15",
                "-flush_packets", "1",
                "-movflags", "+frag_keyframe+empty_moov+default_base_moof",
                "-f", "mp4", str(video_path),
            ]
        else:
            ff_cmd = [
                ffmpeg, "-hide_banner", "-loglevel", "error",
                "-fflags", "discardcorrupt", "-probesize", "32768",
                "-analyzeduration", "100000", "-flags", "low_delay",
                "-f", "h264", "-i", "pipe:0",
                "-vf", vf, "-r", "15",
                "-pix_fmt", "yuvj420p", "-strict", "unofficial",
                "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "6", "pipe:1",
            ]
        try:
            adb_proc = subprocess.Popen(
                [adb, "-s", serial, "exec-out", record_cmd],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW,
            )
            ff_proc = subprocess.Popen(
                ff_cmd,
                stdin=adb_proc.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=NO_WINDOW,
            )
            adb_proc.stdout.close()
        except Exception as exc:
            if meta_path and meta_path.exists():
                meta_path.unlink(missing_ok=True)
            return self._fail(f"Could not start cast: {exc}")

        with self.cond:
            self._gen += 1
            gen = self._gen
            self._adb_proc = adb_proc
            self._ff_proc = ff_proc
            self.active = True
            self.eye = eye
            self.device = serial
            self.error = ""
            self.recording = video_path.name if video_path else ""
            self.last_recording = ""
            self.status = f"Casting {serial} ({eye})"
            self.frame = b""
            self.frame_count = 0
            self.started_at = time.monotonic()
            self.last_frame_at = 0.0
            self.cond.notify_all()

        self.log(f"cast: started on {serial} ({eye})" + (f" -> {video_path.name}" if video_path else ""))
        reader = threading.Thread(
            target=self._read_loop, args=(gen, adb, serial, adb_proc, ff_proc, video_path, meta_path), daemon=True
        )
        with self.cond:
            self._reader_thread = reader
        reader.start()
        return {"ok": True, "device": serial, "eye": eye, "recording": self.recording}

    def _fail(self, message):
        with self.cond:
            self.error = message
            self.status = "Idle"
        return {"error": message}

    def _finalize_video(self, video_path, meta_path):
        if not video_path:
            return
        try:
            size = video_path.stat().st_size if video_path.exists() else 0
            if size < 256:
                video_path.unlink(missing_ok=True)
                if meta_path:
                    meta_path.unlink(missing_ok=True)
                return
            if meta_path and meta_path.is_file():
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                meta["ended_wall"] = datetime.now().isoformat(timespec="milliseconds")
                meta["ended_lsl"] = round(pylsl.local_clock(), 6)
                meta["bytes"] = size
                meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
            with self.cond:
                self.last_recording = video_path.name
            self.log(f"cast: video saved {video_path.name} ({size / 1e6:.1f} MB)")
        except Exception:
            pass

    def _read_loop(self, gen, adb, serial, adb_proc, ff_proc, video_path, meta_path):
        errs = []

        def drain(pipe):
            try:
                for raw in iter(pipe.readline, b""):
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line:
                        errs.append(line)
                        del errs[:-6]
            except Exception:
                pass

        for pipe in (adb_proc.stderr, ff_proc.stderr):
            threading.Thread(target=drain, args=(pipe,), daemon=True).start()

        buf = bytearray()
        try:
            while True:
                chunk = ff_proc.stdout.read(16384)
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    soi = buf.find(b"\xff\xd8")
                    if soi < 0:
                        if len(buf) > 1:
                            del buf[:-1]
                        break
                    if soi > 0:
                        del buf[:soi]
                    eoi = buf.find(b"\xff\xd9", 2)
                    if eoi < 0:
                        break
                    jpeg = bytes(buf[:eoi + 2])
                    del buf[:eoi + 2]
                    with self.cond:
                        if gen == self._gen:
                            self.frame = jpeg
                            self.seq += 1
                            self.frame_count += 1
                            self.last_frame_at = time.monotonic()
                            self.cond.notify_all()
        finally:
            self._kill_procs(adb_proc, ff_proc, close_pipes=True)
            self._finalize_video(video_path, meta_path)
            ended_unexpectedly = False
            with self.cond:
                if gen == self._gen:
                    was_active = self.active
                    self.active = False
                    self.recording = ""
                    self._adb_proc = None
                    self._ff_proc = None
                    if was_active:
                        ended_unexpectedly = True
                        detail = errs[-1] if errs else "Quest stream ended."
                        self.error = detail
                        self.status = "Stopped"
                        self.log(f"cast: ended ({detail})")
                    self.cond.notify_all()
            if ended_unexpectedly:
                threading.Thread(
                    target=_run,
                    args=([adb, "-s", serial, "shell", "pkill", "-f", "screenrecord"], 2),
                    daemon=True,
                ).start()

    @staticmethod
    def _kill_procs(adb_proc, ff_proc, close_pipes=False):
        # Stop adb first so ffmpeg sees EOF and flushes the final MP4 fragment cleanly.
        if adb_proc is not None:
            try:
                if adb_proc.poll() is None:
                    adb_proc.terminate()
                    adb_proc.wait(timeout=1.5)
            except Exception:
                try:
                    adb_proc.kill()
                except Exception:
                    pass
        if ff_proc is not None:
            try:
                if ff_proc.poll() is None:
                    ff_proc.wait(timeout=2.5)
            except Exception:
                try:
                    ff_proc.terminate()
                    ff_proc.wait(timeout=1.5)
                except Exception:
                    try:
                        ff_proc.kill()
                    except Exception:
                        pass
        if close_pipes:
            for proc in (ff_proc, adb_proc):
                if proc is None:
                    continue
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream:
                        try:
                            stream.close()
                        except Exception:
                            pass

    def stop(self):
        with self.cond:
            adb_proc, self._adb_proc = self._adb_proc, None
            ff_proc, self._ff_proc = self._ff_proc, None
            reader, self._reader_thread = self._reader_thread, None
            serial = self.device
            was = self.active
            self.active = False
            self.recording = ""
            self.status = "Idle"
            self.error = ""
            self._gen += 1
            self.cond.notify_all()
        self._kill_procs(adb_proc, ff_proc)
        if reader and reader is not threading.current_thread():
            reader.join(timeout=2.5)
        if was and serial:
            adb = find_adb()
            if adb:
                threading.Thread(
                    target=_run,
                    args=([adb, "-s", serial, "shell", "pkill", "-f", "screenrecord"], 2),
                    daemon=True,
                ).start()
            self.log("cast: stopped")
        with self.cond:
            saved = self.last_recording if was else ""
        return {"ok": True, "saved": saved}

    def next_frame(self, last_seq, timeout=1.5):
        """Wait for a frame newer than `last_seq`; returns (seq, bytes) or (last_seq, None)."""
        with self.cond:
            if not self.active:
                return last_seq, None
            if self.seq == last_seq:
                self.cond.wait(timeout=timeout)
            if not self.active:
                return last_seq, None
            if self.seq != last_seq and self.frame:
                return self.seq, self.frame
            return last_seq, b""

    def snapshot(self):
        with self.cond:
            waiting = (
                self.active
                and self.frame_count == 0
                and (time.monotonic() - self.started_at) > 3.0
            )
            stalled = (
                self.active
                and self.frame_count > 0
                and (time.monotonic() - self.last_frame_at) > 4.0
            )
            return {
                "active": self.active,
                "eye": self.eye,
                "device": self.device,
                "status": self.status,
                "error": self.error,
                "recording": self.recording,
                "last_recording": self.last_recording,
                "frames": self.frame_count,
                "waiting": waiting,
                "stalled": stalled,
                "has_adb": bool(self._adb),
                "has_ffmpeg": bool(self._ffmpeg),
            }
