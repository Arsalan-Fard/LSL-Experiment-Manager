# LSL Experiment Manager

One page for a recording session: it connects the Shimmer GSR to LSL, shows every
LSL stream live (GSR, PPG, EEG, head pose, markers), warns on the chart when a stream
stops or does not reach the recording, saves the baseline form, and turns a finished
`.xdf` into CSV files.

It only listens. It never starts, stops or changes LabRecorder, and it does not touch
the streams of other devices. LabRecorder does the recording and the time
synchronisation; this app shows what is happening, and keeps its own safety copy of
every session (see below).

## Start

Windows, in a terminal in this folder:

    run.bat

Mac:

    sh run.sh

The first run installs the Python packages into a folder next to the code (internet
needed once). The page opens at http://localhost:8770. Stop with Ctrl-C.
`run.bat 8771` uses another port; `run.bat --no-browser` does not open the page.

Do not run it together with the old app: only one program can hold the Shimmer's port.

## A session

1. Start this app. The Shimmer is found and connected by itself (top of the page).
   The charts show only the last 30 seconds: enough to see that every device sends.
2. On the left, press "+ Add participant": the new one gets the next number (after P014
   comes P015) and is chosen. Double-click a name to change it. Or click a participant
   that is already in the list.
3. Start LabRecorder by hand, as before. Set its **Study Root** to this app's
   `data\recordings` folder — or type the folder LabRecorder saves to into
   "LabRecorder saves to" at the bottom of the page. That is how the page notices a
   recording.
4. In LabRecorder: Update, select all streams, Start. The page says "Recording …", the
   session starts by itself and time 0 of the charts is the start of the recording.
   ("Start" above the charts does the same by hand, for a session without LabRecorder
   or a look before it; time 0 then moves to the recording when LabRecorder starts.)
5. Fill in the baseline form at the top: move the tension slider, and press or drag on
   the grid for valence and arousal (the arrow keys fine-tune). Press
   "Save baseline for …": it is saved for the participant chosen on the left. A form
   that is not saved yet is kept while you look at another participant, until the page
   is closed. A baseline keeps the name it was saved under: rename first, then save.
6. Watch the charts. A red band means something is wrong (see below).
7. Stop LabRecorder. At the bottom of the page press "Open" next to the recording (or
   drop any `.xdf` there). The CSV files are written and the charts switch to the
   recording as LSL saved it.
8. "Stop" above the charts ends the session: the charts go back to the last 30 seconds.

## VR Casting

The **VR Casting** panel above the charts shows and automatically records the participant's headset view in two ways:

- **Cast Quest** — streams directly from the headset over USB or local Wi-Fi ADB (no internet needed; uses `adb` + `ffmpeg`, automatically cropped to Left eye, Right eye, or Both eyes) and saves a crash-safe H.264 `.mp4` video. To set up wireless ADB after a Quest reboot, plug in USB briefly and press **Enable Wi-Fi** (it switches the Quest to TCP/IP and fills in its IP).
- **Share window / tab** — embeds an existing `scrcpy` window, Horizon Cast browser tab, or screen right inside the panel (works in any browser with no extra backend tools) and records it chunk-by-chunk (`.mp4` or `.webm`, flushed every 3 seconds).

While **Record video** is checked (on by default), videos are saved to `data\videos\<participant>_<date>_<time>.<mp4|webm>` alongside a matching `.json` file containing `started_lsl` and `ended_lsl` timestamps so the video can be aligned with the LSL streams. Press **Videos folder** to open `data\videos\`.

## The charts

- Before a session only the last 30 seconds are shown, and nothing older is kept.
- In a session time 0 stays at the left; the charts squeeze together as it grows.
  "Last 30 s" shows the newest part. Drag across a chart to zoom, double-click to go back.
- Marker streams are rows at the top; every marker is also a line through all charts.
  For `Quest.Events`, turnstile timer triggers (`barrier_trigger` / `barrier_timer_start` / `timer_trigger`) are drawn in **green**, and valence/arousal/tension ratings are drawn in **blue** as compact `V#` / `A#` (scaled to `-5..5`) and `T#` labels.
- **Importing existing CSVs for a participant** — select or add a participant on the left, then either drag exported `.csv` files (`gsr.csv`, `ppg.csv`, `eeg.csv`, `accel.csv`, `headpose.csv`, `markers_quest_events.csv`, `baseline.csv`, …) directly onto the chart area (or onto an existing chart row to replace that row), or click **Import CSVs** to open the collapsible per-field drop panel.
- EEG shows one channel; the list next to it switches the channel or shows all.
  For display only, slow drift is taken out of EEG. Saved data is never changed.
- Red bands:
  - **no signal** — the stream stopped sending. The band ends when it is back.
  - **not recorded** — the stream is sending, but its samples are not arriving in the
    `.xdf` that LabRecorder is writing (for example a stream that appeared after Start,
    or one LabRecorder lost). In LabRecorder: stop, Update, select it, start again.
  - **no data** — when looking at a finished recording: a hole in that stream.
