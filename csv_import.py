"""Import individual exported CSV files (xdf -> csv or safety-copy CSVs) into a participant's Board.

Supports streaming large files (such as 400+ MB EEG CSVs) in fixed-size chunks using
only Python's standard library + NumPy so peak memory stays small on Windows and macOS.
"""

import csv
import re
from pathlib import Path

import numpy as np

from charts import GAP, LONGEST, RATE, Board, Track

# Slot kind -> (default track name, stream type, is_markers)
SLOTS = {
    "quest_markers": ("Quest.Events", "Markers", True),
    "other_markers": ("Markers", "Markers", True),
    "gsr": ("Shimmer_GSR", "GSR", False),
    "ppg": ("Shimmer_PPG", "PPG", False),
    "eeg": ("Android_EEG", "EEG", False),
    "accel": ("Shimmer_Accel", "Accel", False),
    "headpose": ("Quest.HeadPose", "MoCap", False),
    "impedance": ("Impedance", "Impedance values", False),
}

EEG_HINTS = {"fp1", "fp2", "f3", "f4", "c3", "c4", "p3", "p4", "o1", "o2", "fz", "cz", "pz"}


def _is_float(text):
    try:
        float(text)
        return True
    except (TypeError, ValueError):
        return False


def _clean_slug_name(stem):
    """Turn e.g. 'markers_touch_markers_pro_186' into 'Touch_Markers_Pro_186'."""
    raw = re.sub(r"^markers?[_-]+", "", stem, flags=re.I).strip("_- ")
    if not raw:
        return "Markers"
    if "quest" in raw.lower() and "event" in raw.lower():
        return "Quest.Events"
    return "_".join(part.capitalize() if part.isalpha() and part.islower() else part for part in raw.split("_"))


def inspect_csv(path, filename=""):
    """Inspect a CSV's header and first non-empty rows to classify it."""
    path = Path(path)
    fname = (filename or path.name).strip()
    stem = Path(fname).stem
    low = stem.lower()

    with open(path, "r", encoding="utf-8-sig", newline="") as file:
        reader = csv.reader(file)
        header = next(reader, None)
        if not header:
            raise ValueError("CSV file is empty.")
        header = [h.strip() for h in header]
        sample_rows = []
        for row in reader:
            if any(cell.strip() for cell in row):
                sample_rows.append([cell.strip() for cell in row])
                if len(sample_rows) >= 5:
                    break

    low_cols = [c.lower() for c in header]

    # 1. Baseline CSV: tension, valence, arousal (optional notes / time / participant)
    if {"tension", "valence", "arousal"}.issubset(set(low_cols)):
        return {"kind": "baseline", "header": header}

    # 2. Daily always-on marker log (data/markers/YYYY-MM-DD.csv): time, lsl_time, recording, stream, marker
    if {"lsl_time", "stream", "marker"}.issubset(set(low_cols)):
        return {
            "kind": "daily_markers",
            "header": header,
            "time_col": low_cols.index("lsl_time"),
            "stream_col": low_cols.index("stream"),
            "marker_col": low_cols.index("marker"),
            "is_lsl_time": True,
        }

    if len(header) < 2:
        raise ValueError("CSV must have a time column and at least one data column.")

    # Locate time column (xdf->csv uses t_s as column 0; safety copy uses lsl_time / t_lsl)
    time_col = 0
    for idx, col in enumerate(low_cols):
        if col in ("t_s", "time_s", "t_lsl", "lsl_time", "timestamp", "time"):
            time_col = idx
            break
    is_lsl_time = low_cols[time_col] in ("t_lsl", "lsl_time")
    val_cols = [i for i in range(len(header)) if i != time_col]
    labels = [header[i] or f"ch{k}" for k, i in enumerate(val_cols)]
    low_labels = [l.lower() for l in labels]

    # Determine whether this is a marker CSV or numeric signal CSV.
    first_vals = [row[val_cols[0]] for row in sample_rows if len(row) > val_cols[0] and row[val_cols[0]] != ""]
    non_numeric = any(not _is_float(v) for v in first_vals)
    is_markers = (
        low.startswith("markers")
        or "marker" in low
        or "events" in low
        or any(l in ("eventmarker", "marker", "event") for l in low_labels)
        or non_numeric
    )

    if is_markers:
        if "quest" in low or any(l == "eventmarker" for l in low_labels):
            name = "Quest.Events"
        elif low.startswith("markers"):
            name = _clean_slug_name(stem)
        else:
            name = stem or "Markers"
        return {
            "kind": "markers",
            "name": name,
            "type": "Markers",
            "markers": True,
            "time_col": time_col,
            "val_cols": val_cols,
            "labels": labels,
            "is_lsl_time": is_lsl_time,
        }

    # Numeric stream type detection matching xdf.py export conventions
    joined_labels = " ".join(low_labels)
    if "gsr" in low or "gsr" in joined_labels:
        name, stype = "Shimmer_GSR", "GSR"
    elif "ppg" in low or "ppg" in joined_labels:
        name, stype = "Shimmer_PPG", "PPG"
    elif "accel" in low or "accel" in joined_labels:
        name, stype = "Shimmer_Accel", "Accel"
    elif "eeg" in low or len(EEG_HINTS & set(low_labels)) >= 2:
        name, stype = "Android_EEG", "EEG"
    elif "headpose" in low or "mocap" in low or {"posx", "posy", "posz"}.issubset(set(low_labels)):
        name, stype = "Quest.HeadPose", "MoCap"
    elif "impedance" in low or "impedance" in joined_labels:
        name, stype = "Impedance", "Impedance values"
    else:
        name, stype = stem or "Signal", ""

    return {
        "kind": "signal",
        "name": name,
        "type": stype,
        "markers": False,
        "time_col": time_col,
        "val_cols": val_cols,
        "labels": labels,
        "is_lsl_time": is_lsl_time,
    }


