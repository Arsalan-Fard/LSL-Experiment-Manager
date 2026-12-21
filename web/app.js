// LSL Experiment Manager - the page.
// It asks the server twice a second and draws the answer; it keeps no data of its own.

const $ = (id) => document.getElementById(id);
const post = (url, body) =>
  fetch(url, { method: "POST", headers: { "X-App": "1" }, body: body instanceof Blob ? body : JSON.stringify(body) })
    .then((reply) => reply.json());
const stored = (key) => JSON.parse(localStorage[key] || "{}");

const pick = stored("pick");   // stream -> channel number, or "all"
const hues = stored("hues");   // marker stream -> colour number, so a stream keeps its colour
let source = "live";           // "live", "participant" (saved for chosen person), or "file" (opened .xdf)
let range = "all";             // "all", "last" (30 s), or [from, to] after a drag
let running = false;           // a session runs: the charts grow from 0. Otherwise they show the last 30 s
let activeParticipant = "";    // participant currently being recorded
let savedSet = new Set();      // participants that have saved session charts
let baselines = {};            // participant -> latest saved baseline row
let sequences = {};            // participant -> selected sequence (1..8)
let selectedSeq = 1;           // sequence currently shown (1..8)
let person = null;             // the chosen participant: at first the one of last time, then who is chosen here
let baselineDirty = false;     // true when current participant's baseline form has unsaved edits
let view = null;               // the server's last answer
let hover = null;              // the second under the mouse
let drag = null;               // [from, to] while a zoom is being dragged
let sending = "";              // shown while a dropped file travels to the server
let csvBusy = "";              // status while importing CSV file(s) for a participant
let csvBusyBad = false;
let csvDrawerOpen = false;     // per-field CSV drop panel (hidden by default)
let csvPendingKind = "";       // active slot when browsing for a single CSV file
let castShareStream = null;    // MediaStream when sharing a scrcpy / Horizon Cast window
let shareRec = null;           // active MediaRecorder session { recorder, file, chain, stopped }
let castStreamKey = "";        // active "device|eye" attached to <img id="castImg">
let castNotice = "";           // temporary client-side status message for casting
let castNoticeBad = false;
let timer;

const clock = (seconds, tenths) => {
  const text = Math.floor(seconds / 60) + ":" + String(Math.floor(seconds % 60)).padStart(2, "0");
  return tenths ? text + "." + Math.floor((seconds * 10) % 10) : text;
};
const short = (value) => (Math.abs(value) >= 1000 ? String(Math.round(value)) : String(+value.toPrecision(3)));
const preview = () => source === "live" && !running;

// ---- talking to the server ----------------------------------------------------

async function poll() {
  const [a, b] = preview() || range === "last" ? [-30, null] : range === "all" ? [0, null] : range;
  try {
    const answer = await post("/api/poll", {
      source, a, b, pick,
      participant: person || "",
      points: Math.max(200, Math.round($("axis").clientWidth)),
    });
    document.body.classList.remove("offline");
    const wasRunning = running, prevActive = activeParticipant;
    activeParticipant = answer.state.active_participant || "";
    savedSet = new Set(answer.state.saved_participants || []);
    baselines = answer.state.baselines || {};
    sequences = answer.state.settings.sequences || {};
    if (wasRunning !== answer.state.running) {     // a session began or ended: ask again for its view
      running = answer.state.running;
      if (Array.isArray(range)) range = "all";
      if (!running && prevActive && person === prevActive && savedSet.has(person) && source === "live") {
        $("tracks").replaceChildren();
        source = "participant";
        range = "all";
      } else if (running && activeParticipant && activeParticipant === person && source === "participant") {
        $("tracks").replaceChildren();
        source = "live";
        range = "all";
      }
      return soon();
    }
    view = answer;
    show(view.state);
    draw();
  } catch {
    document.body.classList.add("offline");
  }
  soon(source === "live" ? 500 : 2000);
}

function soon(wait = 0) {
  clearTimeout(timer);
  timer = setTimeout(poll, wait);
}

function show(state) {
  const { shimmer, job, settings } = state;
  $("shimmer").textContent = "Shimmer: " + shimmer.status;
  $("shimmer").className = "chip " + (shimmer.connected ? "good" : shimmer.status.startsWith("switched off") ? "" : "bad");
  $("recording").textContent = state.recording ? "Recording: " + state.recording : "Not recording";
  $("recording").className = "chip " + (state.recording ? "good" : "");
  const copy = state.copy;      // the app's own copy of the session, in data/backup
  $("copy").textContent = !copy ? "No safety copy: it starts with the session"
    : copy.error ? "Safety copy stopped: " + copy.error : "Safety copy: " + copy.folder.split(/[\\/]/).pop();
  $("copy").className = "chip " + (!copy ? "" : copy.error ? "bad" : "good");
  $("copy").title = copy ? copy.folder : "";
  showPeople(settings.participants, settings.participant);
  const hasSaved = Boolean(person && savedSet.has(person));
  if (source === "participant" && !hasSaved) {
    source = "live";
    soon();
  }
  const savedAt = state.saved_meta && state.saved_meta.participant === person && state.saved_meta.saved_at
    ? ` (saved ${state.saved_meta.saved_at.replace("T", " ").slice(0, 16)})` : "";
  $("zero").textContent = source === "file" ? "Time 0 is the first sample in " + job.name
    : source === "participant" ? `Saved session for ${person}${savedAt}`
    : running ? `${activeParticipant ? "Session for " + activeParticipant + " — " : ""}Time 0 is ${state.zero}`
    : !person ? "Add or select a participant on the left before starting a session."
    : `Not started: only the last 30 seconds are shown. Press Start (${person}) to begin, or start LabRecorder.`;
  $("run").textContent = running ? (activeParticipant ? `Stop (${activeParticipant})` : "Stop")
    : (person ? `Start (${person})` : "Start");
  $("run").disabled = !running && !person;
  $("run").title = running ? "Stop the running session and save its charts"
    : person ? `Start a session for ${person}` : "Add or select a participant on the left first";
  $("run").classList.toggle("primary", !running);
  $("ranges").hidden = $("hint").hidden = preview();
  $("csvToggle").disabled = !person;
  $("csvToggle").classList.toggle("on", csvDrawerOpen && Boolean(person));
  $("csvDrawer").hidden = !csvDrawerOpen || !person;
  if (csvDrawerOpen && person) renderCsvSlots(state);
  $("csvStatus").textContent = csvBusy;
  $("csvStatus").className = csvBusyBad ? "bad" : "";

  for (const key of ["port", "recordings"])
    if (document.activeElement !== $(key)) $(key).value = settings[key];
  if (document.activeElement !== $("castIp")) $("castIp").value = settings.cast_ip || "";
  if (document.activeElement !== $("castEye")) $("castEye").value = settings.cast_eye || "left";
  if (document.activeElement !== $("castRecord")) $("castRecord").checked = settings.cast_record !== false;
  showCast(state.cast);
  for (const button of document.querySelectorAll("[data-source]"))
    button.classList.toggle("on", button.dataset.source === source);
  for (const button of document.querySelectorAll("[data-range]"))
    button.classList.toggle("on", button.dataset.range === range);
  const savedTab = document.querySelector("[data-source=participant]");
  savedTab.disabled = !hasSaved;
  savedTab.textContent = hasSaved ? "Saved: " + person : "Saved";
  const recording = document.querySelector("[data-source=file]");
  recording.disabled = !job.name;
  recording.textContent = job.name ? "Recording: " + job.name : "Recording";

  $("job").textContent = sending || (job.error ? `${job.name} could not be opened: ${job.error}`
    : job.step === "done" ? `${job.name}: ${job.files.length} files written to ${job.folder}`
    : job.step ? `${job.name}: ${job.step}…` : "");
  $("folder").hidden = job.step !== "done";

  const files = JSON.stringify(state.files);
  if ($("list").dataset.shown !== files) {
    $("list").dataset.shown = files;
    $("list").replaceChildren(...state.files.map((file) => {
      const item = document.createElement("li"), open = document.createElement("button");
      open.textContent = "Open";
      open.onclick = () => openRecording({ path: file.path });
      const about = `${(file.size / 1e6).toFixed(1)} MB, ${file.time}` + (file.exported ? ", CSV files written" : "");
      item.append(open, file.name, Object.assign(document.createElement("span"), { textContent: about }));
      return item;
    }));
  }
}

