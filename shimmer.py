"""Shimmer3 GSR+  ->  LSL   (GSR in microsiemens, PPG, accelerometer).

Finds the Shimmer by itself and reconnects by itself when Bluetooth drops.
The three LSL streams are made once and stay up through a drop, so a running
recording simply continues when the samples come back.

On its own, without the page:    python shimmer.py [port]
"""

import glob
import sys
import threading
import time

from pylsl import StreamInfo, StreamOutlet, local_clock
from pyshimmer import DEFAULT_BAUDRATE, EChannelType, ShimmerBluetooth
from pyshimmer.dev.channels import ESensorGroup
from serial import Serial
from serial.tools import list_ports

STOP_STREAMING = b"\x20"

# stream -> (type, unit, channel labels)
STREAMS = {
    "Shimmer_GSR": ("GSR", "microsiemens", ["GSR_uS"]),
    "Shimmer_PPG": ("PPG", "adc", ["PPG_raw"]),
    "Shimmer_Accel": ("Accel", "raw", ["Accel_X", "Accel_Y", "Accel_Z"]),
}
ACCEL = (EChannelType.ACCEL_LN_X, EChannelType.ACCEL_LN_Y, EChannelType.ACCEL_LN_Z)
RESISTORS = [40_200.0, 287_000.0, 1_000_000.0, 3_300_000.0]   # GSR range -> reference resistor
SILENCE = 5.0   # seconds without a sample before the link counts as lost
OPEN_WAIT = 20.0   # seconds to wait for a port to open before moving on (the open itself goes on)


def microsiemens(raw):
    """The Shimmer's 16-bit GSR word as skin conductance (formula from the Shimmer guide)."""
    adc = raw & 0x3FFF                      # low 14 bits: the reading; top 2 bits: the range
    scaled = adc * (3.0 / 4095.0) / 0.5 - 1.0
    if adc == 0 or scaled <= 0:             # electrodes off, or outside this range
        return float("nan")
    return 1_000_000.0 * scaled / RESISTORS[raw >> 14 & 0x03]


def ports(first=""):
    """Serial ports that may be the Shimmer, the most likely first."""
    found = glob.glob("/dev/cu.*Shimmer*")                      # macOS: the port carries the name
    for port in list_ports.comports():
        hardware = (port.hwid or "").upper()
        if "BTHENUM" in hardware and "000000000000" not in hardware:   # Windows: a paired Bluetooth device
            found.append(port.device)
    return ([first] if first else []) + [p for p in found if p != first]


def bounded(action, seconds):
    """Run action() but give up after `seconds`: pyshimmer itself waits for the device forever."""
    box = {}

    def work():
        try:
            box["value"] = action()
        except Exception as error:
            box["error"] = error

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        raise TimeoutError("no answer from the device")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def hush(serial):
    """Stop a Shimmer that is still streaming from an earlier run or an unclean exit.

    Its data packets would otherwise mix into pyshimmer's handshake and cost a 20 s timeout.
    macOS Bluetooth RFCOMM takes a moment after open() before accepting bytes.
    """
    try:
        time.sleep(0.2)
        for _ in range(3):
            serial.write(STOP_STREAMING)
            serial.flush()
            time.sleep(0.3)
            serial.reset_input_buffer()
            if not serial.in_waiting:
                break
    except Exception:
        pass


class Opening:
    """One open of a serial port, on a thread of its own.

    On a Mac the open is the Bluetooth connect itself: the system can hold it for a long
    time and nothing can interrupt it. So the Shimmer thread waits for it only so long, and
    comes back to the same open later instead of standing still or starting a second one.
    """

    def __init__(self, port):
        self.since = time.monotonic()
        self.serial = self.error = None
        self.wanted = True
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._work, args=(port,), daemon=True)
        self.thread.start()

    def _work(self, port):
        try:
            serial = Serial(port, DEFAULT_BAUDRATE, write_timeout=2)
        except Exception as error:
            self.error = error
            return
        with self.lock:
            if self.wanted:
                self.serial = serial
                return
        serial.close()      # given up in the meantime

    def going(self, seconds):
        """Wait up to `seconds`; True if the system still has not answered."""
        self.thread.join(seconds)
        return self.thread.is_alive()

    def drop(self):
        """Give the open up: its port is closed as soon as the system hands it over."""
        with self.lock:
            self.wanted = False
            serial, self.serial = self.serial, None
        if serial:
            try:
                bounded(serial.close, 5)
            except Exception:
                pass