def load_baseline_csv(path):
    """Read tension, valence, arousal (and optional notes) from a baseline CSV."""
    with open(path, "r", encoding="utf-8-sig", newline="") as file:
        rows = [row for row in csv.DictReader(file) if any((v or "").strip() for v in row.values())]
    if not rows:
        raise ValueError("baseline.csv has no data rows.")
    last = {k.strip().lower(): (v or "").strip() for k, v in rows[-1].items() if k}
    return {
        "tension": int(round(float(last["tension"]))),
        "valence": float(last["valence"]),
        "arousal": float(last["arousal"]),
        "notes": last.get("notes", ""),
    }


def _resolve_track_target(board, info, target="", kind=""):
    """Pick the (track_name, stream_type) to create or replace on `board`."""
    is_markers = bool(info.get("markers"))

    # 1. Explicit drop onto an existing chart row (only apply when marker/signal mode matches)
    if target and target in board.tracks:
        existing = board.tracks[target]
        if existing.markers == is_markers:
            return target, (existing.type or info.get("type", ""))

    # 2. Explicit drop onto a named slot in the Import CSVs panel
    if kind in SLOTS:
        slot_name, slot_type, slot_markers = SLOTS[kind]
        if slot_markers == is_markers:
            if kind == "quest_markers":
                hit = next((t.name for t in board.tracks.values() if t.markers and "quest" in t.name.lower()), None)
                return hit or slot_name, slot_type
            if kind == "other_markers":
                return info.get("name") or slot_name, slot_type
            hit = next((t.name for t in board.tracks.values() if not t.markers and t.type.lower() == slot_type.lower()), None)
            return hit or slot_name, slot_type

    # 3. Auto-detect: reuse existing track of the same name or same stream type
    auto_name = info.get("name", "Signal")
    auto_type = info.get("type", "")
    if auto_name in board.tracks and board.tracks[auto_name].markers == is_markers:
        return auto_name, (board.tracks[auto_name].type or auto_type)
    if not is_markers and auto_type:
        hit = next((t.name for t in board.tracks.values() if not t.markers and t.type.lower() == auto_type.lower()), None)
        if hit:
            return hit, board.tracks[hit].type
    if is_markers and "quest" in auto_name.lower():
        hit = next((t.name for t in board.tracks.values() if t.markers and "quest" in t.name.lower()), None)
        if hit:
            return hit, "Markers"
    return auto_name, auto_type


def recompute_end(board):
    """Recompute board.end from all remaining numeric tracks and markers."""
    end = 0.0
    for track in board.tracks.values():
        if track.markers or not len(track.lo):
            continue
        valid = np.flatnonzero(np.isfinite(track.lo).any(axis=1))
        if len(valid):
            end = max(end, float(valid[-1] + 1) / RATE)
    if board.markers:
        end = max(end, max(float(m[0]) for m in board.markers))
    board.end = end
    return end


