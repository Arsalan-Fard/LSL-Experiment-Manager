"""The safety copy: every sample a session receives, written at once to one CSV file
per stream.  LabRecorder's .xdf stays the recording to analyse; this copy is for the day
a stream did not reach it, or LabRecorder was not recording at all.

The first column, lsl_time, is the time on this computer's LSL clock.  The time stamps
in the .xdf are on the same clock, so a stream from here lines up with the file.
"""

import csv
import re


class Copy:
    def __init__(self, folder, log):
        self.folder, self.log = folder, log
        self.files = {}     # Track -> its open file
        self.error = ""     # why the copy stopped, if it did

    def add(self, track, stamps, samples):
        """Append new samples of one stream."""
        if self.error:
            return
        try:
            file = self.files.get(track) or self._open(track)
            if track.markers:
                csv.writer(file).writerows([f"{t:.6f}", " ".join(map(str, x))] for t, x in zip(stamps, samples))
            else:
                line = ",".join(["%.6f"] + ["%.9g"] * len(samples[0])) + "\n"     # 9 digits hold a float32 exactly
                file.write("".join(line % (t, *x) for t, x in zip(stamps, samples)))
        except OSError as error:
            self._fail(error)

    def _open(self, track):
        """A new file for a stream. A stream that comes back with other channels gets a second file."""
        self.folder.mkdir(parents=True, exist_ok=True)
        name = re.sub(r"[^\w.-]+", "_", track.name)
        path, number = self.folder / f"{name}.csv", 1
        while path.exists():
            number += 1
            path = self.folder / f"{name}_{number}.csv"
        file = self.files[track] = open(path, "w", newline="", encoding="utf-8")
        csv.writer(file).writerow(["lsl_time", *(["marker"] if track.markers else track.labels)])
        return file

    def save(self):
        """Hand what was written to the disk. Called every second, so a crash loses no more than that."""
        try:
            for file in self.files.values():
                file.flush()
        except OSError as error:
            self._fail(error)

    def close(self):
        try:
            for file in self.files.values():
                file.close()
        except OSError as error:
            self._fail(error)
        self.files = {}

    def _fail(self, error):     # a full disk must not stop the charts: the copy ends, the rest goes on
        if not self.error:
            self.error = str(error)
            self.log(f"SAFETY COPY STOPPED: {error}")