async function openRecording(ask, file) {
  let answer = await post("/api/open", ask);
  if (answer.upload) {
    sending = `Sending ${file.name} to the app…`;
    answer = await post("/api/upload?name=" + encodeURIComponent(file.name), file);
    sending = "";
  }
  if (answer.error) return alert(answer.error);
  setView("file", "all");
}

function setView(nextSource, nextRange) {
  if (nextSource !== source) $("tracks").replaceChildren();
  [source, range] = [nextSource, nextRange];
  soon();
}

// ---- the charts ---------------------------------------------------------------

function rowOf(track) {
  let row = [...$("tracks").children].find((each) => each.dataset.name === track.name);
  if (row) return row;
  row = document.createElement("div");
  row.className = "track";
  row.dataset.name = track.name;
  row.innerHTML = `<div class="head"><b><i></i></b><span class="mkey" hidden><i class="dot-timer"></i>timer <i class="dot-score"></i>score</span><select hidden></select><span class="value"></span>
    <span class="status"></span><button class="forget" hidden>Remove from the page</button></div><canvas></canvas>`;
  row.querySelector("b").append(track.name);
  row.querySelector("i").hidden = !track.markers;
  row.querySelector(".mkey").hidden = !(track.markers && /quest/i.test(track.name));
  row.querySelector(".forget").onclick = () => post("/api/forget", { name: track.name }).then(() => soon());
  wireTrackDrop(row);
  const select = row.querySelector("select");
  if (!track.markers && track.labels.length > 1) {
    select.hidden = false;
    select.append(...track.labels.map((label, number) => new Option(label, number)),
      new Option(`all ${track.labels.length} channels`, "all"));
    select.value = pick[track.name] ?? 0;
    select.onchange = () => {
      pick[track.name] = select.value === "all" ? "all" : +select.value;
      localStorage.pick = JSON.stringify(pick);
      soon();
    };
  }
  return row;
}

// The warning under a stream's name: what is wrong now, or how much was lost earlier.
function describe(row, track) {
  const now = track.gaps.filter((gap) => gap[1] === null);
  const past = preview() ? [] : track.gaps.filter((gap) => gap[1] !== null);    // a session's gaps are counted
  const status = row.querySelector(".status");
  if (now.length) {
    const what = [...new Set(now.map((gap) => gap[2]))].join(" and ");
    status.textContent = `⚠ ${what}` + (preview() ? "" : ` since ${clock(Math.min(...now.map((gap) => gap[0])))}`);
  } else if (past.length) {
    const lost = past.reduce((sum, gap) => sum + gap[1] - gap[0], 0);
    status.textContent = `⚠ ${past.length} gap${past.length > 1 ? "s" : ""}, ${Math.round(lost)} s in total`;
  } else {
    status.textContent = "";
  }
  status.className = "status" + (now.length ? " bad" : past.length ? " gaps" : "");
  row.querySelector(".forget").hidden = source !== "live" || !now.some((gap) => gap[2] === "no signal");
}

function fit(canvas, height) {
  const scale = window.devicePixelRatio || 1, width = canvas.clientWidth;
  canvas.style.height = height + "px";
  if (canvas.width !== Math.round(width * scale) || canvas.height !== Math.round(height * scale)) {
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
  }
  const g = canvas.getContext("2d");
  g.setTransform(scale, 0, 0, scale, 0, 0);
  g.clearRect(0, 0, width, height);
  g.font = "11.5px system-ui, sans-serif";
  return g;
}

function timeTicks(a, b, width) {
  const step = [0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600].find((s) => (b - a) / s <= width / 90) || 7200;
  const ticks = [];
  for (let tick = Math.ceil(a / step) * step; tick <= b; tick += step) ticks.push(tick);
  return ticks;
}

function extent(lo, hi) {
  let min = Infinity, max = -Infinity;
  for (let i = 0; i < lo.length; i++) {
    if (lo[i] === null) continue;
    if (lo[i] < min) min = lo[i];
    if (hi[i] > max) max = hi[i];
  }
  return min > max ? null : { min, max, mid: (min + max) / 2, span: max - min || Math.abs(max) * 0.05 || 1 };
}

// Format a marker into its display color, role ("timer" | "score" | "other"), and short label.
function scaleVA(raw) {
  const scaled = Math.max(-5, Math.min(5, Math.sign(raw) * Math.round((Math.abs(raw) / 20) * 10) / 10));
  return Object.is(scaled, -0) ? "0" : String(scaled);
}

function formatMarker(stream, rawText, baseColor, ink) {
  const text = String(rawText || "").trim();
  const isQuest = /quest/i.test(stream || "");
  let m;

  // 1. Affective scores (valence / arousal converted from -100..100 to -5..5; tension kept as T#) -> BLUE
  if ((m = text.match(/valence[_:\s=]+(-?\d+(?:\.\d+)?)/i))) {
    return { kind: "score", color: ink("--m-score"), label: "V" + scaleVA(Number(m[1])) };
  }
  if ((m = text.match(/arousal[_:\s=]+(-?\d+(?:\.\d+)?)/i))) {
    return { kind: "score", color: ink("--m-score"), label: "A" + scaleVA(Number(m[1])) };
  }
  if ((m = text.match(/tension[_:\s=]+(-?\d+(?:\.\d+)?)/i))) {
    return { kind: "score", color: ink("--m-score"), label: "T" + String(Number(m[1])) };
  }
  if ((m = text.match(/^(?:[a-z0-9_]*rating_[a-z0-9_]+|box_rating)_(-?\d+(?:\.\d+)?)$/i))) {
    return { kind: "score", color: ink("--m-score"), label: "T" + String(Number(m[1])) };
  }

  // 2. Turnstile / timer trigger markers -> GREEN
  if ((m = text.match(/^(?:barrier_)?timer_start(?::([^:]*))?(?::(\d+(?:\.\d+)?s?))?$/i))) {
    const dur = m[2] ? (m[2].endsWith("s") ? m[2] : m[2] + "s") : "";
    return { kind: "timer", color: ink("--m-timer"), label: dur ? "timer " + dur : "timer" };
  }
  if ((m = text.match(/^(?:barrier_trigger|timer_trigger)(?::(.*))?$/i))) {
    const detail = (m[1] || "").trim();
    const clean = /^(?:trigger(?:\s*\(\d+\))?|barriertrigger.*)$/i.test(detail) ? "" : detail;
    return { kind: "timer", color: ink("--m-timer"), label: clean ? "trig:" + clean.slice(0, 10) : "trig" };
  }
  if (/timer_trigger/i.test(text)) {
    return { kind: "timer", color: ink("--m-timer"), label: "trig" };
  }

  // 3. Other Quest markers -> shortened readable labels in warm orange (never green/blue)
  const color = isQuest ? ink("--m1") : baseColor;
  if (!isQuest) {
    return { kind: "other", color, label: text.length > 18 ? text.slice(0, 17) + "…" : text };
  }
  let label = text;
  if (/^(?:barrier_)?timer_end(?::|$)/i.test(text)) label = "timer end";
  else if (/^last_barrier_open$/i.test(text)) label = "last open";
  else if (/^barrier_manual_open/i.test(text)) label = "m-open";
  else if (/^barrier_manual_close/i.test(text)) label = "m-close";
  else if (/^barrier_open/i.test(text)) label = "open";
  else if (/^barrier_close/i.test(text)) label = "close";
  else if (/^door_open/i.test(text)) label = "door open";
  else if (/^door_close/i.test(text)) label = "door close";
  else if (/^door_handle_activated/i.test(text)) label = "handle";
  else if ((m = text.match(/^box_choose_(\w+)/i))) label = "box " + m[1].toLowerCase();
  else if ((m = text.match(/^sequence_registered:participant:([^:]+):sequence:(\d+)/i))) label = `${m[1]} S${m[2]}`;
  else if ((m = text.match(/^app_start:participant:([^:]+):sequence:(\d+)/i))) label = `start ${m[1]} S${m[2]}`;
  else if (/^app_quit$/i.test(text)) label = "quit";
  else if ((m = text.match(/^condition(\d+)_start$/i))) label = `C${m[1]} start`;
  else if ((m = text.match(/^condition(\d+)_reveal_waiting$/i))) label = `C${m[1]} wait`;
  else if ((m = text.match(/^condition_override:(.+)$/i))) label = `override ${m[1]}`;
  else if (/^middle_start$/i.test(text)) label = "middle";
  else if (/^experiment_end$/i.test(text)) label = "exp end";
  else if (/^reveal_success$/i.test(text)) label = "reveal win";
  else if (/^reveal_fail$/i.test(text)) label = "reveal fail";
  else if (/^rating_slider_enabled$/i.test(text)) label = "slider";
  else if (/^middle_rating_shown$/i.test(text)) label = "mid rating";
  else if ((m = text.match(/^room_enter:(.+)$/i))) label = "room:" + m[1].slice(0, 11);
  else if (/^glass_room_on/i.test(text)) label = "glass on";
  else if (/^glass_room_off/i.test(text)) label = "glass off";
  else if (/^return_plane_held$/i.test(text)) label = "return";
  if (label.length > 18) label = label.slice(0, 17) + "…";
  return { kind: "other", color, label };
}

