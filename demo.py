"""Pretend devices, to try the page without any hardware:    python demo.py

It puts streams shaped like the real ones on LSL (GSR, PPG, 32-channel EEG, head
pose, two marker streams).  The app itself never uses this file.  The page
remembers streams it has seen; afterwards take the Demo ones off again with
"Remove from the page".
"""

import math
import random
import time

from pylsl import StreamInfo, StreamOutlet

EEG = [f"E{i + 1}" for i in range(32)]
POSE = ["PosX", "PosY", "PosZ", "RotX", "RotY", "RotZ", "RotW"]


def outlet(name, kind, labels, rate, form="float32"):
    info = StreamInfo(name, kind, len(labels), rate, form, "demo_" + name)
    channels = info.desc().append_child("channels")
    for label in labels:
        channels.append_child("channel").append_child_value("label", label)
    return StreamOutlet(info)


# name -> (outlet, rate, a function giving the sample at second t)
STREAMS = {
    "Demo.GSR": (outlet("Demo.GSR", "GSR", ["GSR_uS"], 128), 128,
                 lambda t: [4 + math.sin(t / 20) + 0.4 * math.sin(t / 3)]),
    "Demo.PPG": (outlet("Demo.PPG", "PPG", ["PPG_raw"], 128), 128,
                 lambda t: [1800 + 300 * max(0.0, math.sin(t * 7.5)) ** 3]),
    "Demo.EEG": (outlet("Demo.EEG", "EEG", EEG, 500), 500,
                 lambda t: [2000 + 300 * i + 40 * t + 20 * math.sin(t * 63 + i) + random.gauss(0, 8)
                            for i in range(32)]),
    "Demo.HeadPose": (outlet("Demo.HeadPose", "MoCap", POSE, 50), 50,
                      lambda t: [math.sin(t / 4), 1.6 + 0.02 * math.sin(t), math.cos(t / 4), 0, math.sin(t / 8), 0, 1]),
}
events = outlet("Demo.Events", "Markers", ["EventMarker"], 0, "string")
touch = outlet("Demo.Touch", "Markers", ["ch0"], 0, "string")

print("Demo streams are on LSL. Ctrl-C stops them.")
start, sent, trials, touches = time.time(), dict.fromkeys(STREAMS, 0), 0, 0
while True:
    time.sleep(0.02)
    elapsed = time.time() - start
    for name, (out, rate, sample) in STREAMS.items():
        while sent[name] < elapsed * rate:
            out.push_sample(sample(sent[name] / rate))
            sent[name] += 1
    if elapsed > trials * 6:            # an event every 6 s...
        trials += 1
        events.push_sample([f"trial_start:{trials}"])
    if elapsed > touches * 6 + 2:       # ...and a touch 2 s after it
        touches += 1
        touch.push_sample(["touch"])