class Shimmer:
    def __init__(self, port="", rate=128.0, log=print, found=lambda port: None):
        self.port = port          # tried first: the port that worked last time, or one typed in
        self.rate = rate
        self.log = log
        self.found = found        # called with the port once it works, so it can be remembered
        self.status = "starting"  # one line for the page
        self.said = ""            # the last status written to the log
        self.connected = False
        self.outlets = None       # made at the first connection, then kept for good
        self.opening = {}         # port -> an open of it that the system has not finished
        self.last = 0.0           # when the newest sample arrived
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def close(self):
        """Stop streaming and free the port."""
        self.running = False
        self.thread.join(15)

    def _say(self, text, detail=""):
        """Set the status; write it to the log only when it changes."""
        self.status = text
        if text != self.said:
            self.said = text
            self.log(f"Shimmer: {text} {detail}".rstrip())

    def _run(self):
        while self.running:
            if self.port.lower() == "off":      # typed on the page for a session without the Shimmer
                self._drop()
                self._say("switched off (its port is set to 'off')")
                time.sleep(1)
                continue
            failed = {}
            candidates = ports(self.port)
            self._drop(candidates)
            for port in candidates:
                try:
                    self._stream(port)      # returns when the link is lost
                    break
                except Exception as error:
                    failed[port] = error
            else:
                self._say(f"not found (tried {', '.join(failed)}) - is it switched on and paired?"
                          if failed else "no paired Bluetooth device found",
                          "; ".join(f"{port}: {error}" for port, error in failed.items()))
            time.sleep(2)

    def _open(self, port):
        """The open port. An open the system has not finished stays for the next round."""
        opening = self.opening.get(port) or Opening(port)
        self.opening[port] = opening
        if opening.going(OPEN_WAIT):
            waited = time.monotonic() - opening.since
            raise TimeoutError(f"the system has been opening it for {waited:.0f} s")
        del self.opening[port]
        if opening.error:
            raise opening.error
        return opening.serial

    def _drop(self, keep=()):
        """Give up the opens still going on ports other than `keep`."""
        for port in [port for port in self.opening if port not in keep]:
            self.opening.pop(port).drop()

    def _stream(self, port):
        self.status = f"trying {port}"
        serial = self._open(port)
        shim = ShimmerBluetooth(serial)
        reachable = False       # True while a "stop" can still reach the Shimmer
        try:
            bounded(lambda: hush(serial), 5)
            name, rate = bounded(lambda: self._setup(shim), 20)
            if not self.outlets:
                self.outlets = {stream: self._outlet(stream, rate) for stream in STREAMS}
            shim.add_stream_callback(self._sample)
            reachable = True
            bounded(shim.start_streaming, 5)
            self.last = time.monotonic()
            self.port = port
            self.found(port)
            self.connected = True
            self._drop()        # opens still going on other ports are not needed any more
            self._say(f"streaming - {name} on {port}, {rate:g} Hz")
            while self.running and time.monotonic() - self.last < SILENCE:
                time.sleep(0.5)
            if self.running:
                reachable = False
                self._say(f"no samples for {SILENCE:g} s - reconnecting")
        finally:
            self.connected = False
            # A lost link gets no "stop": its answer cannot come, and a byte that cannot be
            # sent can keep a Mac from closing the port, so the next open never gets through.
            # Whatever else is still unsent is dropped before the close for the same reason.
            steps = [serial.reset_output_buffer, shim.shutdown, serial.close]
            for step in ([shim.stop_streaming] if reachable else []) + steps:
                try:
                    bounded(step, 5)
                except Exception:
                    pass

    def _setup(self, shim):
        shim.initialize()
        name = shim.get_device_name()
        shim.set_sensors([ESensorGroup.GSR, ESensorGroup.CH_A13,      # CH_A13 is the PPG input
                          ESensorGroup.ACCEL_LN])
        shim.set_sampling_rate(self.rate)
        return name, shim.get_sampling_rate()    # the device picks the nearest rate it supports

    @staticmethod
    def _outlet(stream, rate):
        kind, unit, labels = STREAMS[stream]
        info = StreamInfo(stream, kind, len(labels), rate, "float32", stream)
        channels = info.desc().append_child("channels")
        for label in labels:
            channel = channels.append_child("channel")
            channel.append_child_value("label", label)
            channel.append_child_value("unit", unit)
        return StreamOutlet(info)

    def _sample(self, packet):
        """Called by pyshimmer for every sample the device sends."""
        try:
            gsr = microsiemens(int(packet[EChannelType.GSR_RAW]))
            ppg = float(packet[EChannelType.INTERNAL_ADC_13])
            accel = [float(packet[axis]) for axis in ACCEL]
        except KeyError:
            return
        ts = local_clock()
        self.outlets["Shimmer_GSR"].push_sample([gsr], ts)
        self.outlets["Shimmer_PPG"].push_sample([ppg], ts)
        self.outlets["Shimmer_Accel"].push_sample(accel, ts)
        self.last = time.monotonic()


if __name__ == "__main__":
    shimmer = Shimmer(*sys.argv[1:2])
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        shimmer.close()