// Collapse co-located labels cleanly (e.g. "trig" + "timer 30s" -> "trig 30s"; "V4.6" + "A-4.5" -> "V4.6 A-4.5").
function joinShortLabels(items) {
  const labels = [];
  for (const item of items) {
    if (!item.label || labels.includes(item.label)) continue;
    if (item.kind === "timer" && item.label.startsWith("timer ") && labels.includes("trig")) {
      labels[labels.indexOf("trig")] = "trig " + item.label.slice(6);
      continue;
    }
    if (item.label === "trig" && labels.some((l) => l.startsWith("timer ") || l.startsWith("trig "))) continue;
    labels.push(item.label);
  }
  return labels.join(" ");
}

function draw() {
  if (!view) return;
  const css = getComputedStyle(document.body);
  const ink = (name) => css.getPropertyValue(name).trim();
  const { a, b, tracks, markers } = view;
  const box = $("tracks"), width = $("axis").clientWidth;
  const x = (second) => ((second - a) / (b - a)) * width;
  const idle = preview();      // no session: the time axis counts back from now
  const ticks = idle ? [30, 25, 20, 15, 10, 5, 0].map((back) => b - back) : timeTicks(a, b, width);
  const moment = (second, tenths) => (!idle ? clock(second, tenths)
    : b - second < 0.05 ? "now" : `-${(b - second).toFixed(tenths ? 1 : 0)} s`);
  const hue = (stream) => {
    if (/quest/i.test(stream || "")) return ink("--m1");
    if (!(stream in hues)) {
      hues[stream] = Object.keys(hues).length % 6;
      localStorage.hues = JSON.stringify(hues);
    }
    return ink("--m" + (hues[stream] + 1));
  };
  const formattedMarkers = markers.map(([second, stream, text]) => ({
    second, stream, text, ...formatMarker(stream, text, hue(stream), ink),
  }));

  for (const row of [...box.children]) if (!tracks.some((track) => track.name === row.dataset.name)) row.remove();
  tracks.forEach((track, place) => {
    const row = rowOf(track);
    if (box.children[place] !== row) box.insertBefore(row, box.children[place] || null);
    describe(row, track);
    const count = track.markers ? 0 : track.channels.length;
    const height = track.markers ? 34 : count > 1 ? count * 24 + 10 : 100;
    const g = fit(row.querySelector("canvas"), height);

    g.fillStyle = ink("--grid");
    for (const tick of ticks) g.fillRect(Math.round(x(tick)), 0, 1, height);

    if (track.markers) {
      // a marker stream: crisp colour-coded ticks only (labels appear on hover in #readout)
      row.querySelector("i").style.background = hue(track.name);
      const mine = formattedMarkers.filter((m) => m.stream === track.name);
      // Draw regular markers first, then green timer & blue score markers on top so they stay vivid
      for (const pass of [false, true]) {
        for (const m of mine) {
          const special = m.kind === "timer" || m.kind === "score";
          if (special !== pass) continue;
          g.fillStyle = m.color;
          g.fillRect(x(m.second), 0, special ? 2.5 : 2, height);
        }
      }
    } else {
      for (const pass of [false, true]) {
        g.globalAlpha = pass ? 0.8 : 0.42;
        for (const m of formattedMarkers) {
          const special = m.kind === "timer" || m.kind === "score";
          if (special !== pass) continue;
          g.fillStyle = m.color;
          g.fillRect(x(m.second), 0, special ? 1.5 : 1, height);
        }
      }
      g.globalAlpha = 1;
      curves(g, track, x, height, ink);
      const at = hover === null ? -1 : Math.floor((hover - track.t0) / track.dt);
      const midVal = track.mid && track.mid[0] ? track.mid[0][at] : null;
      const value = count === 1 && track.lo[0][at] != null ? (midVal ?? (track.lo[0][at] + track.hi[0][at]) / 2) : null;
      row.querySelector(".value").textContent = value === null ? "" : short(value);
    }

    for (const [from, to, text] of track.gaps) {      // the red bands
      const left = Math.max(0, x(from)), right = Math.min(width, x(to ?? view.end));
      if (right < 0 || left > width || right < left) continue;
      g.fillStyle = ink("--wash");
      g.fillRect(left, 0, Math.max(right - left, 2), height);
      if (right - left > 90) label(g, ink, "⚠ " + text, left + 5, text === "not recorded" ? 27 : 13, "--critical");
    }
    if (drag) {
      g.globalAlpha = 0.15;
      g.fillStyle = ink("--series");
      g.fillRect(x(Math.min(...drag)), 0, Math.abs(x(drag[1]) - x(drag[0])), height);
      g.globalAlpha = 1;
    }
    if (hover !== null) {
      g.fillStyle = ink("--ink-2");
      g.fillRect(x(hover), 0, 1, height);
    }
  });

  const g = fit($("axis"), 22);
  g.fillStyle = ink("--ink-2");
  for (const tick of ticks) g.fillText(moment(tick), Math.min(x(tick) + 3, width - 34), 15);
  $("empty").hidden = tracks.length > 0 || (source === "file" && view.state.job.step !== "done");

  let hoverLabel = "";
  if (hover !== null) {
    const nearby = formattedMarkers.filter((m) => Math.abs(x(m.second) - x(hover)) < 7);
    if (nearby.length) {
      const joined = joinShortLabels(nearby);
      hoverLabel = joined ? "   " + joined : "";
    }
  }
  $("readout").textContent = hover === null ? "" : moment(hover, true) + hoverLabel;
}