- The page remembers the streams it has seen, so a missing device is shown as
  "no signal" from the start. "Remove from the page" forgets one.

The "not recorded" check reads the growing `.xdf` file (read-only) and counts what each
stream has written. Nothing is added to LSL or LabRecorder for it.

## The safety copy

While a session runs, the app writes every sample and marker it receives to
`data\backup\<name>_<date>_<time>\`, one CSV file per stream. The chip at the top of the
page names the folder. It is for the day a stream did not reach the `.xdf`, or
LabRecorder was not recording at all; the `.xdf` stays the recording to analyse.

- A new copy starts whenever the charts start at 0: with "Start" (named after the
  participant) and when LabRecorder starts recording (named after the `.xdf`).
  "Stop" ends it.
- The files are handed to the disk every second. If the app crashes or is closed, they
  hold everything up to the last second.
- The first column, `lsl_time`, is this computer's LSL clock in seconds — the clock the
  time stamps of the `.xdf` are on (`pyxdf.load_xdf`), so a stream from the copy lines up
  with the streams in the file. In the CSV files made from an `.xdf`, `t_s` counts from
  the first sample of the recording instead.
- The times are those the samples arrived with, as in the `.xdf` itself. When pyxdf
  loads an `.xdf` it also smooths the timing of regular streams (and so do the CSV files
  made from it); the copy is not smoothed, so single samples can sit some milliseconds
  off against those.
- After a crash the last line of a file can be cut short.
- With EEG a session takes a few hundred MB. Old folders can be deleted by hand.

## Shimmer

- First run: every paired Bluetooth port is tried until the Shimmer answers. That port
  is saved and tried first from then on. On a Mac the port is found by its name.
- "Shimmer port" at the bottom: leave empty for automatic, type a port (`COM7`) to
  force one, or type `off` for a session without the Shimmer.
- If Bluetooth drops, the app reconnects by itself. The LSL streams stay up the whole
  time, so LabRecorder keeps recording and the data continues after the gap. No restart.
- The streams are called `Shimmer_GSR`, `Shimmer_PPG`, `Shimmer_Accel` (the old app
  added the port, e.g. `Shimmer_GSR_COM7`).
- Only the connector, without the page: `.venv\Scripts\python shimmer.py`

## Where things are saved

Everything is in `data` inside this folder:

| | |
|---|---|
| `data\recordings\` | where LabRecorder should save (its Study Root) |
| `data\imported\` | `.xdf` files dropped on the page |
| `data\csv\<recording>\` | the CSV files of a recording: `gsr.csv`, `ppg.csv`, `accel.csv`, `eeg.csv`, `headpose.csv`, `markers_….csv`, `baseline.csv`, `notes.txt` |
| `data\participants\<id>\` | saved session charts for each participant (shown when you select them on the left) |
| `data\videos\` | recorded VR cast videos (`.mp4` / `.webm`) plus `.json` sidecar files with LSL start/end timestamps |
| `data\baseline.csv` | every saved baseline form (time, participant, tension, valence, arousal, notes) |
| `data\backup\<session>\` | the safety copy of a session: one CSV per stream, `lsl_time` and the channels |
| `data\markers\<date>.csv` | every marker the app received (also outside a session), written at once |
| `data\logs\<date>.log` | what happened and when (found, no signal, not recorded, …) |
| `data\settings.json` | Shimmer port, recordings folder, participants, streams seen |

In the CSV files `t_s` is seconds since the first sample of the recording, on LSL's
synchronised clock.

## If something is wrong

- **A device's streams do not show up** — the same streams must be visible in
  LabRecorder. The addresses of the headset and the EEG phone are in `lsl_api.cfg`
  (`KnownPeers`); change them there when the network changes, then restart.
- **"Port 8770 is in use"** — the app is already running; use that page.
- **Shimmer "not found"** — is it switched on and paired? The log shows what each port answered.
  "the system has been opening it for … s" means the computer has not finished the
  Bluetooth connect yet (a Mac can take long after a drop); the app keeps waiting for that
  same connect and goes on by itself when it answers.
- **Try the page without devices** — `.venv\Scripts\python demo.py` sends pretend
  streams. Not during a real session: LabRecorder would see them too.

## The code

| | |
|---|---|
| `app.py` | the web server and the page's few requests |
| `shimmer.py` | Shimmer → LSL, with finding and reconnecting |
| `monitor.py` | listens to all LSL streams, keeps the chart data, raises the warnings |
| `safety.py` | the safety copy: one CSV per stream, written as the samples arrive |
| `recording.py` | follows the `.xdf` LabRecorder is writing (read-only) |
| `charts.py` | the chart data: lowest and highest value per 1/25 s |
| `xdf.py` | a finished `.xdf` → charts and CSV files |
| `web\` | the page: `index.html`, `style.css`, `app.js` |