def remove_track(board, name):
    """Remove a track (and its markers, if marker track) from `board`."""
    with board.lock:
        removed = board.tracks.pop(name, None)
        board.markers[:] = [m for m in board.markers if m[1] != name]
        recompute_end(board)
    return removed is not None


def _parse_numeric_chunk(lines, expected_cols, time_col, val_cols):
    """Parse a chunk of CSV lines into (t [n], x [n, c]) quickly via np.fromstring with fallback."""
    if not lines:
        return None, None
    # Fast C path when time_col == 0 and all columns are standard comma-separated numbers
    if time_col == 0 and val_cols == list(range(1, expected_cols)):
        joined = ",".join(line.strip() for line in lines if line.strip())
        if joined:
            arr = np.fromstring(joined, dtype=np.float64, sep=",")
            if arr.size == len(lines) * expected_cols:
                mat = arr.reshape(-1, expected_cols)
                return mat[:, 0], mat[:, 1:]

    # Fallback path for blanks, NaNs, or non-contiguous columns
    ts, xs = [], []
    need = max(time_col, max(val_cols))
    for row in csv.reader(lines):
        if len(row) <= need:
            continue
        try:
            t_val = float(row[time_col])
        except ValueError:
            continue
        if not np.isfinite(t_val):
            continue
        vals = []
        for idx in val_cols:
            try:
                vals.append(float(row[idx]))
            except ValueError:
                vals.append(np.nan)
        ts.append(t_val)
        xs.append(vals)
    if not ts:
        return None, None
    return np.asarray(ts, dtype=np.float64), np.asarray(xs, dtype=np.float64)


def _iter_numeric_chunks(path, expected_cols, time_col, val_cols, chunk_size=100000):
    """Yield (t [n], x [n, c]) float64 chunks; uses pandas C parser when installed, else NumPy."""
    try:
        import pandas as pd
    except ImportError:
        pd = None

    if pd is not None:
        try:
            for df in pd.read_csv(path, chunksize=chunk_size, engine="c"):
                if df.empty or df.shape[1] <= max(time_col, max(val_cols)):
                    continue
                t = pd.to_numeric(df.iloc[:, time_col], errors="coerce").to_numpy(dtype=np.float64, copy=False)
                good = np.isfinite(t)
                if not good.any():
                    continue
                x = np.column_stack([
                    pd.to_numeric(df.iloc[:, c], errors="coerce").to_numpy(dtype=np.float64, copy=False)
                    for c in val_cols
                ])
                if not good.all():
                    t, x = t[good], x[good]
                yield t, x
            return
        except Exception:
            pass

    with open(path, "r", encoding="utf-8-sig", newline="") as file:
        file.readline()  # skip header
        while True:
            lines = []
            for _ in range(50000):
                line = file.readline()
                if not line:
                    break
                if line.strip():
                    lines.append(line)
            if not lines:
                break
            t, x = _parse_numeric_chunk(lines, expected_cols, time_col, val_cols)
            if t is not None and len(t):
                yield t, x