// Each channel is drawn as a crisp line through the bucket mean, with a subtle
// translucent min-max envelope behind it whenever a bucket spans multiple samples.
function curves(g, track, x, height, ink) {
  const count = track.channels.length;
  const time = (i) => track.t0 + (i + 0.5) * track.dt;
  const scales = track.lo.map((lo, k) => extent(lo, track.hi[k]));
  const spans = scales.filter(Boolean).map((scale) => scale.span).sort((p, q) => p - q);
  const shared = (spans[spans.length >> 1] || 1) * 1.6;    // several channels share one scale
  // Bridge brief sub-second jitter/Bluetooth bursts so lines stay smooth,
  // while breaking cleanly on real signal dropouts (>= 1.5 s).
  const maxBridge = Math.max(1.5, track.dt * 1.5);
  const seriesColor = ink("--series");
  g.lineCap = "round";
  g.lineJoin = "round";
  track.lo.forEach((lo, k) => {
    const hi = track.hi[k], mid = track.mid ? track.mid[k] : null, scale = scales[k];
    if (!scale) return;
    const centre = count > 1 ? 17 + k * 24 : height / 2;
    const perUnit = count > 1 ? 24 / shared : (height - 32) / scale.span;
    const y = (value) => centre - (value - scale.mid) * perUnit;
    const val = (j) => (mid && mid[j] !== null ? mid[j] : (lo[j] + hi[j]) / 2);

    // Split valid samples into continuous segments separated by real gaps.
    const segments = [];
    let seg = [];
    for (let i = 0; i < lo.length; i++) {
      if (lo[i] === null || hi[i] === null) continue;
      if (seg.length && (i - seg[seg.length - 1]) * track.dt > maxBridge) {
        segments.push(seg);
        seg = [];
      }
      seg.push(i);
    }
    if (seg.length) segments.push(seg);

    // 1. Subtle translucent min-max envelope (only where a bucket spans > 1.2 px).
    g.fillStyle = seriesColor;
    g.globalAlpha = 0.16;
    for (const s of segments) {
      if (s.length < 2) continue;
      let spread = false;
      for (let m = 0; m < s.length; m++) {
        if (Math.abs(y(lo[s[m]]) - y(hi[s[m]])) > 1.2) { spread = true; break; }
      }
      if (!spread) continue;
      g.beginPath();
      g.moveTo(x(time(s[0])), y(hi[s[0]]));
      for (let m = 1; m < s.length; m++) g.lineTo(x(time(s[m])), y(hi[s[m]]));
      for (let m = s.length - 1; m >= 0; m--) g.lineTo(x(time(s[m])), y(lo[s[m]]));
      g.closePath();
      g.fill();
    }

    // 2. Crisp continuous line trace on top (stroke only, never filled).
    g.globalAlpha = 1;
    g.strokeStyle = seriesColor;
    g.lineWidth = count > 1 ? 1.15 : 1.5;
    g.beginPath();
    for (const s of segments) {
      if (s.length === 1) {
        g.fillStyle = seriesColor;
        g.fillRect(x(time(s[0])) - 1, y(val(s[0])) - 1, 2, 2);
        continue;
      }
      g.moveTo(x(time(s[0])), y(val(s[0])));
      for (let m = 1; m < s.length; m++) g.lineTo(x(time(s[m])), y(val(s[m])));
    }
    g.stroke();
  });
  // the scale: lowest and highest value of one channel, or the names of several
  if (count === 1 && scales[0]) {
    label(g, ink, short(scales[0].max), 4, 11);
    label(g, ink, short(scales[0].min), 4, height - 4);
  } else if (count > 1) {
    track.channels.forEach((channel, k) => label(g, ink, track.labels[channel], 4, 21 + k * 24));
  }
}

// Text on a chart, on a patch of the background so that it stays readable over a curve.
function label(g, ink, text, left, base, colour = "--ink-2") {
  g.fillStyle = ink("--surface");
  g.fillRect(left - 2, base - 10, g.measureText(text).width + 4, 13);
  g.fillStyle = ink(colour);
  g.fillText(text, left, base);
}

// ---- mouse: the cursor line, and dragging to zoom ----------------------------------

const secondAt = (event) => {
  const plot = $("axis").getBoundingClientRect();
  const part = (event.clientX - plot.left) / plot.width;
  return part < 0 || part > 1 ? null : view.a + part * (view.b - view.a);
};
$("charts").onmousemove = (event) => {
  if (!view) return;
  hover = secondAt(event);
  if (drag && hover !== null) drag[1] = hover;
  draw();
};
$("charts").onmouseleave = () => {
  hover = drag = null;
  draw();
};
$("tracks").onmousedown = (event) => {
  const second = view && !preview() && event.target.tagName === "CANVAS" ? secondAt(event) : null;
  if (second !== null) drag = [second, second];
};
window.onmouseup = (event) => {
  if (drag && secondAt(event) !== null) drag[1] = secondAt(event);
  if (drag && Math.abs(drag[1] - drag[0]) > (view.b - view.a) / 100) setView(source, drag.sort((p, q) => p - q));
  drag = null;
};
$("tracks").ondblclick = () => setView(source, "all");
for (const button of document.querySelectorAll("[data-source]")) button.onclick = () => setView(button.dataset.source, "all");
for (const button of document.querySelectorAll("[data-range]")) button.onclick = () => setView(source, button.dataset.range);
window.onresize = draw;
$("run").onclick = async () => {
  if (!running) {
    if (!person) return alert("Add or select a participant on the left before starting.");
    if (savedSet.has(person) && !confirm(`Start a new session for ${person}? This will replace their saved charts on this page (earlier safety copies in data/backup are kept).`)) return;
    const reply = await post("/api/session", { run: true, participant: person });
    if (reply.error) return alert(reply.error);
    $("tracks").replaceChildren();
    source = "live";
    range = "all";
  } else {
    const label = activeParticipant || person || "this session";
    if (!confirm(`Stop the session for ${label}? The charts will be saved for ${label}.`)) return;
    await post("/api/session", { run: false });
  }
  soon();
};

// ---- baseline, recordings, settings ------------------------------------------------

// The baseline: tension on a slider, valence and arousal picked on the picture of the grid.
// Where the grid sits in its picture, as parts of the width and height:
const GRID = { x: 0.5416, y: 0.4393, dx: 0.07844, dy: 0.07266 };   // the point 0,0 and one step
const baseline = { tension: 5, valence: 0, arousal: 0 };
const within = (value, low, high) => Math.min(high, Math.max(low, Math.round(value * 10) / 10));

function mark(change) {
  Object.assign(baseline, change);
  baseline.tension = within(Math.round(baseline.tension), 0, 10);
  baseline.valence = within(baseline.valence, -5, 5);
  baseline.arousal = within(baseline.arousal, -5, 5);
  const point = $("mood").querySelector("i");
  $("tension").value = baseline.tension;
  $("tension").style.setProperty("--filled", baseline.tension * 10 + "%");
  point.style.left = 100 * (GRID.x + GRID.dx * baseline.valence) + "%";
  point.style.top = 100 * (GRID.y - GRID.dy * baseline.arousal) + "%";
  for (const key in baseline) $(key + "Value").textContent = baseline[key].toFixed(key === "tension" ? 0 : 1);
}

$("tension").oninput = () => { baselineDirty = true; mark({ tension: +$("tension").value }); };
$("notes").oninput = () => { baselineDirty = true; };

// A press or a drag on the grid picks the point; so do the arrow keys while it has the focus.
{
  const picture = $("mood");
  const press = (event) => {
    baselineDirty = true;
    const frame = picture.getBoundingClientRect();
    mark({ valence: ((event.clientX - frame.left) / frame.width - GRID.x) / GRID.dx,
           arousal: (GRID.y - (event.clientY - frame.top) / frame.height) / GRID.dy });
  };
  picture.onpointerdown = (event) => { picture.setPointerCapture(event.pointerId); press(event); };
  picture.onpointermove = (event) => { if (picture.hasPointerCapture(event.pointerId)) press(event); };
  picture.onkeydown = (event) => {
    const move = { ArrowRight: [1, 0], ArrowLeft: [-1, 0], ArrowUp: [0, 1], ArrowDown: [0, -1] }[event.key];
    if (!move) return;
    event.preventDefault();      // the arrows move the point, not the page
    baselineDirty = true;
    mark({ valence: baseline.valence + move[0] / 10, arousal: baseline.arousal + move[1] / 10 });
  };
}
mark({});

$("save").onclick = async () => {
  const answer = await post("/api/baseline", { participant: person, notes: $("notes").value, ...baseline });
  if (!answer.error) {
    baselineDirty = false;
    delete drafts[person];
  }
  $("saved").textContent = answer.error ? "Not saved: " + answer.error : `Saved for ${person} at ${answer.saved}`;
  soon();
};

