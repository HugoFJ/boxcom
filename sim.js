// BoxCom block working simulator: page side.
// The rules live in boxcom_core.py and boxcom_sim.py, run by Pyodide.
// This file draws the panel, passes clicks in, and plays the bells.
"use strict";

const ART = "art/";
const M = 16;                                 // margin
const CASE = { x: M, y: M, w: 211, h: 614 };  // instrument case (2x art at 0.6)
const UI = 1.2;                               // instrument layout units -> px
const CX = 243, CY = 222;                     // comms back plate (2x art at 0.5)
const BX = 739, BY = 222;                     // signal box switch plate

const WIDE = [216, 28], FULL = [439, 29], CLS = [66, 44];
const BUTTONS = {
  call: ["Call_Attention", 20, 40, FULL],
  tes: ["Train_Entering_Section", 18, 220, WIDE],
  tos_ack: ["Acknowledge_Train_Out", 18, 254, WIDE],
  cancel: ["Cancel_Train", 18, 288, WIDE],
  tes_ack: ["Acknowledge_Train_Entering", 246, 220, WIDE],
  tos: ["Train_Out_Of_Section", 246, 254, WIDE],
  cancel_ack: ["Acknowledge_Cancel", 246, 288, WIDE],
  obstruction: ["Obstruction_Danger_Full", 20, 326, FULL],
};
for (let k = 0; k < 6; k++) {
  const dx = (k % 3) * 74, dy = 114 + Math.floor(k / 3) * 52;
  BUTTONS["class" + k] = ["Class_" + k, 18 + dx, dy, CLS];
  BUTTONS["rxclass" + k] = ["Class_" + k, 246 + dx, dy, CLS];
}
const LAMP = { off: "unlit", white: "white", amber: "amber", red: "red", green: "green" };
const DIAL = { LINE_CLEAR: "line_clear", NORMAL: "normal", TRAIN_ON_LINE: "train_on_line" };
const HINT = [18, 364, 444, 32];
const BELL_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2.5a1.3 1.3 0 0 1 1.3 1.3v.6A6.3 6.3 0 0 1 18.3 10.6v4.2l2 2.6a.8.8 0 0 1-.6 1.3H4.3a.8.8 0 0 1-.6-1.3l2-2.6v-4.2a6.3 6.3 0 0 1 5-6.2v-.6A1.3 1.3 0 0 1 12 2.5Zm-2.6 17.2h5.2a2.6 2.6 0 0 1-5.2 0Z"/></svg>';

const $ = (id) => document.getElementById(id);
let py = null, simmod = null;
let running = false, timer = null, userBox = "A";
let els = {}, shown = {};
let doneShown = false;
let lastBell = null;

// ------------------------------------------------------------------ audio
const Bells = {
  ctx: null, buf: {}, queue: [], busy: false, muted: false,
  async init() {
    if (this.ctx) { this.wake(); return; }
    // iPhone and iPad: "playback" lets bells sound with the ring/silent switch set to silent
    try { if (navigator.audioSession) navigator.audioSession.type = "playback"; } catch (e) { /* older Safari */ }
    this.ctx = new (window.AudioContext || window.webkitAudioContext)();
    this.wake();
    // iOS only unlocks audio once a sound has started inside a touch: play a silent one now
    const quiet = this.ctx.createBuffer(1, 1, 22050), q = this.ctx.createBufferSource();
    q.buffer = quiet; q.connect(this.ctx.destination); q.start(0);
    // iOS suspends audio when the page is hidden or a call comes in: wake it on the next touch
    const again = () => this.wake();
    document.addEventListener("pointerdown", again, true);
    document.addEventListener("touchend", again, true);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) this.wake(); });
    const names = ["SWITCH"];
    for (const c of ["CA", "TES", "TOS", "OBS", "CANCEL", "CL0", "CL1", "CL2", "CL3", "CL4", "CL5", "CLOSE", "OPEN", "STRIKE"])
      for (const s of ["C", "B", "BH"]) names.push(c + "_" + s);
    await Promise.all(names.map(async (n) => {
      try {
        const r = await fetch("sounds/" + n + ".mp3");
        this.buf[n] = await this.ctx.decodeAudioData(await r.arrayBuffer());
      } catch (e) { /* missing sound: skipped */ }
    }));
  },
  wake() {
    if (this.ctx && this.ctx.state !== "running") this.ctx.resume().catch(() => {});
  },
  now(name) {                               // immediate, not queued (switch click, tapper)
    if (this.muted || !this.ctx || !this.buf[name]) return;
    const s = this.ctx.createBufferSource(); s.buffer = this.buf[name];
    s.connect(this.ctx.destination); s.start();
  },
  play(sample, code) {                      // bell codes: one after another, never overlapping
    if (this.muted || !this.ctx) return;
    const b = this.buf[code + "_" + sample];
    if (!b) return;
    this.queue.push(b);
    this._next();
  },
  _next() {
    if (this.busy || !this.queue.length) return;
    if (this.ctx.state !== "running") { this.wake(); setTimeout(() => this._next(), 250); return; }
    this.busy = true;
    const s = this.ctx.createBufferSource(); s.buffer = this.queue.shift();
    s.connect(this.ctx.destination);
    s.onended = () => setTimeout(() => { this.busy = false; this._next(); }, 300);
    s.start();
  },
  clunk() {                                 // a refused press
    if (this.muted || !this.ctx) return;
    const t = this.ctx.currentTime, o = this.ctx.createOscillator(), g = this.ctx.createGain();
    o.type = "triangle"; o.frequency.setValueAtTime(120, t); o.frequency.exponentialRampToValueAtTime(60, t + 0.12);
    g.gain.setValueAtTime(0.35, t); g.gain.exponentialRampToValueAtTime(0.001, t + 0.16);
    o.connect(g); g.connect(this.ctx.destination); o.start(t); o.stop(t + 0.17);
  },
  clear() { this.queue = []; },
};

