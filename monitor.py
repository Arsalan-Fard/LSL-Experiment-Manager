"""Listens to every LSL stream on the network: for the live charts, the marker
backup, the safety copy of a session and the warnings.  It only listens - no stream
and no recorder is changed.
"""

import csv
import re
import threading
import time
from datetime import datetime

import numpy as np
import pylsl

from charts import GAP, Board, Track
from recording import Recording
from safety import Copy

IDLE = 60   # seconds of the past kept while no session runs (the page then shows the last 30)


class Source:
    """One stream being listened to."""

    def __init__(self, track):
        self.track = track
        self.inlet = None
        self.host = ""
        self.present = False   # on the network right now
        self.quiet = True      # nothing arrives although it should
        self.last = None       # LSL time of its newest sample
        self.retry = 0.0       # when the next connection may be tried...
        self.wait = 0.0        # ...and the pause after that one (it grows while nothing comes)
        self.again = False     # this connection replaces one that went quiet
        self.uid = ""          # which start of the stream the connection is to


class Monitor:
    def __init__(self, recordings, backup, copies, known, log, changed, on_save=None, on_participant=None):
        self.board = Board()
        self.recording = Recording(recordings)
        self.backup = backup    # folder of the marker backup
        self.copies = copies    # folder of the safety copies
        self.copy = None        # the safety copy of the running session
        self.known = known      # {stream name: type, labels, rate, markers} - remembered between runs
        self.log, self.changed = log, changed
        self.on_save = on_save              # called with (participant, board, origin) when a session ends
        self.on_participant = on_participant  # returns/registers participant for a LabRecorder .xdf
        self.zero = pylsl.local_clock()   # the LSL time shown as 0 on the charts
        self.running = False              # a session runs: the charts grow from 0
        self.participant = ""             # participant currently being recorded
        self.origin = ""                  # what time 0 of the session is, in words
        self.file = None                  # the newest recording that was noticed
        self.sources = {}
        for name, facts in known.items():
            self._add(Track(name, **facts))
        threading.Thread(target=self._run, daemon=True).start()

    def forget(self, name):
        """Take a stream that is no longer used off the page."""
        with self.board.lock:
            self.sources.pop(name, None)
            self.board.tracks.pop(name, None)
            if self.known.pop(name, None):
                self.changed()

    def start(self, participant):
        """Begin a session (the Start button): the charts count from now."""
        safe = re.sub(r"[^\w-]+", "_", participant) or "session"
        with self.board.lock:
            self.participant = participant
            self._begin(pylsl.local_clock(), "when you pressed Start; it moves to the start of the recording", safe)
        self.log(f"session started ({participant})")

    def stop(self):
        """End the session: save its charts for the participant and return to live preview."""
        with self.board.lock:
            was = self.running
            who, origin = self.participant, self.origin
            self.running = False
            self.participant = ""
            if self.copy:
                self.copy.close()
            self.copy = None
        if was and who and self.on_save:
            try:
                self.on_save(who, self.board, origin)
            except Exception as error:
                self.log(f"could not save charts for {who}: {error!r}")
        if was:
            self.log(f"session stopped ({who})" if who else "session stopped")

    def _begin(self, zero, origin, name):
        """The charts start again at 0, and a new safety copy starts with them."""
        self.zero, self.origin, self.running = zero, origin, True
        self.board.end = 0.0
        self.board.markers.clear()
        for track in self.board.tracks.values():
            track.clear()
        if self.copy:
            self.copy.close()
        self.copy = Copy(self.copies / f"{name}_{datetime.now():%Y-%m-%d_%H-%M-%S}", self.log)
        self.log(f"safety copy: {self.copy.folder}")

    def _add(self, track):
        self.board.tracks[track.name] = track
        self.sources[track.name] = Source(track)
        return self.sources[track.name]

    def _run(self):
        resolver = pylsl.ContinuousResolver(forget_after=5)
        beat = 0
        while True:
            time.sleep(0.1)
            now = pylsl.local_clock()
            try:
                if beat % 10 == 0 or self._due(now):
                    self._connect(resolver.results(), now)
                with self.board.lock:
                    self.board.end = now - self.zero
                    for source in self.sources.values():
                        self._pull(source, now)
                    if beat % 10 == 0:
                        self._check_file(now)
                        if self.copy:
                            self.copy.save()
                    if not self.running and self.board.end > 2 * IDLE:
                        old = float(int(self.board.end - IDLE))     # no session: the past is not kept
                        self.zero += old
                        self.board.drop(old)
            except Exception as error:      # one odd stream must not stop the monitor
                self.log(f"monitor: {error!r}")
                time.sleep(1)
            beat += 1

    def _due(self, now):
        """A stream that is on the network lost its connection: the next one is not kept waiting."""
        return any(s.present and not s.inlet and now >= s.retry for s in self.sources.values())

    def _connect(self, found, now):
        """Open a connection to every stream that has none, and a fresh one to a stream that
        went quiet: its connection may have died although the device still sends. The old
        connection stays in use until then, so samples that return are seen at once."""
        newest = {}
        for info in found:      # two streams under one name: the newer one is the live one
            if info.name() not in newest or info.created_at() > newest[info.name()].created_at():
                newest[info.name()] = info
        for name, source in list(self.sources.items()):
            source.present = name in newest
            if not source.present:          # gone: when it is back, connect at once
                source.retry = source.wait = 0.0
        for name, info in newest.items():
            source = self.sources.get(name)
            anew = bool(source and source.inlet) and info.uid() != source.uid   # the device started the stream again
            if source and (now < source.retry or source.inlet and not source.quiet and not anew):
                continue
            inlet, labels = _open(info)
            if len(labels) != info.channel_count():
                labels = [f"ch{i + 1}" for i in range(info.channel_count())]
            with self.board.lock:
                if not source or inlet and source.track.labels != labels:
                    markers = info.channel_format() == pylsl.cf_string or "marker" in info.type().lower()
                    source = self._add(Track(name, info.type(), labels, info.nominal_srate(), markers))
                    self.known[name] = {"type": info.type(), "labels": labels,
                                        "rate": info.nominal_srate(), "markers": markers}
                    self.changed()
                    self.log(f"{name}: found")
                    source.last = now       # a new stream gets a moment before it can count as silent
                elif inlet:
                    source.again = source.last is not None
                if inlet:
                    source.inlet, source.host, source.uid = inlet, info.hostname(), info.uid()
                source.present = True
                source.retry, source.wait = now + source.wait, min(max(source.wait * 2, GAP), 30)

    def _pull(self, source, now):
        """Take the new samples of one stream, and notice when none come."""
        track = source.track
        samples, stamps = [], []
        if source.inlet:
            try:
                samples, stamps = source.inlet.pull_chunk(timeout=0.0, max_samples=4096)
            except Exception:           # the stream has left the network; if it was started
                source.inlet, source.retry, source.wait = None, now + 0.5, 0.0     # again, it is listed in half a second
        if stamps:
            if self.copy:
                self.copy.add(track, stamps, samples)
            seconds = np.asarray(stamps) - self.zero
            if track.markers:
                for second, sample in zip(seconds, samples):
                    self._marker(track.name, float(second), " ".join(map(str, sample)))
            else:
                track.add(seconds, samples)
            if source.again and not track.markers:
                # The old connection had died although the device kept sending. Marker
                # streams cannot show that, so those of the same device are reconnected too.
                for other in self.sources.values():
                    if other.track.markers and other.host == source.host:
                        other.inlet, other.retry, other.wait = None, 0.0, 0.0
            source.last, source.retry, source.wait, source.again = now, 0.0, 0.0, False

        if track.markers or not track.rate:
            quiet = not source.present
        else:
            quiet = source.last is None or now - source.last > GAP
        source.quiet = quiet
        since = (source.last or self.zero) if quiet else now
        if track.flag("no signal", quiet, since - self.zero):
            self.log(f"{track.name}: {'no signal' if quiet else 'signal is back'}")

    def _marker(self, stream, second, text):
        self.board.markers.append((second, stream, text))
        del self.board.markers[:-20000]
        path = self.backup / f"{datetime.now():%Y-%m-%d}.csv"
        new = not path.exists()
        with open(path, "a", newline="", encoding="utf-8") as file:
            rows = csv.writer(file)
            if new:
                rows.writerow(["time", "lsl_time", "recording", "stream", "marker"])
            rows.writerow([datetime.now().isoformat(timespec="milliseconds"), f"{second + self.zero:.6f}",
                           self.file.name if self.file and self.recording.active else "", stream, text])

    def _check_file(self, now):
        """Compare what reaches LabRecorder's file with what is on the network."""
        file = self.recording
        was_active = file.active
        file.poll()
        if file.active and file.path != self.file:
            # Save any previous participant's finished session before switching to a new recording.
            prev_who, prev_origin = self.participant, self.origin
            if self.running and prev_who and self.board.end > 1.0 and self.on_save:
                try:
                    self.on_save(prev_who, self.board, prev_origin)
                except Exception as error:
                    self.log(f"could not save charts for {prev_who}: {error!r}")
            # A new recording: a session begins (again), with the recording's start as time zero.
            self.file = file.path
            match = re.search(r"sub-([^_.]+)", file.path.name)
            who = match.group(1) if match else self.participant
            if self.on_participant:
                who = self.on_participant(who) or who
            self.participant = who
            self._begin(now - (time.time() - file.started), "the start of " + file.path.name, file.path.stem)
            self.log(f"recording started: {file.path.name}" + (f" ({who})" if who else ""))
        elif was_active and not file.active:
            if self.participant and self.on_save:
                try:
                    self.on_save(self.participant, self.board, self.origin)
                except Exception as error:
                    self.log(f"could not save charts for {self.participant}: {error!r}")
            self.log(f"recording stopped: {self.file.name}")
        end = self.board.end = now - self.zero

        for source in self.sources.values():
            track, entry = source.track, file.streams.get(source.track.name)
            if track.markers:
                sending = source.present
            else:
                sending = source.last is not None and now - source.last < GAP
            if not (file.active and sending and end > 5):
                missing = False
            elif entry is None:             # LabRecorder was started without this stream
                missing = True
            elif track.markers:             # the file must hold the markers this app received
                received = sum(1 for m in self.board.markers if m[1] == track.name and m[0] < end - 5)
                missing = entry["n"] < received - 1
            else:                           # the file must keep getting its samples
                missing = time.monotonic() - entry["seen"] > 8
            if track.flag("not recorded", missing, end) and file.active:
                self.log(f"{track.name}: " + ("NOT REACHING THE RECORDING" if missing
                                              else "reaching the recording again"))


def _open(info):
    """A connection to a stream, and its channel names. (None, []) when the stream does not
    answer: one that has just left the network stays listed for a few seconds."""
    inlet = pylsl.StreamInlet(info, max_buflen=60, recover=False, processing_flags=pylsl.proc_clocksync)
    try:
        inlet.open_stream(timeout=1)        # from this moment its samples are kept for us
        labels = _labels(inlet.info(timeout=2))
    except Exception:
        return None, []
    try:
        inlet.time_correction(timeout=2)    # so that reading samples never has to wait for it
    except Exception:
        pass
    return inlet, labels


def _labels(info):
    """The channel names a stream describes itself with."""
    labels = []
    channel = info.desc().child("channels").child("channel")
    while not channel.empty():
        labels.append(channel.child_value("label"))
        channel = channel.next_sibling("channel")
    return labels