// The participants on the left. Each participant keeps their own saved charts and baseline.
const people = (change) => post("/api/settings", change).then(() => soon());

const drafts = {};      // participant -> unsaved baseline edits while switching around

function loadBaselineForm(name) {
  baselineDirty = false;
  if (name && drafts[name]) {
    const { notes = "", ...answers } = drafts[name];
    mark(answers);
    $("notes").value = notes;
    $("saved").textContent = "Unsaved edits";
    return;
  }
  const saved = name ? baselines[name] : null;
  if (saved) {
    mark({ tension: saved.tension, valence: saved.valence, arousal: saved.arousal });
    $("notes").value = saved.notes || "";
    $("saved").textContent = saved.time ? `Saved for ${name} at ${saved.time.replace("T", " ")}` : "";
    return;
  }
  mark({ tension: 5, valence: 0, arousal: 0 });
  $("notes").value = "";
  $("saved").textContent = "";
}

function choose(name, names, rename) {
  if (person && name !== person && baselineDirty) {
    drafts[person] = { ...baseline, notes: $("notes").value };
  }
  const changed = name !== person;
  person = name;
  if (changed) {
    loadBaselineForm(name);
    loadSequenceFor(name);
    $("tracks").replaceChildren();
    if (running && activeParticipant === name) {
      source = "live";
      range = "all";
    } else if (name && savedSet.has(name)) {
      source = "participant";
      range = "all";
    } else {
      source = "live";
      range = "all";
    }
  }
  const payload = names ? { participants: names, participant: name } : { participant: name };
  if (rename) payload.rename = rename;
  people(payload);
}

function showPeople(names, last) {
  if (person === null) {
    person = last || "";
    if (person) {
      loadBaselineForm(person);
      loadSequenceFor(person);
      if (!(running && activeParticipant === person) && savedSet.has(person)) {
        source = "participant";
        range = "all";
        soon();
      }
    }
  } else if (person && !names.includes(person)) {
    person = names[0] || "";
    loadBaselineForm(person);
    loadSequenceFor(person);
  }
  $("save").textContent = person ? "Save baseline for " + person : "Save baseline";
  $("save").disabled = !person;
  if (person && sequences[person] && document.activeElement !== $("sequence") && selectedSeq !== sequences[person]) {
    renderSequence(sequences[person]);
  }
  const shown = JSON.stringify([names, person, activeParticipant, [...savedSet], sequences]);
  if ($("people").dataset.shown === shown || $("people").querySelector("input")) return;    // not while a name is typed
  $("people").dataset.shown = shown;
  $("people").replaceChildren(...names.map((name) => {
    const item = document.createElement("li"), who = document.createElement("button"), remove = document.createElement("button");
    item.className = name === person ? "on" : "";
    Object.assign(who, { className: "who", textContent: name, onclick: () => choose(name) });
    who.dataset.name = name;
    if (name === activeParticipant) {
      who.append(Object.assign(document.createElement("span"), { className: "tag rec", textContent: "REC" }));
    } else if (savedSet.has(name)) {
      who.append(Object.assign(document.createElement("span"), { className: "tag", textContent: "saved" }));
    } else if (sequences[name]) {
      who.append(Object.assign(document.createElement("span"), { className: "tag", textContent: "S" + sequences[name] }));
    }
    Object.assign(remove, { className: "remove", textContent: "×", title: `Take ${name} off this list (nothing saved is deleted)` });
    remove.onclick = async () => {
      if (name === activeParticipant) return alert(`Stop the running session for ${name} before removing them from the list.`);
      if (!(await askConfirm("Remove participant?", `Are you sure you want to remove ${name} from the list? Saved files in data/ are kept on disk.`))) return;
      if (name === activeParticipant) return alert(`Stop the running session for ${name} before removing them from the list.`);
      if (name === person) {
        person = "";
        loadBaselineForm("");
        loadSequenceFor("");
        if (source === "participant") source = "live";
      }
      const current = view?.state?.settings?.participants || names;
      people({ participants: current.filter((each) => each !== name), participant: person });
    };
    item.append(who, remove);
    return item;
  }));
}

function askConfirm(title, message, okLabel = "Remove") {
  const dlg = $("confirmDialog");
  if (!dlg || typeof dlg.showModal !== "function") return Promise.resolve(confirm(message));
  $("confirmTitle").textContent = title;
  $("confirmBody").textContent = message;
  $("confirmOk").textContent = okLabel;
  return new Promise((resolve) => {
    const finish = (yes) => {
      dlg.oncancel = dlg.onclick = $("confirmCancel").onclick = $("confirmOk").onclick = null;
      if (dlg.open) dlg.close();
      resolve(yes);
    };
    $("confirmOk").onclick = () => finish(true);
    $("confirmCancel").onclick = () => finish(false);
    dlg.oncancel = (e) => { e.preventDefault(); finish(false); };
    dlg.onclick = (e) => { if (e.target === dlg) finish(false); };
    dlg.showModal();
    $("confirmCancel").focus();
  });
}

// A new participant gets the next number, written like the others: after P014 comes P015.
$("add").onclick = () => {
  if (!view) return;
  const names = view.state.settings.participants;
  const last = names.map((name) => name.match(/^(.*?)(\d+)$/)).filter(Boolean).sort((p, q) => q[2] - p[2])[0];
  const name = last ? last[1] + String(+last[2] + 1).padStart(last[2].length, "0") : "P001";
  choose(name, [name, ...names]);
};

// A double-click on a name puts it in a box to be changed; Enter keeps the new name, Escape the old one.
$("people").ondblclick = (event) => {
  const who = event.target.closest(".who");
  if (!who) return;
  const old = who.dataset.name || who.firstChild.textContent.trim(), box = Object.assign(document.createElement("input"), { value: old });
  who.parentElement.replaceChildren(box);
  box.select();
  box.onkeydown = (key) => {
    if (key.key === "Escape") box.value = old;
    if (key.key === "Enter" || key.key === "Escape") box.blur();
  };
  box.onblur = () => {
    let names = view.state.settings.participants;
    const name = box.value.trim();
    box.remove();
    if (name && !names.includes(name)) {
      names = names.map((each) => (each === old ? name : each));
      if (savedSet.has(old)) { savedSet.delete(old); savedSet.add(name); }
      if (sequences[old]) { sequences[name] = sequences[old]; delete sequences[old]; }
      if (drafts[old]) { drafts[name] = drafts[old]; delete drafts[old]; }
      if (person === old) person = name;
      people({ participants: names, participant: person, rename: [old, name] });
    }
    $("people").dataset.shown = "";
    showPeople(names, person);
  };
};

// ---- sequence selector (1-8) & condition preview ----------------------------

const SKYBOXES = {
  s1: { id: "s1", name: "Fairy Castle", image: "img/s1.jpg" },
  s2: { id: "s2", name: "Fairy Forest", image: "img/s2.jpg" },
  s3: { id: "s3", name: "Fantasy Town", image: "img/s3.jpg" },
  s4: { id: "s4", name: "Magic Forest", image: "img/s4.jpg" },
};
const CONDITIONS = {
  CA: {
    label: "CA", name: "Crescendo", image: "img/ca.png",
    timers: [[30, false], [45, false], [120, false], [135, false], [90, true], [90, true], [150, false]],
  },
  CB: {
    label: "CB", name: "Episodic", image: "img/cb.png",
    timers: [[30, false], [90, true], [45, false], [120, false], [90, true], [135, false], [150, false]],
  },
};
const SEQUENCES = [
  { id: 1, order: ["CA", "CB"], first: ["s1", "s2"], second: ["s3", "s4"] },
  { id: 2, order: ["CA", "CB"], first: ["s3", "s4"], second: ["s1", "s2"] },
  { id: 3, order: ["CA", "CB"], first: ["s4", "s1"], second: ["s2", "s3"] },
  { id: 4, order: ["CA", "CB"], first: ["s2", "s3"], second: ["s4", "s1"] },
  { id: 5, order: ["CB", "CA"], first: ["s4", "s1"], second: ["s2", "s3"] },
  { id: 6, order: ["CB", "CA"], first: ["s2", "s3"], second: ["s4", "s1"] },
  { id: 7, order: ["CB", "CA"], first: ["s1", "s2"], second: ["s3", "s4"] },
  { id: 8, order: ["CB", "CA"], first: ["s3", "s4"], second: ["s1", "s2"] },
];

