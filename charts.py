"""What the charts show: every stream as its lowest and highest value per time
bucket since time zero, plus the markers and the red warning bands.

The live monitor fills one Board from LSL, and opening a recording fills
another from the file, so the page draws both in the same way.
"""

import json
import os
import threading
from datetime import datetime
from pathlib import Path

import numpy as np

RATE = 50                  # time buckets per second (20 ms resolution for crisp waveforms)
LONGEST = 4 * 3600 * RATE  # buckets kept at most (4 hours)
GAP = 2.0                  # seconds without samples that count as a gap
FIRST = ["GSR", "PPG", "EEG"]   # stream types shown at the top


class Track:
    """One stream on the charts."""

    def __init__(self, name, type, labels, rate, markers=False):
        self.name, self.type, self.labels, self.rate = name, type, list(labels), rate
        self.markers = markers      # a marker stream: drawn as ticks, not as a curve
        self.clear()

    def clear(self):
        self.lo = np.empty((0, len(self.labels)), np.float32)
        self.hi = self.lo.copy()
        self.sum = np.empty((0, len(self.labels)), np.float64)
        self.cnt = np.empty((0, len(self.labels)), np.int32)
        self.gaps = []              # [start, end or None while it lasts, text]: the red bands
        self.drift = None           # EEG only: the slow baseline taken out for display

    def add(self, t, x):
        """Samples x [n, channels] taken at t [n] seconds since time zero."""
        x = np.asarray(x, np.float32).reshape(len(t), -1)
        if self.type.upper() == "EEG":
            # Raw EEG wanders far more than it wiggles. Taking the slow part out keeps
            # the trace readable; only the picture changes, never the recorded data.
            mean = np.nanmean(x, axis=0)
            if np.isfinite(mean).all():
                weight = min(1.0, len(x) / (self.rate or 250) / 0.5)     # about 0.5 s
                self.drift = mean if self.drift is None else self.drift + weight * (mean - self.drift)
            if self.drift is not None:
                x = x - self.drift
        bucket = (np.asarray(t) * RATE).astype(np.int64)
        keep = (bucket >= 0) & (bucket < LONGEST)
        bucket, x = bucket[keep], x[keep]
        if not len(bucket):
            return
        order = np.argsort(bucket, kind="stable")
        bucket, x = bucket[order], x[order]
        if bucket[-1] >= len(self.lo):
            more = max(bucket[-1] + 1, 2 * len(self.lo), 600 * RATE) - len(self.lo)
            empty = np.full((more, x.shape[1]), np.nan, np.float32)
            zeros_f = np.zeros((more, x.shape[1]), np.float64)
            zeros_i = np.zeros((more, x.shape[1]), np.int32)
            self.lo = np.vstack([self.lo, empty])
            self.hi = np.vstack([self.hi, empty])
            self.sum = np.vstack([self.sum, zeros_f])
            self.cnt = np.vstack([self.cnt, zeros_i])
        x = np.where(np.isfinite(x), x, np.nan)
        starts = np.flatnonzero(np.r_[True, bucket[1:] != bucket[:-1]])   # first sample of each bucket
        rows = bucket[starts]
        self.lo[rows] = np.fmin(self.lo[rows], np.fmin.reduceat(x, starts))
        self.hi[rows] = np.fmax(self.hi[rows], np.fmax.reduceat(x, starts))
        finite = np.isfinite(x)
        clean = np.where(finite, x, 0.0).astype(np.float64)
        self.sum[rows] += np.add.reduceat(clean, starts, axis=0)
        self.cnt[rows] += np.add.reduceat(finite.astype(np.int32), starts, axis=0)

    def drop(self, seconds):
        """Forget the first `seconds`; what came after them now starts at zero."""
        first = int(seconds * RATE)
        self.lo, self.hi = self.lo[first:].copy(), self.hi[first:].copy()
        self.sum, self.cnt = self.sum[first:].copy(), self.cnt[first:].copy()
        self.gaps = [[max(a - seconds, 0.0), None if b is None else b - seconds, text]
                     for a, b, text in self.gaps if b is None or b > seconds]

    def flag(self, text, on, t):
        """Open (on) or close (off) the red band `text` at second t. True if that changed anything."""
        band = next((g for g in self.gaps if g[2] == text and g[1] is None), None)
        if on and not band:
            self.gaps.append([max(t, 0.0), None, text])
        elif band and not on:
            band[1] = t
        return on != bool(band)

    def view(self, a, b, points, channels):
        """Lowest, mean, and highest value of `channels` from second a to b, in at most `points` steps."""
        step = max(1, int(np.ceil((b - a) * RATE / points)))
        start = int(a * RATE) // step * step
        stop = max(start, min(int(b * RATE) + 1, len(self.lo)))
        out = {"t0": start / RATE, "dt": step / RATE, "channels": channels}
        pad = -max(0, stop - start) % step

        def merge(data, fn, fill):
            part = data[start:stop][:, channels]
            if pad:
                part = np.pad(part, ((0, pad), (0, 0)), constant_values=fill)
            return fn.reduce(part.reshape(-1, step, len(channels)), axis=1)

        lo_m = merge(self.lo, np.fmin, np.nan)
        hi_m = merge(self.hi, np.fmax, np.nan)
        sum_m = merge(self.sum, np.add, 0.0)
        cnt_m = merge(self.cnt, np.add, 0)
        with np.errstate(divide="ignore", invalid="ignore"):
            mid_m = np.where(cnt_m > 0, sum_m / cnt_m, np.nan)
        # Keep lo, mid, hi on one shared rounding scale per channel so lo <= mid <= hi always holds.
        lo_out, mid_out, hi_out = [], [], []
        for c in range(len(channels)):
            lo_c, mid_c, hi_c = _triple(lo_m[:, c], mid_m[:, c], hi_m[:, c])
            lo_out.append(lo_c)
            mid_out.append(mid_c)
            hi_out.append(hi_c)
        out["lo"], out["mid"], out["hi"] = lo_out, mid_out, hi_out
        return out


