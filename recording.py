"""Follows the .xdf file LabRecorder is writing, to see which streams really
reach the file.  It only reads; LabRecorder and the file are never touched.

An XDF file is a row of chunks:  [size of length][length][tag][content].
Tag 1 is the file's header (its start time), tag 2 a stream's header (its
name), tag 3 a block of a stream's samples, tag 6 a stream's footer (written
when the recording ends).  Reading just those few bytes of every chunk is
enough to count what each stream wrote.
"""

import time
from datetime import datetime
import xml.etree.ElementTree as ET
from pathlib import Path

FILE, HEADER, SAMPLES, FOOTER = 1, 2, 3, 6


class Recording:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.path = None       # the newest .xdf file in the folder
        self.active = False    # True while that file keeps growing
        self.started = 0.0     # when it was created (time.time)
        self.streams = {}      # name -> {"n": samples in the file, "seen": when the last block came}
        self._names = {}       # stream number in the file -> name
        self._size = self._read_to = 0
        self._grew = -1e9      # when the file last grew (time.monotonic)

    def poll(self):
        """Look at the folder and the file again (call about once a second)."""
        try:
            files = list(self.folder.rglob("*.xdf")) if self.folder.is_dir() else []
            newest = max(files, key=lambda path: path.stat().st_mtime, default=None)
            if newest:
                with open(newest, "rb") as file:
                    size = file.seek(0, 2)
                    if newest != self.path or size < self._size:    # another file, or this one written anew
                        self.path, self.streams, self._names = newest, {}, {}
                        self._size, self._read_to, self._grew = size, 4, -1e9   # it begins with "XDF:"
                        self.started = _created(newest)
                    elif size > self._size:
                        self._size, self._grew = size, time.monotonic()
                        self._read(file, size)
        except OSError:
            pass
        self.active = time.monotonic() - self._grew < 5

    def _read(self, file, size):
        now = time.monotonic()
        while True:
            file.seek(self._read_to)
            head = file.read(24).ljust(24, b"\0")
            width = head[0]                              # bytes used by the length: 1, 4 or 8
            if width not in (1, 4, 8):
                return
            length = int.from_bytes(head[1:1 + width], "little")
            end = self._read_to + 1 + width + length
            if end > size:                               # this chunk is still being written
                return
            body = head[1 + width:]
            tag, stream = int.from_bytes(body[:2], "little"), int.from_bytes(body[2:6], "little")
            if tag == FILE:
                file.seek(self._read_to + 3 + width)
                self.started = _start(file.read(length - 2), self.started)
            elif tag == HEADER:
                file.seek(self._read_to + 7 + width)
                try:
                    name = ET.fromstring(file.read(length - 6)).findtext("name") or ""
                except ET.ParseError:
                    name = ""
                self._names[stream] = name
                self.streams[name] = {"n": 0, "seen": now}
            elif tag == SAMPLES and stream in self._names:
                count = int.from_bytes(body[7:7 + body[6]], "little")
                entry = self.streams[self._names[stream]]
                entry["n"] += count
                entry["seen"] = now
            elif tag == FOOTER:                          # the recording has ended
                self._grew = -1e9
            self._read_to = end


def _created(path):
    info = path.stat()
    return getattr(info, "st_birthtime", info.st_ctime)


def _start(xml, created):
    """When the recording began: the file's creation time, unless the start time written
    inside the file disagrees (Windows gives a file name that is used again its old creation time)."""
    try:
        written = datetime.fromisoformat(ET.fromstring(xml).findtext("datetime")).timestamp()
    except (ET.ParseError, TypeError, ValueError):
        return created
    return created if abs(created - written) < 2 else written
