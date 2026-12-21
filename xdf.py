"""A finished recording: its streams on one synchronised clock, as charts and as CSV files."""

import csv
import json
import re
from datetime import datetime
from pathlib import Path

import numpy as np
import pyxdf

from charts import GAP, Board, Track

# stream type -> file name. The names and the layout are those of the earlier
# app, so analysis scripts written for its CSV files keep working.
FILES = {"GSR": "gsr.csv", "PPG": "ppg.csv", "Accel": "accel.csv", "EEG": "eeg.csv",
         "Impedance values": "impedance.csv", "MoCap": "headpose.csv"}


def load(path):
    """(streams, start time) of an XDF file.

    pyxdf puts all streams on one clock; the time here starts at the first
    sample of the earliest stream, so second 0 is the same moment in every stream.
    """
    raw, header = pyxdf.load_xdf(str(path))
    zero = min((s["time_stamps"][0] for s in raw if len(s["time_stamps"])), default=0.0)
    streams = {}
    for s in raw:
        info, x = s["info"], s["time_series"]
        labels, count = _labels(info), int(info["channel_count"][0])
        stream = {
            "name": info["name"][0], "type": info["type"][0] or "",
            "rate": float(info["nominal_srate"][0]),
            "labels": labels if len(labels) == count else [f"ch{i}" for i in range(count)],
            "markers": isinstance(x, list) or "marker" in (info["type"][0] or "").lower(),
            "t": np.asarray(s["time_stamps"], float) - zero, "x": x,
        }
        # A file can hold an empty stream beside the real one of the same name: keep the longer.
        if len(stream["t"]) >= len(streams.get(stream["name"], stream)["t"]):
            streams[stream["name"]] = stream
    try:
        started = datetime.fromisoformat(header["info"]["datetime"][0]).replace(tzinfo=None)
    except (KeyError, TypeError, ValueError):
        started = datetime.fromtimestamp(Path(path).stat().st_mtime)
    return list(streams.values()), started


def _labels(info):
    """The channel names stored in the file, if it has them."""
    try:
        return [channel["label"][0] for channel in info["desc"][0]["channels"][0]["channel"]]
    except (KeyError, IndexError, TypeError):
        return []


def board(streams):
    """The recording as charts, with a red band wherever a stream has no data."""
    out = Board()
    out.end = max((float(s["t"][-1]) for s in streams if len(s["t"])), default=0.0)
    for s in streams:
        track = out.tracks[s["name"]] = Track(s["name"], s["type"], s["labels"], s["rate"], s["markers"])
        if s["markers"]:
            out.markers += [(float(t), s["name"], " ".join(map(str, x))) for t, x in zip(s["t"], s["x"])]
            continue
        step = max(1, int((s["rate"] or 100) / 5))      # small pieces, as the live charts get them
        for i in range(0, len(s["t"]), step):
            track.add(s["t"][i:i + step], s["x"][i:i + step])
        if s["rate"]:
            edges = np.r_[0.0, s["t"], out.end]         # the start, every sample, the end
            for i in np.flatnonzero(np.diff(edges) > GAP):
                track.gaps.append([float(edges[i]), float(edges[i + 1]), "no data"])
    out.markers.sort()
    return out


def export(streams, folder, source, baseline=None):
    """Write one CSV per stream into `folder`; returns the file names.

    Every file has the time in its first column t_s, counted from the same zero.
    baseline: the saved form of this participant (a dict), written as baseline.csv.
    """
    folder.mkdir(parents=True, exist_ok=True)
    chosen = {}     # file name -> stream; of two streams of one type the longer one
    for s in streams:
        slug = re.sub(r"[^a-z0-9]+", "_", s["name"].lower()).strip("_")
        name = f"markers_{slug}.csv" if s["markers"] else FILES.get(s["type"], f"{slug}.csv")
        if len(s["t"]) and len(s["t"]) > len(chosen.get(name, {"t": []})["t"]):
            chosen[name] = s
    for name, s in chosen.items():
        _write(folder / name, s)
    files = list(chosen)

    if baseline:
        with open(folder / "baseline.csv", "w", newline="", encoding="utf-8") as file:
            csv.writer(file).writerows([["tension", "valence", "arousal"],
                                        [baseline["tension"], baseline["valence"], baseline["arousal"]]])
        files.append("baseline.csv")
        if baseline.get("notes"):
            (folder / "notes.txt").write_text(baseline["notes"], encoding="utf-8")
            files.append("notes.txt")

    (folder / "_export_info.json").write_text(json.dumps({
        "source": source, "exported_at": datetime.now().isoformat(timespec="seconds"), "files": files,
    }, indent=2), encoding="utf-8")
    return files


def _write(path, s):
    with open(path, "w", newline="", encoding="utf-8") as file:
        rows = csv.writer(file)
        rows.writerow(["t_s", *s["labels"]])
        if isinstance(s["x"], list):                    # text: the markers
            rows.writerows([f"{t:.6f}", *x] for t, x in zip(s["t"], s["x"]))
            return
        x = np.asarray(s["x"])
        number = "%d" if np.issubdtype(x.dtype, np.integer) else "%.9g"   # 9 digits hold a float32 exactly
        line = ",".join(["%.6f"] + [number] * x.shape[1]) + "\n"
        table = np.column_stack([s["t"], x])
        for i in range(0, len(table), 20000):
            file.write("".join(line % tuple(row) for row in table[i:i + 20000].tolist()))