// ------------------------------------------------------------------ drawing
function img(src, x, y, w, h, cls) {
  const i = new Image();
  i.src = ART + src; i.style.left = x + "px"; i.style.top = y + "px";
  i.style.width = w + "px"; i.style.height = h + "px"; i.draggable = false;
  if (cls) i.className = cls;
  $("stage").appendChild(i);
  return i;
}

function hit(x, y, w, h, fn, cls) {
  const d = document.createElement("div");
  d.className = "hit " + (cls || "");
  Object.assign(d.style, { left: x + "px", top: y + "px", width: w + "px", height: h + "px" });
  d.addEventListener("pointerdown", (e) => { e.preventDefault(); fn(); });
  $("stage").appendChild(d);
  return d;
}

function setSrc(key, src) {
  if (shown[key] !== src) { els[key].src = ART + src; shown[key] = src; }
}

function buildPanel(box) {
  const stage = $("stage");
  stage.querySelectorAll("img, .hit, #hint").forEach((n) => n.remove());
  els = {}; shown = {};
  const tag = box === "A" ? "A_CMR" : "B_CRS";
  img("Instrument_Case_" + tag + ".png", CASE.x, CASE.y, CASE.w, CASE.h);
  img("BoxCom_Panel_" + tag + "_2x.png", CX, CY, 480, 408);
  img("Box_Switch_Plate.png", BX, BY, 128, 150);

  // instrument: top dial repeats the line this box sends on; bottom is its own (receiving) line
  els.dial_top = img("Instrument_Dial_unknown.png", CASE.x + 20 * UI, CASE.y + 46 * UI, 163, 130);
  els.dial_bottom = img("Instrument_Dial_unknown.png", CASE.x + 20 * UI, CASE.y + 206 * UI, 163, 130);
  const sx = CASE.x + 32 * UI, sy = CASE.y + 322 * UI;
  els.switch = img("Instrument_Switch_normal.png", sx, sy, 134, 134);
  [["LINE_CLEAR", 32, 37], ["NORMAL", 69, 37], ["TRAIN_ON_LINE", 106, 38]].forEach(([pos, zx, zw]) =>
    hit(CASE.x + zx * UI, sy, zw * UI, 112 * UI, () => selector(pos), "sel"));
  const tx = CASE.x + 60 * UI, ty = CASE.y + 464 * UI;
  els.tapper = img("Instrument_Tapper_released.png", tx, ty, 67, 53);
  hit(tx, ty, 67, 53, tap);

  for (const [b, [stem, x, y, [w, h]]] of Object.entries(BUTTONS)) {
    els[b] = img(stem + "_unlit.png", CX + x, CY + y, w, h);
    hit(CX + x, CY + y, w, h, () => press(b), "btn");
  }
  const h = document.createElement("div");
  h.id = "hint";
  Object.assign(h.style, { left: CX + HINT[0] + "px", top: CY + HINT[1] + "px", width: HINT[2] + "px", height: HINT[3] + "px" });
  stage.appendChild(h);

  els.key = img("Box_Switch_Handle_in.png", BX + 32, BY + 36, 64, 64);
  els.box_lamp = img("Box_Switch_Lamp_unlit.png", BX + 14, BY + 112, 26, 26);
  hit(BX + 32, BY + 36, 32, 64, () => press("key_in"));
  hit(BX + 64, BY + 36, 32, 64, () => press("key_out"));

  $("endA").parentElement.classList.toggle("me", box === "A");
  $("endB").parentElement.classList.toggle("me", box === "B");
  fit();
}