for (const seq of SEQUENCES) {
  const label = `Seq ${seq.id} — ${seq.order.join(" → ")} · first [${seq.first.join(",")}] · second [${seq.second.join(",")}]`;
  $("sequence").append(new Option(label, seq.id));
}

function renderSequence(id) {
  const seq = SEQUENCES.find((s) => s.id === Number(id)) || SEQUENCES[0];
  selectedSeq = seq.id;
  $("sequence").value = String(seq.id);
  const first = { pos: 1, cond: CONDITIONS[seq.order[0]], skyboxes: seq.first };
  const second = { pos: 2, cond: CONDITIONS[seq.order[1]], skyboxes: seq.second };
  $("seqTitle").textContent = `Sequence #${seq.id} · ${seq.order.join(" → ")}` + (person ? ` (${person})` : "");
  $("seqSummary").innerHTML =
    `<div class="seq-head">Sequence #${seq.id} · Order: <code>${seq.order.join(" → ")}</code></div>` +
    `<div class="seq-line">First: ${first.cond.name} (${first.cond.label}) — ${first.skyboxes.map((s) => SKYBOXES[s].name).join(", ")}</div>` +
    `<div class="seq-line">Second: ${second.cond.name} (${second.cond.label}) — ${second.skyboxes.map((s) => SKYBOXES[s].name).join(", ")}</div>`;
  $("seqGrid").replaceChildren(...[first, second].map((item) => {
    const card = document.createElement("div");
    card.className = "seq-cond";
    card.innerHTML =
      `<div class="seq-cond-head">` +
        `<h3>#${item.pos} · ${item.cond.name} <span>(${item.cond.label})</span></h3>` +
      `</div>` +
      `<div class="seq-map"><img src="${item.cond.image}" alt="${item.cond.name} layout"></div>` +
      `<div>` +
        `<div class="seq-label">Assigned skyboxes</div>` +
        `<div class="seq-skyboxes">` +
          item.skyboxes.map((id) =>
            `<div class="seq-sky"><img src="${SKYBOXES[id].image}" alt="${SKYBOXES[id].name}"><div><code>${id}</code> · ${SKYBOXES[id].name}</div></div>`
          ).join("") +
        `</div>` +
      `</div>` +
      `<div class="seq-timers">` +
        `<div class="seq-timers-title">Timer schedule (s)</div>` +
        `<div class="seq-pills">` +
          item.cond.timers.map(([sec, play]) =>
            `<span class="seq-pill${play ? " playful" : ""}">${sec}${play ? "★" : ""}</span>`
          ).join("") +
        `</div>` +
        `<div class="seq-timers-foot">★ = playful-room exposure</div>` +
      `</div>`;
    return card;
  }));
}

function loadSequenceFor(name) {
  const saved = name && sequences[name] ? sequences[name] : 1;
  renderSequence(saved);
}

$("sequence").onchange = () => {
  const seq = Number($("sequence").value);
  renderSequence(seq);
  if (person) {
    sequences[person] = seq;
    people({ participant: person, sequence: seq });
  }
};

renderSequence(1);

for (const key of ["port", "recordings"])
  $(key).onchange = () => post("/api/settings", { [key]: $(key).value });
$("folder").onclick = () => post("/api/folder", { what: "csv" });

// ---- VR casting panel -------------------------------------------------------

function showCast(cast) {
  if (!cast) return;
  const img = $("castImg"), video = $("castVideo"), empty = $("castEmpty"), status = $("castStatus");
  const sharing = Boolean(castShareStream);
  const key = cast.active ? `${cast.device}|${cast.eye}` : "";
  if (cast.active && !sharing) {
    if (castStreamKey !== key) {
      img.src = "/api/cast/stream?t=" + Date.now();
      castStreamKey = key;
    }
    img.hidden = false;
    video.hidden = true;
    empty.hidden = true;
  } else {
    if (castStreamKey) {
      img.removeAttribute("src");
      castStreamKey = "";
    }
    img.hidden = true;
    video.hidden = !sharing;
    empty.hidden = sharing;
  }

  $("castBtn").textContent = cast.active ? "Stop Quest cast" : "Cast Quest";
  $("castBtn").classList.toggle("primary", !cast.active);
  $("castShare").textContent = sharing ? "Stop sharing" : "Share window / tab";
  $("castShare").classList.toggle("primary", sharing);
  $("castFull").hidden = !(cast.active || sharing);

  const recFile = sharing ? (shareRec?.file || "") : (cast.recording || "");
  $("castRecBadge").hidden = !recFile;
  $("castRecBadge").title = recFile ? "Recording to data/videos/" + recFile : "";

  let text = "", bad = false;
  if (sharing) {
    const label = castShareStream.getVideoTracks()[0]?.label;
    text = (label ? "Showing: " + label : "Showing shared window / tab") + (recFile ? " · saving " + recFile : "");
  } else if (castNotice) {
    text = castNotice;
    bad = castNoticeBad;
  } else if (cast.error) {
    text = cast.error;
    bad = true;
  } else if (cast.active) {
    if (cast.waiting) {
      text = `Connected to ${cast.device} — waiting for video (wear the Quest and open the VR app; Passthrough is black).`;
    } else if (cast.stalled) {
      text = `Connected to ${cast.device} — video paused (headset asleep or Passthrough).`;
    } else {
      text = cast.status + (recFile ? " · saving " + recFile : "");
    }
  } else if (!cast.has_adb || !cast.has_ffmpeg) {
    const missing = [!cast.has_adb && "adb", !cast.has_ffmpeg && "ffmpeg"].filter(Boolean).join(" & ");
    text = `Direct Quest cast needs ${missing}; you can still use "Share window / tab" (e.g. scrcpy).`;
  } else if (cast.last_recording) {
    text = "Saved video: " + cast.last_recording;
  }
  status.textContent = text;
  status.className = bad ? "bad" : "";
}

function pickVideoMime() {
  if (typeof MediaRecorder === "undefined") return { mime: "", ext: "webm" };
  const tries = [
    ["video/mp4;codecs=avc1.42E01E", "mp4"],
    ["video/mp4", "mp4"],
    ["video/webm;codecs=vp8", "webm"],
    ["video/webm", "webm"],
  ];
  if (typeof MediaRecorder.isTypeSupported === "function") {
    for (const [mime, ext] of tries) {
      if (MediaRecorder.isTypeSupported(mime)) return { mime, ext };
    }
  }
  return { mime: "", ext: "webm" };
}

async function startShareRecording(stream) {
  if (typeof MediaRecorder === "undefined") {
    castNotice = "This browser cannot record shared windows (MediaRecorder unavailable).";
    castNoticeBad = true;
    if (view) showCast(view.state.cast);
    return;
  }
  const { mime, ext } = pickVideoMime();
  const label = stream.getVideoTracks()[0]?.label || "";
  const start = await post("/api/cast/rec/start", {
    participant: person || "", ext, mime, label,
  });
  if (start.error || !start.file) {
    castNotice = start.error || "Could not start video recording.";
    castNoticeBad = true;
    if (view) showCast(view.state.cast);
    return;
  }
  if (castShareStream !== stream || !$("castRecord").checked) {
    post("/api/cast/rec/stop", { file: start.file }).catch(() => {});
    return;
  }
  try {
    const opts = mime ? { mimeType: mime, videoBitsPerSecond: 2_500_000 } : { videoBitsPerSecond: 2_500_000 };
    const recorder = new MediaRecorder(stream, opts);
    let resolveStop;
    const stopped = new Promise((res) => { resolveStop = res; });
    const rec = { recorder, file: start.file, chain: Promise.resolve(), stopped };
    recorder.ondataavailable = (event) => {
      if (event.data && event.data.size > 0) {
        const blob = event.data;
        rec.chain = rec.chain.then(() =>
          post("/api/cast/rec/chunk?file=" + encodeURIComponent(rec.file), blob).catch(() => {})
        );
      }
    };
    recorder.onstop = () => resolveStop();
    recorder.onerror = () => resolveStop();
    recorder.start(3000);     // flush a video chunk to disk every 3 seconds
    shareRec = rec;
    if (view) showCast(view.state.cast);
  } catch (error) {
    post("/api/cast/rec/stop", { file: start.file }).catch(() => {});
    castNotice = "Could not record shared window: " + error.message;
    castNoticeBad = true;
    if (view) showCast(view.state.cast);
  }
}