class Board:
    """All tracks of one view: the live session, or one recording."""

    def __init__(self):
        self.lock = threading.RLock()
        self.tracks = {}     # stream name -> Track
        self.markers = []    # (second, stream name, text)
        self.end = 0.0       # the right edge: now (live) or the length of the recording

    def drop(self, seconds):
        """Forget the first `seconds` of everything."""
        for track in self.tracks.values():
            track.drop(seconds)
        self.markers[:] = [(t - seconds, stream, text) for t, stream, text in self.markers if t >= seconds]
        self.end -= seconds

    def view(self, a, b, points, pick):
        """What the page needs to draw seconds a..b.

        b = None means up to the end, a negative a counts back from b.
        pick = {stream name: channel number, or "all"}; the first channel if not named.
        """
        with self.lock:
            b = self.end if b is None else float(b)
            a = max(0.0, b + a) if a < 0 else float(a)
            b = max(b, a + 0.2)
            tracks = []
            for track in sorted(self.tracks.values(), key=_position):
                item = {"name": track.name, "type": track.type, "labels": track.labels,
                        "markers": track.markers, "gaps": track.gaps}
                if not track.markers:
                    choice = pick.get(track.name, 0)
                    count = len(track.labels)
                    channels = list(range(count)) if choice == "all" else [min(int(choice), count - 1)]
                    item.update(track.view(a, b, points, channels))
                tracks.append(item)
            return {"a": a, "b": b, "end": self.end, "tracks": tracks,
                    "markers": [m for m in self.markers if a <= m[0] <= b]}

    def save(self, folder, extra=None):
        """Persist this board (tracks, markers, gaps) atomically to `folder`."""
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        arrays = {}
        tracks_meta = []
        with self.lock:
            end = float(self.end)
            limit = max(0, int(end * RATE) + 2)
            markers = [[float(t), str(s), str(text)] for t, s, text in self.markers]
            for idx, track in enumerate(sorted(self.tracks.values(), key=_position)):
                key = f"t{idx}"
                gaps = [[float(g[0]), float(end if g[1] is None else g[1]), str(g[2])] for g in track.gaps]
                tracks_meta.append({
                    "key": key, "name": track.name, "type": track.type,
                    "labels": list(track.labels), "rate": float(track.rate),
                    "markers": bool(track.markers), "gaps": gaps,
                })
                if not track.markers:
                    n = min(len(track.lo), limit)
                    arrays[f"{key}_lo"] = track.lo[:n].copy()
                    arrays[f"{key}_hi"] = track.hi[:n].copy()
                    arrays[f"{key}_sum"] = track.sum[:n].copy()
                    arrays[f"{key}_cnt"] = track.cnt[:n].copy()
        meta = {
            "rate": RATE,
            "end": end,
            "saved_at": datetime.now().isoformat(timespec="seconds"),
            "markers": markers,
            "tracks": tracks_meta,
            **(extra or {}),
        }
        tmp_npz = folder / "arrays.tmp.npz"
        tmp_meta = folder / "meta.tmp.json"
        np.savez_compressed(tmp_npz, **arrays)
        tmp_meta.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        os.replace(tmp_npz, folder / "arrays.npz")
        os.replace(tmp_meta, folder / "meta.json")
        return meta

    @classmethod
    def load(cls, folder):
        """Restore a persisted (Board, meta) from `folder`, or (None, None) if missing."""
        folder = Path(folder)
        meta_path, npz_path = folder / "meta.json", folder / "arrays.npz"
        if not meta_path.is_file() or not npz_path.is_file():
            return None, None
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        board = cls()
        board.end = float(meta.get("end", 0.0))
        board.markers = [(float(t), str(s), str(text)) for t, s, text in meta.get("markers", [])]
        with np.load(npz_path) as data:
            for item in meta.get("tracks", []):
                track = Track(item["name"], item["type"], item["labels"], item["rate"], item["markers"])
                track.gaps = [[float(g[0]), None if g[1] is None else float(g[1]), str(g[2])]
                              for g in item.get("gaps", [])]
                key = item["key"]
                if not track.markers and f"{key}_lo" in data:
                    track.lo = data[f"{key}_lo"].astype(np.float32, copy=True)
                    track.hi = data[f"{key}_hi"].astype(np.float32, copy=True)
                    if f"{key}_sum" in data and f"{key}_cnt" in data:
                        track.sum = data[f"{key}_sum"].astype(np.float64, copy=True)
                        track.cnt = data[f"{key}_cnt"].astype(np.int32, copy=True)
                    else:
                        mid = (track.lo.astype(np.float64) + track.hi.astype(np.float64)) / 2.0
                        finite = np.isfinite(mid)
                        track.sum = np.where(finite, mid, 0.0)
                        track.cnt = finite.astype(np.int32)
                board.tracks[track.name] = track
        return board, meta


def _position(track):
    """Marker rows first, then GSR, PPG, EEG, then the rest by name."""
    kind = FIRST.index(track.type) if track.type in FIRST else len(FIRST)
    return (not track.markers, kind, track.name)


def _triple(lo, mid, hi):
    """JSON-ready (lo, mid, hi) lists rounded on one shared 5-sig-fig scale."""
    lo, mid, hi = lo.astype(float), mid.astype(float), hi.astype(float)
    top = max(float(np.fmax.reduce(np.abs(lo), initial=0.0)),
              float(np.fmax.reduce(np.abs(hi), initial=0.0)))
    digits = min(12, 4 - int(np.floor(np.log10(top)))) if top > 0 and np.isfinite(top) else 0
    lo_r, mid_r, hi_r = np.round(lo, digits), np.round(mid, digits), np.round(hi, digits)
    clean = lambda arr: [None if not np.isfinite(v) else v for v in arr.tolist()]
    return clean(lo_r), clean(mid_r), clean(hi_r)
