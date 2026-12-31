const $ = (id) => document.getElementById(id);
const clock = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
const setText = (id, value) => { if ($(id).textContent !== value) $(id).textContent = value; };
const HOT = 95;

function toSignIn(reply) {
  if (reply.status === 401) location.replace("/");
  return reply;
}

// Sends one instruction to the PC. Returns an error to show, or "".
async function tell(path, body, type = "application/json") {
  try {
    const reply = toSignIn(await fetch(path, {
      method: "POST",
      headers: { "Content-Type": type },
      body: type === "application/json" ? JSON.stringify(body) : body,
    }));
    return reply.ok ? "" : (await reply.json()).error;
  } catch {
    return "Can't reach your PC. Try again.";
  }
}

const make = (tag, properties = {}, ...children) => {
  const node = Object.assign(document.createElement(tag), properties);
  node.append(...children);
  return node;
};
const timer = (seconds) => `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;

// ------------------------------------------------------------------ camera
// Asks for one picture at a time and always gets the newest, so a slow
// connection shows fewer pictures rather than old ones.

const camera = { on: false, run: 0, seq: 0, mode: "saver" };
const view = $("view");
const paint = view.getContext("2d");
const pause = (ms) => new Promise((done) => setTimeout(done, ms));

async function watch(run) {
  const live = () => camera.on && camera.run === run;
  while (live()) {
    if (document.hidden) { await pause(400); continue; }
    try {
      const reply = toSignIn(await fetch(`/api/frame?after=${camera.seq}&mode=${camera.mode}`));
      if (reply.status === 200) {
        const picture = await createImageBitmap(await reply.blob());
        if (!live()) return;
        camera.seq = Number(reply.headers.get("X-Frame"));
        if (view.width !== picture.width) { view.width = picture.width; view.height = picture.height; }
        paint.drawImage(picture, 0, 0);
        picture.close();
        $("photo").disabled = false;
        setText("stage-note", "");
        $("stage").classList.add("on");
      } else if (reply.status !== 204) {
        setText("stage-note", (await reply.json()).error);
        await pause(2500);
      }
    } catch {
      if (!live()) return;
      setText("stage-note", "Lost connection. Trying again.");
      await pause(2000);
    }
  }
}

function setCamera(on) {
  camera.on = on;
  camera.run += 1;
  setText("open", on ? "Close camera" : "Open camera");
  setText("stage-note", on ? "Opening the camera" : "");
  $("bright").disabled = $("sharp").disabled = !on;
  if (on) watch(camera.run);
  else { $("stage").classList.remove("on"); $("photo").disabled = true; }
}

$("open").addEventListener("click", () => setCamera(!camera.on));
$("bright").addEventListener("click", () => {
  const on = $("stage").classList.toggle("bright");
  $("bright").setAttribute("aria-pressed", on);
});
$("sharp").addEventListener("click", () => {
  camera.mode = camera.mode === "saver" ? "sharp" : "saver";
  $("sharp").setAttribute("aria-pressed", camera.mode === "sharp");
});
$("photo").addEventListener("click", () => view.toBlob((blob) => {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = `room-${new Date().toISOString().slice(0, 19).replaceAll(":", "-")}.jpg`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 5000);
}, "image/jpeg", 0.92));

// ------------------------------------------------------------------- sound

const MULAW = Float32Array.from({ length: 256 }, (_, i) => {
  const u = ~i & 0xff;
  const size = ((((u & 0x0f) << 3) + 0x84) << ((u & 0x70) >> 4)) - 0x84;
  return (u & 0x80 ? -size : size) / 32768;
});
let sound = null;

async function listen() {
  const session = { stop: new AbortController(), next: 0 };
  sound = session;
  if (navigator.audioSession) navigator.audioSession.type = "playback";
  const context = new AudioContext({ sampleRate: 16000 });
  context.resume();
  const gain = context.createGain();
  gain.gain.value = Number($("volume").value);
  gain.connect(context.destination);
  Object.assign(session, { context, gain });
  $("sound").setAttribute("aria-pressed", "true");
  setText("sound-label", "Stop listening");
  $("volume-row").hidden = false;
  setText("sound-note", "Opening the microphone");
  let problem = "";
  try {
    const reply = toSignIn(await fetch("/api/sound", { signal: session.stop.signal }));
    if (!reply.ok) throw new Error((await reply.json()).error);
    setText("sound-note", "");
    const reader = reply.body.getReader();
    for (;;) {
      const { done, value } = await reader.read();
      if (done) { problem = "The sound stopped. Press Listen to start again."; break; }
      play(session, value);
    }
  } catch (error) {
    if (error.name === "TypeError") problem = "Lost connection. Press Listen to try again.";
    else if (error.name !== "AbortError") problem = error.message;
  }
  if (sound === session) stopListening(problem);
}

function play(session, bytes) {
  const { context, gain } = session;
  const samples = Float32Array.from(bytes, (b) => MULAW[b]);
  const loud = Math.sqrt(samples.reduce((sum, s) => sum + s * s, 0) / samples.length);
  // -60 dB is an empty bar and -10 dB a full one.
  const level = Math.min(1, Math.max(0, (20 * Math.log10(loud + 1e-6) + 60) / 50));
  $("level").style.transform = `scaleX(${level.toFixed(3)})`;
  const now = context.currentTime;
  if (session.next < now + 0.03) session.next = now + 0.3;
  if (session.next - now > 1.5) return;
  const buffer = context.createBuffer(1, samples.length, 16000);
  buffer.copyToChannel(samples, 0);
  const source = context.createBufferSource();
  source.buffer = buffer;
  source.connect(gain);
  source.start(session.next);
  session.next += buffer.duration;
}

function stopListening(message = "") {
  const session = sound;
  sound = null;
  session.stop.abort();
  session.context.close();
  $("sound").setAttribute("aria-pressed", "false");
  setText("sound-label", "Listen");
  $("volume-row").hidden = true;
  $("level").style.transform = "scaleX(0)";
  setText("sound-note", message);
}

$("sound").addEventListener("click", () => (sound ? stopListening() : listen()));
$("volume").addEventListener("input", () => { if (sound) sound.gain.gain.value = Number($("volume").value); });

// -------------------------------------------------------------------- talk
// Records a message here, then the PC plays it. A finished message always
// arrives whole, even on a weak connection.

const VOICE = ["audio/webm;codecs=opus", "audio/mp4", "audio/ogg;codecs=opus"];
const LONGEST = 60;
let voice = null;

function talkNote(text, cancel = false) {
  setText("talk-note", text);
  $("talk-row").hidden = !text;
  $("talk-cancel").hidden = !cancel;
}

async function startTalking() {
  if (!navigator.mediaDevices) return talkNote("Talk needs the secure https address of this page.");
  const session = { chunks: [], keep: true, began: 0 };
  voice = session;
  try {
    session.stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
  } catch {
    voice = null;
    return talkNote("Allow the microphone for this page, then press Talk again.");
  }
  const type = VOICE.find((t) => MediaRecorder.isTypeSupported(t));
  session.recorder = new MediaRecorder(session.stream, { mimeType: type, audioBitsPerSecond: 48000 });
  session.recorder.ondataavailable = (event) => session.chunks.push(event.data);
  session.recorder.onstop = () => sendVoice(session);
  session.recorder.start();
  session.began = Date.now();
  // Otherwise the room's sound would go straight back into the message.
  if (sound) sound.gain.gain.value = 0;
  $("talk").setAttribute("aria-pressed", "true");
  talkNote("Speak now, then press Send.", true);
  session.tick = setInterval(() => {
    const seconds = (Date.now() - session.began) / 1000;
    setText("talk", `Send ${timer(seconds)}`);
    if (seconds >= LONGEST) session.recorder.stop();
  }, 200);
  setText("talk", "Send 0:00");
}

async function sendVoice(session) {
  clearInterval(session.tick);
  session.stream.getTracks().forEach((track) => track.stop());
  if (sound) sound.gain.gain.value = Number($("volume").value);
  $("talk").setAttribute("aria-pressed", "false");
  setText("talk", "Talk");
  if (session.keep && Date.now() - session.began > 400) {
    $("talk").disabled = true;
    talkNote("Playing in your room");
    const error = await tell("/api/talk", new Blob(session.chunks), session.recorder.mimeType);
    talkNote(error || "Your message played in the room.");
    $("talk").disabled = false;
  } else {
    talkNote("");
  }
  voice = null;
}

$("talk").addEventListener("click", () => {
  if (!voice) startTalking();
  else if (voice.recorder?.state === "recording") voice.recorder.stop();
});
$("talk-cancel").addEventListener("click", () => {
  if (voice?.recorder?.state !== "recording") return;
  voice.keep = false;
  voice.recorder.stop();
});

// ------------------------------------------------------- recording and guard

let clip = { state: "idle", seconds: 0, at: 0 };
let guard = { on: false };

function showRecorder(status) {
  clip = { ...status, at: Date.now() };
  drawRecorder();
}
function drawRecorder() {
  const recording = clip.state === "recording";
  const seconds = clip.seconds + (clip.seconds ? (Date.now() - clip.at) / 1000 : 0);
  setText("record", recording ? `Stop ${timer(Math.min(LONGEST, seconds))}` : clip.state === "saving" ? "Saving" : "Record");
  $("record").setAttribute("aria-pressed", recording);
  $("record").disabled = clip.state === "saving";
  setText("record-note", recording ? "Recording with sound, up to 1 minute." : clip.note || "");
}
setInterval(() => { if (clip.state === "recording") drawRecorder(); }, 500);
$("record").addEventListener("click", async () => {
  $("record").disabled = true;
  const error = await tell("/api/record", { on: clip.state === "idle" });
  await refresh();
  if (error) setText("record-note", error);
});

function showGuard(status) {
  guard = status;
  $("guard").setAttribute("aria-checked", status.on);
  setText("guard-note", !status.on ? "Tells you when something moves in the room."
    : status.blind ? "Guard can't see the room. Check the camera."
      : status.ready ? "On. It turns off by itself when you unlock your PC."
        : `Learning the room. Ready in about ${status.left} seconds.`);
}
$("guard").addEventListener("click", async () => {
  const error = await tell("/api/guard", { on: !guard.on });
  await refresh();
  if (error) setText("guard-note", error);
});

// ------------------------------------------------------------------ alerts

const alerts = { phone: null, key: null };

function showAlerts(text) {
  $("alerts").setAttribute("aria-checked", Boolean(alerts.phone));
  $("alerts-test").hidden = !alerts.phone;
  setText("alerts-note", text ?? (alerts.phone
    ? "On. Power cuts, low battery, overheating, movement, finished work and sign-ins."
    : "Power cuts, low battery, overheating, movement and finished work, even when this page is closed."));
}

async function setUpAlerts() {
  if (!window.isSecureContext) return showAlerts("Alerts need the secure https address of this page.");
  if (!("PushManager" in window)) return showAlerts("This browser can't receive alerts. Chrome can.");
  try {
    await navigator.serviceWorker.register("/sw.js");
    alerts.worker = await navigator.serviceWorker.ready;
    alerts.key = (await toSignIn(await fetch("/api/push")).json()).key;
    if (!alerts.key) return showAlerts("Alerts need the python-cryptography package on the PC.");
    alerts.phone = await alerts.worker.pushManager.getSubscription();
    // Tell the PC again, in case it forgot this phone.
    if (alerts.phone) await tell("/api/push/add", { subscription: alerts.phone });
    $("alerts").disabled = false;
    showAlerts(Notification.permission === "denied" ? BLOCKED : undefined);
  } catch {
    showAlerts("Alerts couldn't start. Reload the page to try again.");
  }
}
const BLOCKED = "Notifications are blocked. Allow them in this page's site settings, then try again.";

$("alerts").addEventListener("click", async () => {
  $("alerts").disabled = true;
  setText("alerts-note", alerts.phone ? "Turning off" : "Turning on. This can take a few seconds.");
  let problem;
  try {
    if (alerts.phone) {
      await tell("/api/push/remove", { endpoint: alerts.phone.endpoint });
      await alerts.phone.unsubscribe();
      alerts.phone = null;
    } else if ((await Notification.requestPermission()) !== "granted") {
      problem = BLOCKED;
    } else {
      const phone = await alerts.worker.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: alerts.key });
      problem = (await tell("/api/push/add", { subscription: phone })) || undefined;
      if (problem) await phone.unsubscribe();
      else alerts.phone = phone;
    }
  } catch {
    problem = "The phone refused. Check its notification settings and try again.";
  }
  $("alerts").disabled = false;
  showAlerts(problem);
});
$("alerts-test").addEventListener("click", async () => {
  showAlerts((await tell("/api/push/test", { endpoint: alerts.phone.endpoint })) || "Sent. It should arrive in a few seconds.");
});

// -------------------------------------------------------- photos and clips

let savedNames = "";
let savedItems = [];
let showAll = false;
const FEW = 6;

function showSaved(items) {
  const names = items.map((item) => item.name).join() + showAll;
  if (names === savedNames) return;
  savedNames = names;
  savedItems = items;
  $("saved-section").hidden = !items.length;
  $("saved-more").hidden = showAll || items.length <= FEW;
  setText("saved-more", `Show all ${items.length}`);
  $("saved").replaceChildren(...(showAll ? items : items.slice(0, FEW)).map((item) => {
    const isClip = item.kind === "clip";
    const button = make("button", { type: "button", className: isClip ? "clip" : "" });
    button.setAttribute("aria-label", `${isClip ? "Clip" : "Photo"} from ${dayAndTime(item.t)}`);
    if (isClip) button.append("Clip");
    else button.append(make("img", { src: `/api/saved/${item.name}`, alt: "", loading: "lazy" }));
    button.addEventListener("click", () => openViewer(item));
    return make("li", {}, button, make("time", { textContent: dayAndTime(item.t) }));
  }));
}
$("saved-more").addEventListener("click", () => { showAll = true; showSaved(savedItems); });

function openViewer(item) {
  const src = `/api/saved/${item.name}`;
  $("viewer-media").replaceChildren(item.kind === "clip"
    ? make("video", { src, controls: true, autoplay: true, playsInline: true })
    : make("img", { src, alt: "The room when something moved" }));
  setText("viewer-time", dayAndTime(item.t));
  $("viewer-download").href = src;
  $("viewer-download").download = item.name;
  $("viewer-delete").onclick = async () => {
    const error = await tell("/api/delete", { name: item.name });
    if (error) return setText("viewer-time", error);
    $("viewer").close();
    refresh();
  };
  $("viewer").showModal();
}
$("viewer-close").addEventListener("click", () => $("viewer").close());
$("viewer").addEventListener("close", () => $("viewer-media").replaceChildren());

// ----------------------------------------------------------- the PC's buttons

const modes = [...document.querySelectorAll("[data-mode]")];

let lidOn = false;

function showControls({ mode, charge, screensaver, locked, lid }) {
  setText("lock", locked ? "PC is locked" : "Lock this PC");
  $("lock").disabled = Boolean(locked);
  lidOn = Boolean(lid);
  $("lid-row").hidden = lid === null;
  $("lid").setAttribute("aria-checked", lidOn);
  setText("lid-note", lidOn ? "On. Your PC keeps running with the lid closed. The camera can't see with it closed."
    : "Off. On battery, closing the lid puts your PC to sleep and you lose this page.");
  for (const button of modes) button.setAttribute("aria-pressed", button.dataset.mode === mode);
  setText("charge", charge === "once" ? "Charging to 100% once" : "Charge to 100% once");
  $("charge").disabled = charge !== "on";
  setText("screensaver", screensaver ? "Screensaver is on" : "Start screensaver");
  $("screensaver").disabled = Boolean(screensaver);
}
async function press(action, value, note = "control-note") {
  const error = await tell("/api/control", { action, value });
  setText(note, error);
  await refresh();
}
for (const button of modes) button.addEventListener("click", () => press("mode", button.dataset.mode));
$("charge").addEventListener("click", () => press("charge"));
$("screensaver").addEventListener("click", () => press("screensaver"));
$("lock").addEventListener("click", () => press("lock", null, "away-note"));
$("lid").addEventListener("click", () => press("lid", !lidOn, "away-note"));

// -------------------------------------------------------------- power cuts

function showWeek({ since, cuts }) {
  const now = Date.now() / 1000;
  $("week").replaceChildren(...Array.from({ length: 7 }, (_, back) => {
    const day = new Date();
    day.setHours(0, 0, 0, 0);
    day.setDate(day.getDate() - back);
    const start = day / 1000;
    const next = new Date(day);
    next.setDate(next.getDate() + 1);
    const end = next / 1000;
    const place = (from, to) => `left:${(100 * (from - start)) / (end - start)}%;width:${(100 * (to - from)) / (end - start)}%`;
    const track = make("div", { className: "track" });
    const from = Math.max(start, since);
    const to = Math.min(end, now);
    const known = from < to;
    if (known) track.append(make("i", { className: "known", style: place(from, to) }));
    let total = 0;
    let unsure = false;
    const today = cuts.filter(([a, b]) => a < end && (b ?? now) > start);
    for (const [a, b, sure] of today) {
      const [f, t] = [Math.max(a, start), Math.min(b ?? now, end)];
      total += t - f;
      unsure ||= !sure;
      track.append(make("i", { className: "cut", style: place(f, t) }));
    }
    const words = !known ? "Not recorded" : !today.length ? "None"
      : `${today.length} ${today.length === 1 ? "cut" : "cuts"}, ${unsure ? "up to " : ""}${age(Math.max(60, total))}`;
    const name = back === 0 ? "Today" : day.toLocaleDateString([], { weekday: "short" });
    return make("li", { className: known ? "" : "unknown" }, make("span", { textContent: name }), track, make("em", { textContent: words }));
  }));
}

// ------------------------------------------------------------------ charts

const SVG = "http://www.w3.org/2000/svg";
const shape = (name, attributes, text) => {
  const node = document.createElementNS(SVG, name);
  for (const key in attributes) node.setAttribute(key, attributes[key]);
  if (text) node.textContent = text;
  return node;
};

function chart(plot, { column, low, high, limit, onPoint }) {
  let points = [];
  let picked = null;
  const height = 120;
  const foot = 18;

  function draw() {
    const width = plot.clientWidth;
    if (points.length < 2) {
      const wait = document.createElement("p");
      wait.textContent = "The chart starts after about 20 seconds.";
      plot.replaceChildren(wait);
      return;
    }
    const end = points.at(-1)[0];
    const start = Math.min(points[0][0], end - 300);
    const right = 34;
    const x = (t) => ((t - start) / (end - start)) * (width - right);
    const y = (v) => (height - foot) * (1 - (Math.min(high, Math.max(low, v)) - low) / (high - low));
    const svg = shape("svg", { viewBox: `0 0 ${width} ${height}`, "aria-hidden": "true" });
    for (const v of [low, (low + high) / 2, high]) {
      svg.append(shape("line", { class: "grid", x1: 0, x2: width - right, y1: y(v), y2: y(v) }));
      svg.append(shape("text", { x: width - right + 6, y: y(v) + 4 }, String(v)));
    }
    if (limit) svg.append(shape("line", { class: "limit", x1: 0, x2: width - right, y1: y(limit), y2: y(limit) }));
    let path = "";
    let before = null;
    for (const p of points) {
      if (p[column] == null) { before = null; continue; }
      path += `${before && p[0] - before < 45 ? "L" : "M"}${x(p[0]).toFixed(1)} ${y(p[column]).toFixed(1)}`;
      before = p[0];
    }
    svg.append(shape("path", { class: "line", d: path }));
    svg.append(shape("text", { x: 0, y: height - 2 }, clock(start)));
    svg.append(shape("text", { x: width - right, y: height - 2, "text-anchor": "end" }, clock(end)));
    const point = picked && points.find((p) => p[0] === picked);
    if (point && point[column] != null) {
      svg.append(shape("line", { class: "cross", x1: x(point[0]), x2: x(point[0]), y1: 0, y2: height - foot }));
      svg.append(shape("circle", { class: "dot", cx: x(point[0]), cy: y(point[column]), r: 5 }));
    }
    plot.replaceChildren(svg);
    plot.pick = (px) => {
      const t = start + (px / (width - right)) * (end - start);
      picked = points.reduce((a, b) => (Math.abs(b[0] - t) < Math.abs(a[0] - t) ? b : a))[0];
      draw();
      onPoint(points.find((p) => p[0] === picked));
    };
  }

  const point = (event) => plot.pick?.(event.clientX - plot.getBoundingClientRect().left);
  const clear = () => { picked = null; draw(); onPoint(null); };
  plot.addEventListener("pointerdown", point);
  plot.addEventListener("pointermove", point);
  plot.addEventListener("pointerleave", clear);
  plot.addEventListener("pointercancel", clear);
  new ResizeObserver(draw).observe(plot);
  return (next) => { points = next; draw(); };
}

let picked = { temp: null, cpu: null };
let latest = null;
const drawTemp = chart($("temp-plot"), { column: 1, low: 30, high: 100, limit: HOT, onPoint: (p) => { picked.temp = p; show(); } });
const drawCpu = chart($("cpu-plot"), { column: 2, low: 0, high: 100, onPoint: (p) => { picked.cpu = p; show(); } });

async function history() {
  const points = await toSignIn(await fetch("/api/history")).json();
  drawTemp(points);
  drawCpu(points);
  $("rows").replaceChildren(...points.filter((_, i) => i % 30 === 0).reverse().map(([t, temp, cpu]) => {
    const row = document.createElement("tr");
    for (const value of [clock(t), temp == null ? "–" : `${temp}°`, `${cpu}%`]) {
      row.append(Object.assign(document.createElement("td"), { textContent: value }));
    }
    return row;
  }));
}

// ---------------------------------------------------------------- readings

const GB = 2 ** 30;
const gb = (n) => (n / GB >= 100 ? Math.round(n / GB) : (n / GB).toFixed(1));
const speed = (n) => (n >= 1e6 ? `${(n / 1e6).toFixed(1)} MB/s` : `${Math.round(n / 1e3)} KB/s`);
const ICONS = { power_off: "✕", power_on: "✓", hot: "▲", cool: "▼", low: "▲", moved: "●", lid: "●", lockout: "▲", blind: "▲" };
const dayAndTime = (t) => {
  const at = new Date(t * 1000);
  const day = at.toDateString() === new Date().toDateString() ? "" : `${at.toLocaleDateString([], { day: "numeric", month: "short" })} `;
  return day + clock(t);
};

function age(seconds) {
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  return hours < 48 ? `${hours} h ${minutes % 60} min` : `${Math.floor(hours / 24)} days`;
}

function showPower({ power, uptime }) {
  $("power").classList.toggle("off", power.on === false);
  const battery = power.battery == null ? "" : `Battery ${power.battery}%${power.state === "Charging" ? " and charging" : ""}. `;
  if (power.on === false) {
    setText("power-title", `Electricity is off since ${clock(power.since)}`);
    setText("power-detail", `${battery}Your PC is running on it now.`);
  } else {
    setText("power-title", power.on ? "Electricity is on" : "Your PC is on");
    setText("power-detail", `${battery}PC running for ${age(uptime)}.`);
  }
  document.title = power.on === false ? "Electricity is off" : "Room Watch";
}

// A car's dial: 0 at the lower left, 100 at the lower right, red from 90.
const REDLINE = 90;
function dial(box, reading) {
  const at = (value, r) => {
    const angle = ((135 + value * 2.7) * Math.PI) / 180;
    return [100 + r * Math.cos(angle), 100 + r * Math.sin(angle)].map((n) => n.toFixed(1));
  };
  const add = (tag, properties, text = "") => {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [name, value] of Object.entries(properties)) node.setAttribute(name, value);
    node.textContent = text;
    face.append(node);
    return node;
  };
  const face = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  face.setAttribute("viewBox", "0 0 200 176");
  face.setAttribute("aria-hidden", "true");
  add("path", { class: "rim", d: `M${at(0, 94)}A94 94 0 1 1 ${at(REDLINE, 94)}` });
  add("path", { class: "rim red", d: `M${at(REDLINE, 94)}A94 94 0 0 1 ${at(100, 94)}` });
  for (let value = 0; value <= 100; value += 5) {
    const big = value % 20 === 0;
    add("path", { class: `tick${big ? " big" : ""}${value >= REDLINE ? " red" : ""}`, d: `M${at(value, 89)}L${at(value, big ? 76 : 82)}` });
    if (big) {
      const [x, y] = at(value, 61);
      add("text", { x, y, dy: "0.35em" }, value);
    }
  }
  const needle = add("path", { class: "needle", d: "M97 114L99 24H101L103 114Z" });
  add("circle", { class: "hub", cx: 100, cy: 100, r: 9 });
  box.prepend(face);
  return (value) => {
    const percent = Math.min(100, Math.max(0, value));
    needle.style.transform = `rotate(${percent * 2.7 - 135}deg)`;
    setText(reading, `${Math.round(percent)}%`);
    box.classList.toggle("high", percent >= REDLINE);
  };
}
const turnCpu = dial($("cpu-dial"), "cpu");
const turnMemory = dial($("memory-dial"), "memory");

function show() {
  if (!latest) return;
  const { temp, cpu, ghz } = latest;
  const hot = !picked.temp && temp >= HOT;
  setText("temp", `${picked.temp ? picked.temp[1] ?? "–" : temp ?? "–"}°`);
  setText("temp-note", picked.temp ? `at ${clock(picked.temp[0])}` : hot ? "▲ At its limit, so it slows down to stay safe" : "");
  $("temp-note").classList.toggle("hot", hot);
  turnCpu(cpu);
  setText("cpu-speed", ghz ? `${ghz} GHz` : "");
  setText("cpu-note", picked.cpu ? `${picked.cpu[2]}% at ${clock(picked.cpu[0])}` : "Touch the line to see a time.");
}

function showRest({ memory, disk, fans, net, procs, events }) {
  turnMemory((100 * memory.used) / memory.total);
  setText("memory-note", `${gb(memory.used)} of ${gb(memory.total)} GB`);
  setText("disk", `${gb(disk.total - disk.used)} GB free`);
  $("disk-bar").style.width = `${(100 * disk.used) / disk.total}%`;
  const rpm = Math.max(0, ...fans);
  setText("fans", !fans.length ? "No reading" : rpm ? `${rpm.toLocaleString()} RPM` : "Off");
  setText("net", `${speed(net.down)} down\n${speed(net.up)} up`);
  $("procs").replaceChildren(...procs.map(({ name, cpu }) => {
    const row = document.createElement("li");
    const bar = Object.assign(document.createElement("div"), { className: "bar" });
    const fill = document.createElement("i");
    fill.style.width = `${Math.min(100, cpu)}%`;
    bar.append(fill);
    row.append(Object.assign(document.createElement("span"), { textContent: name }), bar,
      Object.assign(document.createElement("em"), { textContent: cpu < 1 ? "<1%" : `${Math.round(cpu)}%` }));
    return row;
  }));
  $("events").replaceChildren(...events.map(({ t, kind, text }) => {
    const row = Object.assign(document.createElement("li"), { className: `is-${kind}` });
    row.append(Object.assign(document.createElement("b"), { textContent: ICONS[kind] ?? "" }),
      Object.assign(document.createElement("span"), { textContent: text }),
      Object.assign(document.createElement("time"), { textContent: dayAndTime(t) }));
    return row;
  }));
  if (!events.length) $("events").append(Object.assign(document.createElement("li"), { textContent: "Power cuts and overheating will be listed here." }));
}

async function refresh() {
  const next = await toSignIn(await fetch("/api/stats", { signal: AbortSignal.timeout(8000) })).json();
  showGuard(next.guard);
  showRecorder(next.recorder);
  showControls(next.controls);
  showSaved(next.saved);
  if (!next.power) return;
  latest = next;
  showPower(next);
  show();
  showRest(next);
}

async function readings() {
  let count = 0;
  for (;;) {
    if (!document.hidden) {
      try {
        await refresh();
        if (count++ % 4 === 0) {
          await history();
          showWeek(await toSignIn(await fetch("/api/outages")).json());
        }
      } catch {
        $("power").classList.remove("off");
        setText("power-title", "Can't reach your PC");
        setText("power-detail", latest
          ? `Last heard from at ${clock(latest.t)}. The PC or its internet may be off.`
          : "The PC or its internet may be off.");
      }
    }
    await pause(clip.state !== "idle" || (guard.on && !guard.ready) ? 1000 : 3000);
  }
}

$("signout").addEventListener("click", async () => {
  await fetch("/api/signout", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
  location.replace("/");
});
showAlerts();
setUpAlerts();
readings();