async function stopShareRecording() {
  const rec = shareRec;
  if (!rec) return "";
  shareRec = null;
  if (view) showCast(view.state.cast);
  try {
    if (rec.recorder.state !== "inactive") rec.recorder.stop();
    await Promise.race([rec.stopped, new Promise((res) => setTimeout(res, 2500))]);
    await rec.chain;
    const reply = await post("/api/cast/rec/stop", { file: rec.file });
    if (reply.file) {
      castNotice = "Saved video: " + reply.file;
      castNoticeBad = false;
      if (view) showCast(view.state.cast);
      return reply.file;
    }
  } catch {}
  return "";
}

async function stopShare() {
  const stream = castShareStream;
  castShareStream = null;
  const finalize = stopShareRecording();
  if (stream) {
    for (const track of stream.getTracks()) {
      track.onended = null;
      track.stop();
    }
  }
  $("castVideo").srcObject = null;
  if (view) showCast(view.state.cast);
  await finalize;
}

$("castBtn").onclick = async () => {
  castNotice = "";
  castNoticeBad = false;
  const active = Boolean(view?.state?.cast?.active);
  if (!active) await stopShare();
  $("castBtn").disabled = true;
  try {
    const reply = await post("/api/cast", active
      ? { action: "stop" }
      : { action: "start", eye: $("castEye").value, address: $("castIp").value, record: $("castRecord").checked, participant: person || "" });
    if (reply.error) {
      castNotice = reply.error;
      castNoticeBad = true;
    } else if (active && reply.saved) {
      castNotice = "Saved video: " + reply.saved;
      castNoticeBad = false;
    }
  } finally {
    $("castBtn").disabled = false;
    soon();
  }
};

$("castEye").onchange = async () => {
  const eye = $("castEye").value;
  await post("/api/settings", { cast_eye: eye });
  if (view?.state?.cast?.active) {
    castStreamKey = "";
    $("castImg").removeAttribute("src");
    await post("/api/cast", {
      action: "start", eye, address: $("castIp").value,
      record: $("castRecord").checked, participant: person || "",
    });
  }
  soon();
};

$("castRecord").onchange = async () => {
  const on = $("castRecord").checked;
  await post("/api/settings", { cast_record: on });
  if (castShareStream) {
    if (on && !shareRec) await startShareRecording(castShareStream);
    else if (!on && shareRec) await stopShareRecording();
  } else if (view?.state?.cast?.active) {
    castStreamKey = "";
    $("castImg").removeAttribute("src");
    await post("/api/cast", {
      action: "start", eye: $("castEye").value, address: $("castIp").value,
      record: on, participant: person || "",
    });
  }
  soon();
};

$("castVideos").onclick = () => post("/api/folder", { what: "videos" });

$("castIp").onchange = () => post("/api/settings", { cast_ip: $("castIp").value });

$("castWifi").onclick = async () => {
  castNotice = "Enabling Wi-Fi ADB over USB…";
  castNoticeBad = false;
  if (view) showCast(view.state.cast);
  $("castWifi").disabled = true;
  try {
    const reply = await post("/api/cast", { action: "wifi" });
    if (reply.error) {
      castNotice = reply.error;
      castNoticeBad = true;
    } else {
      if (reply.ip) $("castIp").value = reply.ip;
      castNotice = reply.message || "Wi-Fi ADB ready.";
      castNoticeBad = false;
    }
  } finally {
    $("castWifi").disabled = false;
    soon();
  }
};

$("castShare").onclick = async () => {
  castNotice = "";
  castNoticeBad = false;
  if (castShareStream) return stopShare();
  if (!navigator.mediaDevices?.getDisplayMedia) {
    castNotice = "This browser does not support window sharing.";
    castNoticeBad = true;
    if (view) showCast(view.state.cast);
    return;
  }
  try {
    if (view?.state?.cast?.active) await post("/api/cast", { action: "stop" });
    const stream = await navigator.mediaDevices.getDisplayMedia({ video: true, audio: false });
    castShareStream = stream;
    $("castVideo").srcObject = stream;
    stream.getVideoTracks()[0].onended = stopShare;
    if (view) showCast(view.state.cast);
    if ($("castRecord").checked) startShareRecording(stream);
  } catch (error) {
    if (error?.name !== "NotAllowedError") {
      castNotice = "Could not share window: " + error.message;
      castNoticeBad = true;
      if (view) showCast(view.state.cast);
    }
  }
};

window.addEventListener("beforeunload", () => {
  if (!shareRec) return;
  const file = shareRec.file;
  try { if (shareRec.recorder.state !== "inactive") shareRec.recorder.stop(); } catch {}
  fetch("/api/cast/rec/stop", {
    method: "POST", headers: { "X-App": "1" },
    body: JSON.stringify({ file }), keepalive: true,
  }).catch(() => {});
});

$("castFull").onclick = () => {
  const stage = $("castStage");
  if (document.fullscreenElement) document.exitFullscreen();
  else stage.requestFullscreen?.();
};

const dropped = (file) => file && openRecording({ name: file.name, size: file.size }, file);

// ---- participant CSV drag-and-drop & collapsible per-field import drawer --------

const CSV_FIELDS = [
  { kind: "quest_markers", title: "Quest markers", cols: "t_s, EventMarker", match: (t) => t.markers && /quest/i.test(t.name) },
  { kind: "other_markers", title: "Other markers", cols: "t_s, ch0", match: (t) => t.markers && !/quest/i.test(t.name) },
  { kind: "gsr",           title: "GSR",           cols: "t_s, GSR_uS", match: (t) => !t.markers && t.type.toUpperCase() === "GSR" },
  { kind: "ppg",           title: "PPG",           cols: "t_s, PPG_raw", match: (t) => !t.markers && t.type.toUpperCase() === "PPG" },
  { kind: "eeg",           title: "EEG",           cols: "t_s, Fp1, Fp2, …", match: (t) => !t.markers && t.type.toUpperCase() === "EEG" },
  { kind: "accel",         title: "Accel",         cols: "t_s, Accel_X, Accel_Y, Accel_Z", match: (t) => !t.markers && t.type.toUpperCase() === "ACCEL" },
  { kind: "headpose",      title: "HeadPose",      cols: "t_s, PosX, PosY, PosZ, …", match: (t) => !t.markers && t.type.toUpperCase() === "MOCAP" },
  { kind: "baseline",      title: "Baseline",      cols: "tension, valence, arousal", match: null },
];

function isFileDrag(event) {
  return Boolean(event.dataTransfer && [...event.dataTransfer.types].includes("Files"));
}

function clearDropHints() {
  $("charts").classList.remove("drop-card");
  $("chartDropBanner").hidden = true;
  for (const el of document.querySelectorAll(".track.drop-row")) el.classList.remove("drop-row");
  for (const el of document.querySelectorAll(".csv-slot.over")) el.classList.remove("over");
}