def import_into_board(board, path, filename="", target="", kind="", meta=None):
    """Parse `path` and add/replace the corresponding track(s) on `board`.

    Returns a summary dict: {"kind": ..., "tracks": [...], "rows": int, "lsl_zero": float|None}.
    """
    info = inspect_csv(path, filename)
    meta = meta or {}
    lsl_zero = meta.get("lsl_zero")

    if info["kind"] == "baseline":
        return {"kind": "baseline", "baseline": load_baseline_csv(path)}

    if info["kind"] == "daily_markers":
        t_col, s_col, m_col = info["time_col"], info["stream_col"], info["marker_col"]
        grouped = {}
        first_t = None
        with open(path, "r", encoding="utf-8-sig", newline="") as file:
            reader = csv.reader(file)
            next(reader, None)
            for row in reader:
                if len(row) <= max(t_col, s_col, m_col):
                    continue
                if not _is_float(row[t_col]):
                    continue
                t = float(row[t_col])
                stream = row[s_col].strip() or "Markers"
                text = row[m_col].strip()
                if first_t is None or t < first_t:
                    first_t = t
                grouped.setdefault(stream, []).append((t, text))
        if not grouped:
            raise ValueError("Marker CSV has no valid rows.")
        shift = 0.0
        if first_t is not None and first_t > LONGEST / RATE:
            if lsl_zero is None:
                lsl_zero = first_t
            shift = float(lsl_zero)
        with board.lock:
            for stream, items in grouped.items():
                board.tracks[stream] = Track(stream, "Markers", ["marker"], 0.0, markers=True)
                board.markers[:] = [m for m in board.markers if m[1] != stream]
                board.markers.extend((max(0.0, t - shift), stream, text) for t, text in items)
            board.markers.sort()
            recompute_end(board)
        return {
            "kind": "markers",
            "tracks": sorted(grouped),
            "rows": sum(len(v) for v in grouped.values()),
            "lsl_zero": lsl_zero,
        }

    if info["kind"] == "markers":
        track_name, stream_type = _resolve_track_target(board, info, target, kind)
        t_col, val_cols = info["time_col"], info["val_cols"]
        raw_items = []
        with open(path, "r", encoding="utf-8-sig", newline="") as file:
            reader = csv.reader(file)
            next(reader, None)
            for row in reader:
                if len(row) <= t_col or not _is_float(row[t_col]):
                    continue
                t = float(row[t_col])
                parts = [row[i].strip() for i in val_cols if i < len(row) and row[i].strip()]
                text = " ".join(parts)
                if text:
                    raw_items.append((t, text))
        shift = 0.0
        if raw_items and (info["is_lsl_time"] or min(t for t, _ in raw_items) > LONGEST / RATE):
            t_min = min(t for t, _ in raw_items)
            if t_min > LONGEST / RATE:
                if lsl_zero is None:
                    lsl_zero = t_min
                shift = float(lsl_zero)
        with board.lock:
            board.tracks[track_name] = Track(track_name, stream_type or "Markers", info["labels"], 0.0, markers=True)
            board.markers[:] = [m for m in board.markers if m[1] != track_name]
            board.markers.extend((max(0.0, t - shift), track_name, text) for t, text in raw_items)
            board.markers.sort()
            recompute_end(board)
        return {
            "kind": "markers",
            "tracks": [track_name],
            "rows": len(raw_items),
            "lsl_zero": lsl_zero,
        }

    # Numeric signal CSV (streamed in chunks so even 500 MB EEG CSVs stay fast & low-memory)
    track_name, stream_type = _resolve_track_target(board, info, target, kind)
    t_col, val_cols, labels = info["time_col"], info["val_cols"], info["labels"]
    expected_cols = len(labels) + 1

    track = None
    total_rows = 0
    prev_t = None
    first_t = None
    shift = 0.0
    gaps = []

    for t, x in _iter_numeric_chunks(path, expected_cols, t_col, val_cols):
        if track is None:
            # Estimate sampling rate from first chunk's positive time steps
            diffs = np.diff(t[: min(len(t), 4000)])
            pos = diffs[diffs > 0]
            rate = round(float(1.0 / np.median(pos)), 2) if len(pos) else 0.0
            if info["is_lsl_time"] or float(t[0]) > LONGEST / RATE:
                if float(t[0]) > LONGEST / RATE:
                    if lsl_zero is None:
                        lsl_zero = float(t[0])
                    shift = float(lsl_zero)
            track = Track(track_name, stream_type, labels, rate, markers=False)
            first_t = float(t[0] - shift)
            if first_t > GAP:
                gaps.append([0.0, first_t, "no data"])

        t = t - shift
        if prev_t is not None and float(t[0] - prev_t) > GAP:
            gaps.append([prev_t, float(t[0]), "no data"])
        if len(t) > 1:
            for idx in np.flatnonzero(np.diff(t) > GAP):
                gaps.append([float(t[idx]), float(t[idx + 1]), "no data"])
        prev_t = float(t[-1])

        # Feed in ~0.2 s pieces so EEG drift removal matches xdf.board()
        step = max(1, int((track.rate or 100) / 5))
        if track.type.upper() == "EEG":
            for i in range(0, len(t), step):
                track.add(t[i : i + step], x[i : i + step])
        else:
            track.add(t, x)
        total_rows += len(t)

    if track is None or total_rows == 0:
        raise ValueError("CSV file has no valid numeric rows.")

    track.gaps = gaps
    with board.lock:
        board.tracks[track_name] = track
        recompute_end(board)

    return {
        "kind": "signal",
        "tracks": [track_name],
        "rows": total_rows,
        "rate": track.rate,
        "lsl_zero": lsl_zero,
    }