function preload() {
  const states = Object.values(LAMP);
  const stems = new Set(Object.values(BUTTONS).map((b) => b[0]));
  for (const s of stems) for (const st of states) new Image().src = ART + s + "_" + st + ".png";
  for (const d of Object.values(DIAL).concat(["unknown"])) new Image().src = ART + "Instrument_Dial_" + d + ".png";
  for (const d of Object.values(DIAL)) new Image().src = ART + "Instrument_Switch_" + d + ".png";
}

// Scale the panel to fit the screen: width and height on tablets and computers;
// width only where fitting the height would make it too small to use (phones).
function fit() {
  const W = 883, H = 646;
  const top = $("wrap").getBoundingClientRect().top + window.scrollY;
  const availW = window.innerWidth - 16;
  const availH = window.innerHeight - top - 8;
  const byWidth = availW / W, byBoth = Math.min(byWidth, availH / H);
  const landscape = window.innerWidth > window.innerHeight;
  // landscape: whole panel on screen, unless that would be too small to use (phones)
  let s = landscape ? (byBoth >= 0.55 ? byBoth : byWidth) : (byBoth >= 0.75 * byWidth ? byBoth : byWidth);
  s = Math.max(0.3, Math.min(2.2, s));
  const st = $("stage");
  st.style.transform = "scale(" + s + ")";
  st.style.marginLeft = Math.max(0, (availW - W * s) / 2) + "px";
  $("wrap").style.height = H * s + 8 + "px";
}
window.addEventListener("resize", fit);
window.addEventListener("orientationchange", () => setTimeout(fit, 300));
document.addEventListener("fullscreenchange", fit);
document.addEventListener("webkitfullscreenchange", fit);

// Full screen: offered where the browser allows it (desktop, Android, iPad; not iPhone)
function setupFullscreen() {
  const el = document.documentElement, btn = $("full");
  const can = document.fullscreenEnabled || document.webkitFullscreenEnabled;
  if (!can) return;
  btn.hidden = false;
  const isFull = () => document.fullscreenElement || document.webkitFullscreenElement;
  const label = () => { btn.textContent = isFull() ? "Exit full screen" : "Full screen"; };
  btn.addEventListener("click", () => {
    if (isFull()) (document.exitFullscreen || document.webkitExitFullscreen).call(document);
    else (el.requestFullscreen || el.webkitRequestFullscreen).call(el);
    btn.blur();
  });
  document.addEventListener("fullscreenchange", label);
  document.addEventListener("webkitfullscreenchange", label);
}

function flash(colour, on) {
  if (colour === "flash_red") return on ? "red" : "off";
  if (colour === "flash_amber") return on ? "amber" : "off";
  if (colour === "flash_white") return on ? "white" : "off";
  return colour;
}