async function uploadParticipantCsvs(fileList, target = "", kind = "") {
  const files = [...(fileList || [])].filter((f) => f && f.name.toLowerCase().endsWith(".csv"));
  if (!files.length) {
    csvBusy = "Drop .csv files here (drop .xdf files in Recordings below).";
    csvBusyBad = true;
    if (view) show(view.state);
    return;
  }
  if (!person) {
    alert("Add or select a participant on the left before importing CSV files.");
    return;
  }
  const useTarget = files.length === 1 ? target : "";
  const useKind = files.length === 1 ? kind : "";
  const okNames = [];
  let loadedChart = false;
  csvBusyBad = false;
  try {
    for (let i = 0; i < files.length; i++) {
      const file = files[i];
      csvBusy = `Importing ${file.name}${files.length > 1 ? ` (${i + 1}/${files.length})` : ""} for ${person}…`;
      $("csvStatus").textContent = csvBusy;
      $("csvStatus").className = "";
      const params = new URLSearchParams({ participant: person, name: file.name });
      if (useTarget) params.set("target", useTarget);
      if (useKind) params.set("kind", useKind);
      const reply = await post("/api/participant/csv?" + params.toString(), file);
      if (reply.error) {
        csvBusy = `${file.name}: ${reply.error}`;
        csvBusyBad = true;
        if (view) show(view.state);
        return;
      }
      if (reply.kind === "baseline") {
        if (reply.baseline) {
          baselines[person] = { ...reply.baseline, time: reply.saved || "" };
          loadBaselineForm(person);
        }
        okNames.push("baseline");
      } else {
        loadedChart = true;
        okNames.push(...(reply.tracks || [file.name]));
      }
    }
    csvBusy = `Imported ${okNames.join(", ")} for ${person}`;
    csvBusyBad = false;
    if (loadedChart) {
      savedSet.add(person);
      $("tracks").replaceChildren();
      source = "participant";
      range = "all";
    }
    soon();
    setTimeout(() => {
      if (!csvBusyBad && csvBusy.startsWith("Imported ")) {
        csvBusy = "";
        if (view) show(view.state);
      }
    }, 5000);
  } catch (err) {
    csvBusy = "CSV import failed: " + (err?.message || err);
    csvBusyBad = true;
    if (view) show(view.state);
  }
}

function wireTrackDrop(row) {
  row.ondragover = (event) => {
    if (!isFileDrag(event)) return;
    event.preventDefault();
    event.stopPropagation();
    $("charts").classList.remove("drop-card");
    $("chartDropBanner").hidden = true;
    for (const el of document.querySelectorAll(".track.drop-row")) {
      if (el !== row) el.classList.remove("drop-row");
    }
    row.dataset.dropHint = person
      ? `Drop CSV to replace ${row.dataset.name} (${person})`
      : "Select a participant on the left first";
    row.classList.add("drop-row");
  };
  row.ondragleave = (event) => {
    if (!row.contains(event.relatedTarget)) row.classList.remove("drop-row");
  };
  row.ondrop = (event) => {
    if (!isFileDrag(event)) return;
    event.preventDefault();
    event.stopPropagation();
    const targetName = row.dataset.name || "";
    clearDropHints();
    uploadParticipantCsvs(event.dataTransfer.files, targetName, "");
  };
}

function renderCsvSlots(state) {
  const tracks = state.saved_meta && state.saved_meta.participant === person ? (state.saved_meta.tracks || []) : [];
  const hasBaseline = Boolean(person && baselines[person]);
  const key = JSON.stringify([person, tracks, hasBaseline]);
  if ($("csvSlots").dataset.shown === key) return;
  $("csvSlots").dataset.shown = key;
  $("csvDrawerTitle").innerHTML =
    `Import CSV files for <b>${person}</b> (same columns as <code>xdf → csv</code>) — drop onto a field or directly onto any chart row.`;

  $("csvSlots").replaceChildren(...CSV_FIELDS.map((field) => {
    const matches = field.match ? tracks.filter(field.match) : [];
    const loaded = field.kind === "baseline" ? hasBaseline : matches.length > 0;
    const slot = document.createElement("div");
    slot.className = "csv-slot" + (loaded ? " loaded" : "");
    slot.title = `Click or drop a .csv file to ${loaded ? "replace" : "load"} ${field.title} for ${person}`;

    const info = document.createElement("div");
    info.className = "csv-slot-info";
    const title = document.createElement("div");
    title.className = "csv-slot-title";
    title.textContent = field.title;
    const cols = document.createElement("div");
    cols.className = "csv-slot-cols";
    cols.textContent = loaded && matches.length ? matches.map((m) => m.name).join(", ") : field.cols;
    info.append(title, cols);

    const tag = document.createElement("span");
    tag.className = "csv-slot-tag";
    if (field.kind === "baseline") {
      tag.textContent = hasBaseline ? "saved" : "Drop .csv";
    } else if (matches.length) {
      const m0 = matches[0];
      tag.textContent = m0.markers ? `${m0.count} markers` : `${m0.count} ch`;
    } else {
      tag.textContent = "Drop .csv";
    }

    slot.append(info, tag);

    if (matches.length) {
      const clear = document.createElement("button");
      clear.type = "button";
      clear.className = "csv-slot-clear";
      clear.textContent = "×";
      clear.title = `Remove ${matches[0].name} from ${person}`;
      clear.onclick = async (event) => {
        event.stopPropagation();
        if (!(await askConfirm("Remove saved track?", `Remove ${matches[0].name} from ${person}'s saved charts?`))) return;
        await post("/api/participant/track/delete", { participant: person, name: matches[0].name });
        $("csvSlots").dataset.shown = "";
        soon();
      };
      slot.append(clear);
    }

    slot.onclick = () => {
      csvPendingKind = field.kind;
      $("csvSlotInput").value = "";
      $("csvSlotInput").click();
    };
    slot.ondragover = (event) => {
      if (!isFileDrag(event)) return;
      event.preventDefault();
      event.stopPropagation();
      $("charts").classList.remove("drop-card");
      $("chartDropBanner").hidden = true;
      slot.classList.add("over");
    };
    slot.ondragleave = (event) => {
      if (!slot.contains(event.relatedTarget)) slot.classList.remove("over");
    };
    slot.ondrop = (event) => {
      if (!isFileDrag(event)) return;
      event.preventDefault();
      event.stopPropagation();
      clearDropHints();
      uploadParticipantCsvs(event.dataTransfer.files, "", field.kind);
    };
    return slot;
  }));
}

$("csvToggle").onclick = () => {
  if (!person) return;
  csvDrawerOpen = !csvDrawerOpen;
  if (view) show(view.state);
};
$("csvBrowseAll").onclick = () => {
  $("csvMultiInput").value = "";
  $("csvMultiInput").click();
};
$("csvMultiInput").onchange = () => uploadParticipantCsvs($("csvMultiInput").files, "", "");
$("csvSlotInput").onchange = () => uploadParticipantCsvs($("csvSlotInput").files, "", csvPendingKind);

$("charts").ondragover = (event) => {
  if (!isFileDrag(event)) return;
  event.preventDefault();
  $("charts").classList.add("drop-card");
  $("chartDropBanner").textContent = person
    ? `Drop .csv file(s) to load for ${person} (drop onto a chart row to replace that row)`
    : "Add or select a participant on the left before dropping CSV files";
  $("chartDropBanner").hidden = false;
};
$("charts").ondragleave = (event) => {
  if (!$("charts").contains(event.relatedTarget)) {
    $("charts").classList.remove("drop-card");
    $("chartDropBanner").hidden = true;
  }
};
$("charts").ondrop = (event) => {
  if (!isFileDrag(event)) return;
  event.preventDefault();
  clearDropHints();
  uploadParticipantCsvs(event.dataTransfer.files, "", "");
};
window.addEventListener("dragend", clearDropHints);

$("drop").onclick = () => $("choose").click();
$("choose").onchange = () => dropped($("choose").files[0]);
$("drop").ondragover = () => $("drop").classList.add("over");
$("drop").ondragleave = () => $("drop").classList.remove("over");
$("drop").ondrop = (event) => {
  $("drop").classList.remove("over");
  dropped(event.dataTransfer.files[0]);
};
window.ondragover = window.ondrop = (event) => event.preventDefault();   // a file dropped anywhere must not replace the page

poll();