function render(f, now) {
  const on = (now % 1.0) < 0.5;
  for (const [b, c] of Object.entries(f.lamps)) {
    if (!BUTTONS[b]) continue;
    setSrc(b, BUTTONS[b][0] + "_" + LAMP[flash(c, on)] + ".png");
  }
  setSrc("dial_top", "Instrument_Dial_" + (DIAL[f.dials[f.send_line]] || "unknown") + ".png");
  setSrc("dial_bottom", "Instrument_Dial_" + (DIAL[f.dials[f.recv_line]] || "unknown") + ".png");
  setSrc("switch", "Instrument_Switch_" + (DIAL[f.selector] || "normal") + ".png");
  setSrc("key", "Box_Switch_Handle_" + (f.box_switch === "OUT" ? "out" : "in") + ".png");
  const bl = { amber: "amber", red: "red", flash_amber: on ? "amber" : "unlit" }[f.box_lamp] || "unlit";
  setSrc("box_lamp", "Box_Switch_Lamp_" + bl + ".png");

  const h = $("hint"), key = f.hint + "|" + (f.bell || "");
  if (h.dataset.key !== key) {
    h.dataset.key = key;
    h.textContent = f.hint;
    if (f.bell) {
      const b = document.createElement("span");
      b.className = "bellcode";
      b.innerHTML = BELL_SVG + "<b>" + f.bell + "</b>";
      b.title = "Bell code: tap " + f.bell + " on the tapper or space bar";
      h.appendChild(b);
    }
  }
  h.className = f.hint_kind;
  if (lastBell !== (f.bell || "")) {
    lastBell = f.bell || "";
    document.querySelectorAll("#bellrows tr").forEach((tr) => tr.classList.toggle("next", tr.dataset.code === lastBell));
  }

  drawTrains(f.trains);
  const hz = $("hazard");
  hz.style.display = f.hazard && f.hazard !== "cleared" ? "block" : (f.hazard === "cleared" ? "block" : "none");
  hz.className = f.hazard === "cleared" ? "cleared" : "";
  hz.textContent = f.hazard === "cleared" ? "LINE CLEARED" : "OBSTRUCTION";

  const mm = Math.floor(f.elapsed / 60), ss = String(f.elapsed % 60).padStart(2, "0");
  $("stats").innerHTML = '<div class="cardhead">SCORE</div>Time<b>' + mm + ":" + ss + "</b>Wrong moves<b>" + f.wrong + "</b>" +
    (f.target !== null && f.target !== undefined ? "Your train<b>Class " + f.target + "</b>" : "");

  if (f.complete && !doneShown) {
    doneShown = true;
    setTimeout(() => {
      $("donetext").textContent = "Time " + mm + ":" + ss + ", " +
        (f.wrong === 0 ? "with no wrong moves." : f.wrong + " wrong move" + (f.wrong === 1 ? "" : "s") + ".");
      $("done").hidden = false;
    }, 1500);
  }
}

function drawTrains(trains) {
  const track = $("track");
  track.querySelectorAll(".train, .trainlabel").forEach((n) => n.remove());
  const x0 = 96, x1 = track.clientWidth - 96;        // trains wait just clear of the boxes
  for (const t of trains) {
    const up = t.from === "A";
    let p = t.state === "waiting" || t.state === "failed" ? 0 : t.pos;
    const x = up ? x0 + p * (x1 - x0) : x1 - p * (x1 - x0);
    const y = up ? 23 : 47;
    const d = document.createElement("div");
    d.className = "train" + (t.mine ? " mine" : "") + (t.state === "stopped" ? " stopped" : "") + (t.state === "failed" ? " failed" : "");
    d.style.left = x + "px"; d.style.top = y + "px";
    d.textContent = "Class " + t.k;
    track.appendChild(d);
    const l = document.createElement("div");
    l.className = "trainlabel";
    l.style.left = x + "px"; l.style.top = (up ? y - 21 : y + 8) + "px";
    l.textContent = { waiting: "waiting", running: "in section", stopped: "stopped",
                      failed: "will not run", arrived: t.tail ? "passed complete" : "arriving" }[t.state] || "";
    track.appendChild(l);
  }
}

function coach(text, kind) {
  const li = document.createElement("li");
  li.textContent = text; li.className = kind || "";
  const ol = $("coach");
  ol.appendChild(li);
  while (ol.children.length > 14) ol.removeChild(ol.firstChild);
}

function events(f) {
  for (const [sample, code] of f.bells) Bells.play(sample, code);
  for (const text of f.coach) { coach(text, "fb"); Bells.clunk(); }
  for (const text of (f.heard || [])) coach(text, "heard");
  for (const [text, kind] of f.alerts) {
    if (kind === "brief") { $("brief").textContent = text; continue; }
    $("alert").textContent = text;
    $("alert").className = kind;
    coach(text, "event");
  }
}

// ------------------------------------------------------------------ input
const nowS = () => performance.now() / 1000;

function apply(json) {
  const f = JSON.parse(json);
  events(f);
  render(f, nowS());
}

function press(b) {
  if (!running) return;
  apply(simmod.press(b, nowS()));
}

function selector(pos) {
  if (!running) return;
  Bells.now("SWITCH");
  apply(simmod.selector(pos, nowS()));
}

function tap() {
  if (!running) return;
  Bells.now("STRIKE_C");
  setSrc("tapper", "Instrument_Tapper_pressed.png");
  setTimeout(() => setSrc("tapper", "Instrument_Tapper_released.png"), 140);
  apply(simmod.press("tap", nowS()));
}

async function start() {
  if (document.activeElement) document.activeElement.blur();
  $("done").hidden = true;
  doneShown = false;
  await Bells.init();
  Bells.clear();
  userBox = $("box").value;
  buildPanel(userBox);
  $("coach").innerHTML = "";
  $("alert").textContent = "";
  const r = JSON.parse(simmod.new(userBox, $("scenario").value, nowS()));
  events(Object.assign({ bells: [], coach: [] }, r));
  running = true;
  runningAs = $("box").value + "/" + $("scenario").value;
  startLabel();
  if (timer) clearInterval(timer);
  timer = setInterval(() => apply(simmod.step(nowS())), 100);
}

// One button: "Start exercise", or "Start again" for the exercise already running.
// A new box or exercise chosen mid-run shows "Start exercise", highlighted, until pressed.
let runningAs = null;
function startLabel() {
  const chosen = $("box").value + "/" + $("scenario").value;
  const same = running && chosen === runningAs;
  $("start").textContent = same ? "Start again" : "Start exercise";
  $("start").classList.toggle("pending", running && !same);
}

function showBlurb() {
  const s = window.SCENARIOS.find((x) => x.id === $("scenario").value);
  $("blurb").innerHTML = (s ? s.blurb : "") +
    ' <span class="tip">Press the buttons, or tap the bell codes on the tapper (space bar on a keyboard).</span>';
  fit();
}

async function boot() {
  buildPanel("A");
  setupFullscreen();
  if (location.protocol === "file:") {
    $("loadmsg").innerHTML = "This page has been opened straight from a file, and browsers block it from " +
      "loading the simulator that way. Publish the folder on a website (for example GitHub Pages), " +
      "or double-click <b>Run simulator locally.bat</b> in this folder.";
    return;
  }
  preload();
  try {
    py = await loadPyodide({ indexURL: "pyodide/" });
    for (const name of ["boxcom_core.py", "boxcom_sim.py"]) {
      const text = await (await fetch(name + "?v=" + (window.BOXCOM_VERSION || ""), { cache: "no-cache" })).text();
      py.FS.writeFile(name, text);
    }
    simmod = py.pyimport("boxcom_sim");
  } catch (e) {
    $("loadmsg").textContent = "The simulator could not start: " + e;
    return;
  }
  window.SCENARIOS = JSON.parse(simmod.scenarios());
  const rows = $("bellrows");
  for (const [code, meaning] of JSON.parse(simmod.bell_key())) {
    const tr = document.createElement("tr");
    if (!code) { tr.className = "sub"; tr.innerHTML = '<td colspan="2"></td>'; tr.firstChild.textContent = meaning; }
    else {
      tr.dataset.code = code;
      tr.innerHTML = "<td></td><td></td>";
      tr.children[0].textContent = code; tr.children[1].textContent = meaning;
    }
    rows.appendChild(tr);
  }
  const sel = $("scenario");
  for (const s of window.SCENARIOS) {
    const o = document.createElement("option"); o.value = s.id; o.textContent = s.title; sel.appendChild(o);
  }
  sel.addEventListener("change", () => { showBlurb(); startLabel(); });
  showBlurb();
  $("loading").hidden = true;
  $("start").disabled = false;
  startLabel();
  $("start").addEventListener("click", start);
  $("again").addEventListener("click", start);
  $("close").addEventListener("click", () => { $("done").hidden = true; });
  $("box").addEventListener("change", () => { if (!running) buildPanel($("box").value); startLabel(); });
  // space bar = bell tapper (ignored when typing in a control, and on key repeat)
  // (a focused button would otherwise take the space as a click and restart the exercise)
  document.addEventListener("keydown", (e) => {
    if (e.code !== "Space" || /^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName)) return;
    e.preventDefault();
    if (!e.repeat) tap();
  });
  document.addEventListener("keyup", (e) => { if (e.code === "Space") e.preventDefault(); });
  $("mute").addEventListener("change", (e) => { Bells.muted = e.target.checked; if (Bells.muted) Bells.clear(); });
}

boot();
