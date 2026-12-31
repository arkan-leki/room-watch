#!/usr/bin/python3
"""Room Watch: see this PC's health, camera and room sound from a phone.

Listens on 127.0.0.1, so nothing outside this PC can reach it until something
private (Tailscale) forwards to it. The camera and the microphone run only
while somebody is watching, listening or recording, or while guard is on.

Standard library only, except phone alerts, which need python-cryptography.
"""

import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from away import Away
from controls import Controls, Speaker
from guard import Guard
from push import Push
from recorder import Recorder, Saved

PORT = int(os.environ.get("ROOM_WATCH_PORT", "8737"))
WEB = Path(__file__).resolve().parent / "web"
STATE = Path(
    os.environ.get("ROOM_WATCH_STATE")
    or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "room-watch"
)
CAMERA_DEVICE = os.environ.get("ROOM_WATCH_CAMERA", "/dev/video0")
MIC_LEVEL = 30  # percent; the built-in mic distorts above this
SECURE = STATE / "https"  # exists once the https address works

# A page on another site can point its own name at 127.0.0.1, so only answer
# to names that are really this app's.
HOSTS = re.compile(r"^(localhost|127\.0\.0\.1|[a-z0-9-]+\.[a-z0-9-]+\.ts\.net)(:\d+)?$", re.I)

HOT = 95
COOL = 80
LOW_BATTERY = (30, 15)

BUSY = 50  # percent of the whole CPU that counts as heavy work
BUSY_FOR = 180  # seconds before it counts as a job worth telling about
QUIET_FOR = 60  # seconds of calm that end it

TALK_LIMIT = 3_000_000  # bytes; a minute of speech is about 500 KB
TALK_SECONDS = 60


def log(message):
    print(message, flush=True)


def write_private(path, text):
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(text)
    tmp.replace(path)


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def read_text(path, default=""):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return default


def read_int(path, default=None):
    try:
        return int(read_text(path))
    except ValueError:
        return default


def run(*args, timeout=4):
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return done.stdout if done.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def notify(title, body):
    run("notify-send", "--app-name=Room Watch", title, body)


# ------------------------------------------------------------------ events


class Events:
    """What happened while nobody was looking, kept across restarts."""

    def __init__(self, push):
        self.push = push
        self.path = STATE / "events.json"
        self.lock = threading.Lock()
        self.items = deque(read_json(self.path, []), maxlen=200)

    def add(self, kind, text, alert=None):
        """`alert` is the (title, body) to send to phones, for things that matter."""
        with self.lock:
            self.items.append({"t": int(time.time()), "kind": kind, "text": text})
            write_private(self.path, json.dumps(list(self.items)))
        if alert:
            self.push.send(*alert, tag=kind)

    def recent(self, count=40):
        with self.lock:
            return list(self.items)[-count:][::-1]


class Outages:
    """Every power cut this PC lived through, as [start, end, sure]."""

    def __init__(self, events):
        self.path = STATE / "outages.json"
        self.lock = threading.Lock()
        saved = read_json(self.path, None) or self._from(events.recent(200)[::-1])
        self.since = saved["since"]
        self.cuts = saved["cuts"]
        self._save()

    @staticmethod
    def _from(events):
        """Starts the history from what the event list already knows."""
        cuts = []
        for event in events:
            if event["kind"] == "power_off":
                cuts.append([event["t"], None, True])
            elif event["kind"] == "power_on" and cuts and cuts[-1][1] is None:
                cuts[-1][1] = event["t"]
        return {"since": events[0]["t"] if events else int(time.time()), "cuts": cuts}

    def _save(self):
        self.cuts = self.cuts[-2000:]
        write_private(self.path, json.dumps({"since": self.since, "cuts": self.cuts}))

    def open(self):
        return bool(self.cuts) and self.cuts[-1][1] is None

    def start(self):
        with self.lock:
            if not self.open():
                self.cuts.append([int(time.time()), None, True])
            self._save()

    def end(self, sure=True):
        """`sure` is False when the PC was off for part of the cut."""
        with self.lock:
            if self.open():
                self.cuts[-1][1:] = [int(time.time()), sure]
            self._save()

    def recent(self, days=8):
        oldest = time.time() - days * 86400
        with self.lock:
            return {"since": self.since, "cuts": [c for c in self.cuts if (c[1] or time.time()) > oldest]}


# ------------------------------------------------------------------ sign-in


class Auth:
    MAX_AGE = 30 * 86400

    def __init__(self, events):
        self.events = events
        self.path = STATE / "auth.json"
        self.lock = threading.Lock()
        self.data = read_json(self.path, {"password": None, "sessions": {}})
        self.failures = 0
        self.locked_until = 0.0

    def has_password(self):
        return bool(self.data["password"])

    @staticmethod
    def _hash(password, salt):
        return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=2**26).hex()

    def _save(self):
        write_private(self.path, json.dumps(self.data))

    def _open_session(self):
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        live = {k: v for k, v in self.data["sessions"].items() if v > now}
        live[hashlib.sha256(token.encode()).hexdigest()] = now + self.MAX_AGE
        self.data["sessions"] = live
        self._save()
        return token

    def create(self, password):
        """First visit only. Returns (token, error)."""
        with self.lock:
            if self.has_password():
                return None, "A password already exists. Sign in with it."
            if len(password) < 10:
                return None, "Use at least 10 characters."
            salt = secrets.token_bytes(16)
            self.data["password"] = {"salt": salt.hex(), "hash": self._hash(password, salt)}
            return self._open_session(), None

    def sign_in(self, password):
        with self.lock:
            wait = self.locked_until - time.monotonic()
            if wait > 0:
                return None, f"Too many tries. Wait {int(wait) + 1} seconds."
            saved = self.data["password"]
            if not saved:
                return None, "No password has been created yet."
            if hmac.compare_digest(self._hash(password, bytes.fromhex(saved["salt"])), saved["hash"]):
                self.failures = 0
                return self._open_session(), None
            self.failures += 1
            if self.failures >= 5:
                self.locked_until = time.monotonic() + min(900, 30 * 2 ** (self.failures - 5))
                self.events.add("lockout", f"{self.failures} wrong passwords in a row",
                                ("Wrong passwords", f"Someone tried {self.failures} wrong passwords on Room Watch."))
            return None, "That password isn't right."

    def valid(self, token):
        if not token:
            return False
        key = hashlib.sha256(token.encode()).hexdigest()
        return self.data["sessions"].get(key, 0) > time.time()

    def sign_out_all(self):
        with self.lock:
            self.data["sessions"] = {}
            self._save()


# ------------------------------------------------------------------ camera


class Camera:
    MODES = {
        "saver": ("640x360", 8, 8),
        "sharp": ("1280x720", 12, 6),
    }
    IDLE = 8  # seconds without a request before the camera turns off

    def __init__(self, events):
        self.events = events
        self.cond = threading.Condition()
        self.proc = None
        self.mode = "saver"
        self.jpeg = b""
        self.seq = 0
        self.error = ""
        self.retry_at = 0.0
        self.last_request = 0.0
        self.viewing = False
        self.keepers = set()  # who needs the camera even when nobody is viewing
        self.on_picture = None  # guard's callback for tiny grey pictures

    def keep_on(self, who, needed):
        with self.cond:
            before = bool(self.keepers)
            (self.keepers.add if needed else self.keepers.discard)(who)
            if who == "guard" and self.proc and needed:
                self._stop()  # restart it with the tiny pictures too
            if self.keepers and self.proc is None:
                self._start()
            elif before and not self.keepers and not self.viewing:
                self._stop()
                self.jpeg = b""

    def latest(self):
        with self.cond:
            return self.jpeg, self.seq, self.error

    def next_frame(self, after, mode):
        """Wait for a frame newer than `after`. Returns (jpeg, seq, error)."""
        opened = False
        with self.cond:
            now = time.monotonic()
            self.last_request = now
            if not self.viewing:
                self.viewing = opened = True
                if self.proc is None:
                    self.jpeg = b""
            if mode != self.mode and "recorder" not in self.keepers:
                self.mode = mode
                self._stop()
            if self.proc is None and now >= self.retry_at:
                self._start()
            self.cond.wait_for(lambda: self.error or (self.jpeg and self.seq != after), 6)
            if self.error:
                result = (None, after, self.error)
            elif self.jpeg and self.seq != after:
                result = (self.jpeg, self.seq, "")
            else:
                result = (None, after, "")
        if opened:
            self.events.add("camera", "Camera opened")
            notify("Camera is on", "Someone signed in to Room Watch is viewing the camera.")
        return result

    def turn_off_if_idle(self):
        with self.cond:
            now = time.monotonic()
            if self.viewing and now - self.last_request > self.IDLE:
                self.viewing = False
                if not self.keepers:
                    self._stop()
                    self.jpeg = b""
            if self.keepers and self.proc is None and now >= self.retry_at:
                self._start()

    def close(self):
        with self.cond:
            self.keepers.clear()
            self._stop()

    def _start(self):
        size, fps, quality = self.MODES[self.mode]
        self.error = ""
        errors = tempfile.TemporaryFile()
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                   "-f", "v4l2", "-input_format", "mjpeg", "-video_size", size,
                   "-i", CAMERA_DEVICE,
                   "-map", "0:v", "-vf", f"fps={fps}", "-q:v", str(quality), "-threads", "1",
                   "-f", "mpjpeg", "pipe:1"]
        tiny_out = tiny_in = None
        if "guard" in self.keepers:
            tiny_out, tiny_in = os.pipe()
            command += ["-map", "0:v", "-vf", Guard.FILTER, "-f", "rawvideo", f"pipe:{tiny_in}"]
        try:
            self.proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors,
                                         pass_fds=[tiny_in] if tiny_in else ())
        except OSError:
            self.error = "ffmpeg isn't installed on the PC."
            self.retry_at = time.monotonic() + 10
            if tiny_out:
                os.close(tiny_out)
            return
        finally:
            if tiny_in:
                os.close(tiny_in)
        threading.Thread(target=self._read, args=(self.proc, errors), daemon=True).start()
        if tiny_out:
            threading.Thread(target=self._read_tiny, args=(tiny_out,), daemon=True).start()

    def _read_tiny(self, fd):
        first = True
        with os.fdopen(fd, "rb") as pictures:
            while len(data := pictures.read(Guard.SIZE)) == Guard.SIZE:
                if self.on_picture:
                    self.on_picture(data, first)
                first = False

    def _stop(self):
        proc, self.proc = self.proc, None
        if proc:
            proc.kill()
            proc.wait()

    def _read(self, proc, errors):
        out = proc.stdout
        while line := out.readline():
            if not line.lower().startswith(b"content-length:"):
                continue
            length = int(line.split(b":")[1])
            while out.readline().strip():
                pass
            data = out.read(length)
            if len(data) < length:
                break
            with self.cond:
                if self.proc is not proc:
                    return
                self.jpeg = data
                self.seq += 1
                self.cond.notify_all()
        proc.wait()
        errors.seek(0)
        reason = errors.read().decode(errors="replace")
        errors.close()
        with self.cond:
            if self.proc is not proc:
                return
            self.proc = None
            self.retry_at = time.monotonic() + 3
            if "busy" in reason:
                self.error = "Another app on the PC is using the camera."
            elif "No such" in reason:
                self.error = "The PC can't find its camera."
            else:
                self.error = "The camera stopped. Trying again."
            log(f"camera: {reason.strip()[-300:]}")
            self.cond.notify_all()


# -------------------------------------------------------------- microphone


class Microphone:
    CHUNK = 1600  # 100 ms of 16 kHz mu-law

    def __init__(self, events):
        self.events = events
        self.lock = threading.Lock()
        self.listeners = []
        self.proc = None
        self.restore_path = STATE / "mic-restore.json"
        self._restore_level()

    def join(self):
        """Returns (queue, error)."""
        with self.lock:
            if self.proc is None:
                source = run("pactl", "get-default-source").strip()
                if not source:
                    return None, "The PC can't find its microphone."
                if "yes" in run("pactl", "get-source-mute", source):
                    return None, "The microphone is muted on the PC."
                self._lower_level(source)
                self.proc = subprocess.Popen(
                    ["ffmpeg", "-hide_banner", "-loglevel", "quiet", "-nostdin",
                     "-f", "pulse", "-fragment_size", "3200", "-i", source,
                     "-af", "highpass=f=120", "-ac", "1", "-ar", "16000",
                     "-c:a", "pcm_mulaw", "-f", "mulaw", "-flush_packets", "1", "pipe:1"],
                    stdout=subprocess.PIPE)
                threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()
                first = True
            else:
                first = False
            listener = queue.Queue(maxsize=30)
            self.listeners.append(listener)
        if first:
            self.events.add("mic", "Microphone opened")
            notify("Microphone is on", "Someone signed in to Room Watch is listening.")
        return listener, ""

    def leave(self, listener):
        with self.lock:
            if listener in self.listeners:
                self.listeners.remove(listener)
            if not self.listeners:
                self._stop()

    def close(self):
        with self.lock:
            self._stop()

    def _stop(self):
        proc, self.proc = self.proc, None
        if proc:
            proc.kill()
            proc.wait()
            self._restore_level()

    def _read(self, proc):
        while data := proc.stdout.read(self.CHUNK):
            with self.lock:
                listeners = list(self.listeners) if self.proc is proc else []
            for listener in listeners:
                try:
                    listener.put_nowait(data)
                except queue.Full:
                    pass  # a slow phone misses a moment instead of falling behind
        with self.lock:
            if self.proc is proc:
                self._stop()
                for listener in self.listeners:
                    while not listener.empty():
                        listener.get_nowait()
                    listener.put_nowait(None)

    @staticmethod
    def _level(source):
        found = re.search(r"(\d+)%", run("pactl", "get-source-volume", source))
        return int(found[1]) if found else None

    def _lower_level(self, source):
        # A call in progress keeps the level it was set to.
        if run("pactl", "list", "short", "source-outputs").strip():
            return
        level = self._level(source)
        if level is not None and level > MIC_LEVEL:
            write_private(self.restore_path, json.dumps({"source": source, "level": level}))
            run("pactl", "set-source-volume", source, f"{MIC_LEVEL}%")

    def _restore_level(self):
        saved = read_json(self.restore_path, None)
        if not saved:
            return
        if self._level(saved["source"]) == MIC_LEVEL:
            run("pactl", "set-source-volume", saved["source"], f"{saved['level']}%")
        self.restore_path.unlink(missing_ok=True)


# ------------------------------------------------------------------- stats


def find_hwmon(name, sensor):
    for folder in sorted(Path("/sys/class/hwmon").glob("hwmon*")):
        if read_text(folder / "name") == name and (folder / sensor).exists():
            return folder / sensor
    return None


class Stats:
    EVERY = 2

    def __init__(self, events, outages):
        self.events = events
        self.outages = outages
        self.lock = threading.Lock()
        self.temp_path = find_hwmon("coretemp", "temp1_input") or find_hwmon("k10temp", "temp1_input")
        self.fan_paths = [p for p in (find_hwmon("dell_smm", f"fan{n}_input") for n in (1, 2)) if p]
        self.battery = next(iter(sorted(Path("/sys/class/power_supply").glob("BAT*"))), None)
        self.mains = next((p for p in sorted(Path("/sys/class/power_supply").iterdir())
                           if read_text(p / "type") == "Mains"), None)
        self.cores = os.cpu_count() or 1
        self.tick = os.sysconf("SC_CLK_TCK")
        self.now = {}
        self.history = deque(maxlen=360)  # one hour, every 10 seconds
        self.bucket = []
        self.bucket_at = time.time()
        self.last_cpu = self._cpu_times()
        self.last_net = (time.monotonic(), *self._net_bytes())
        self.procs = []
        self.last_procs = None
        self.last_viewed = 0.0
        self.power = None
        self.power_since = None
        self.hot_since = None
        self.hot_peak = 0
        self.hot_logged = False
        self.warned_at = 100
        self.busy_since = None
        self.busy_last = 0.0
        self.busy_names = {}

    @staticmethod
    def _cpu_times():
        parts = [int(n) for n in read_text("/proc/stat").splitlines()[0].split()[1:9]]
        return sum(parts), parts[3] + parts[4]

    @staticmethod
    def _net_bytes():
        down = up = 0
        for line in read_text("/proc/net/dev").splitlines()[2:]:
            name, _, rest = line.partition(":")
            if name.strip().startswith(("wl", "en", "eth")):
                fields = rest.split()
                down += int(fields[0])
                up += int(fields[8])
        return down, up

    @staticmethod
    def _memory():
        info = {}
        for line in read_text("/proc/meminfo").splitlines():
            key, _, value = line.partition(":")
            info[key] = int(value.split()[0]) * 1024
        return info

    @staticmethod
    def _name(pid, comm):
        """The program's name, or the script's for interpreters. Never other
        arguments, which can hold private things."""
        script = comm.startswith(("python", "node", "bash", "sh"))
        if not script and len(comm) < 15:
            return comm
        try:
            command, *args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except OSError:
            return comm
        if not script:  # the kernel cuts names at 15 letters
            full = os.path.basename(command.decode(errors="replace").split(" ")[0])
            return full[:40] if full.startswith(comm) else comm
        for arg in args:
            if arg in (b"-c", b"-m", b"-e"):
                break
            if arg and not arg.startswith(b"-"):
                return os.path.basename(arg.decode(errors="replace"))[:40] or comm
        return comm

    def _sample_procs(self):
        seen = {}
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            try:
                with open(f"/proc/{entry.name}/stat", encoding="utf-8", errors="replace") as file:
                    raw = file.read()
            except OSError:
                continue
            comm = raw[raw.index("(") + 1:raw.rindex(")")]
            fields = raw[raw.rindex(")") + 2:].split()
            seen[entry.name] = (comm, int(fields[11]) + int(fields[12]))
        now = time.monotonic()
        previous, self.last_procs = self.last_procs, (now, seen)
        if not previous or now - previous[0] > 15:
            return
        elapsed = (now - previous[0]) * self.tick * self.cores
        totals = {}
        for pid, (comm, used) in seen.items():
            before = previous[1].get(pid)
            share = (used - (before[1] if before else used)) / elapsed * 100
            if share >= 0.3:
                name = self._name(pid, comm)
                totals[name] = totals.get(name, 0) + share
        top = sorted(totals.items(), key=lambda item: -item[1])[:5]
        self.procs = [{"name": name, "cpu": round(share, 1)} for name, share in top]

    def sample(self, count):
        total, idle = self._cpu_times()
        spent = total - self.last_cpu[0]
        cpu = 100 * (1 - (idle - self.last_cpu[1]) / spent) if spent else 0
        self.last_cpu = (total, idle)

        at = time.monotonic()
        down, up = self._net_bytes()
        gap = max(0.1, at - self.last_net[0])
        net = {"down": max(0, int((down - self.last_net[1]) / gap)),
               "up": max(0, int((up - self.last_net[2]) / gap))}
        self.last_net = (at, down, up)

        raw_temp = read_int(self.temp_path) if self.temp_path else None
        temp = raw_temp // 1000 if raw_temp is not None else None
        mem = self._memory()
        disk = shutil.disk_usage("/")
        speeds = [read_int(p) for p in Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_cur_freq")]
        speeds = [s for s in speeds if s]
        mains = read_int(self.mains / "online") if self.mains else None
        level = read_int(self.battery / "capacity") if self.battery else None

        self._watch_power(mains, level)
        self._watch_heat(temp)
        if (at - self.last_viewed < 15 or self.busy_since) and count % 2 == 0:
            self._sample_procs()
        self._watch_work(cpu)

        now = {
            "t": int(time.time()),
            "power": {"on": None if mains is None else bool(mains), "since": self.power_since,
                      "battery": level,
                      "state": read_text(self.battery / "status") if self.battery else ""},
            "temp": temp,
            "cpu": round(cpu),
            "ghz": round(sum(speeds) / len(speeds) / 1e6, 1) if speeds else None,
            "fans": [read_int(p, 0) for p in self.fan_paths],
            "memory": {"used": mem["MemTotal"] - mem["MemAvailable"], "total": mem["MemTotal"]},
            "disk": {"used": disk.used, "total": disk.used + disk.free},
            "net": net,
            "uptime": int(float(read_text("/proc/uptime", "0").split()[0])),
            "procs": self.procs,
        }
        self.bucket.append((temp, cpu))
        with self.lock:
            self.now = now
            if time.time() - self.bucket_at >= 10:
                temps = [t for t, _ in self.bucket if t is not None]
                # The highest temperature, so a short spike still shows.
                self.history.append([now["t"], max(temps) if temps else None,
                                     round(sum(c for _, c in self.bucket) / len(self.bucket))])
                self.bucket = []
                self.bucket_at = time.time()

    def _watch_power(self, mains, level):
        if mains is None:
            return
        on = bool(mains)
        at = time.strftime("%H:%M")
        if self.power is None:
            self.power = on
            self.power_since = int(time.time())
            if on and self.outages.open():
                self.outages.end(sure=False)
            elif not on:
                self.outages.start()
                self.events.add("power_off", f"Electricity was already off, battery {level}%",
                                ("Electricity is off", f"It was already off at {at}. Battery {level}%."))
        elif on != self.power:
            before = self.power_since
            self.power = on
            self.power_since = int(time.time())
            if on:
                self.outages.end()
                minutes = max(1, round((self.power_since - before) / 60))
                self.events.add("power_on", f"Electricity came back after {minutes} min, battery {level}%",
                                ("Electricity is back", f"At {at}, after {minutes} min. Battery {level}%."))
            else:
                self.outages.start()
                self.warned_at = 100
                self.events.add("power_off", f"Electricity went off, battery {level}%",
                                ("Electricity is off", f"Since {at}. Your PC is on battery, {level}%."))
        if not on and level is not None:
            reached = [mark for mark in LOW_BATTERY if level <= mark < self.warned_at]
            if reached:
                self.warned_at = min(reached)
                self.events.add("low", f"Battery low, {level}%",
                                (f"Battery at {level}%", "The electricity is still off. Your PC sleeps at 10%."))

    def _watch_heat(self, temp):
        if temp is None:
            return
        if temp >= HOT:
            self.hot_since = self.hot_since or time.time()
            self.hot_peak = max(self.hot_peak, temp)
            if not self.hot_logged and time.time() - self.hot_since >= 30:
                self.hot_logged = True
                self.events.add("hot", f"CPU reached {self.hot_peak}°",
                                ("Your PC is very hot", f"CPU at {self.hot_peak}° for 30 seconds. {self._top()}"))
        elif temp < COOL and self.hot_since:
            if self.hot_logged:
                minutes = max(1, round((time.time() - self.hot_since) / 60))
                self.events.add("cool", f"CPU cooled to {temp}° after {minutes} min")
            self.hot_since = None
            self.hot_peak = 0
            self.hot_logged = False

    def _top(self):
        return f"Busiest program: {self.procs[0]['name']}." if self.procs else ""

    def _watch_work(self, cpu):
        """Tells when long heavy work, such as a video render, ends."""
        now = time.time()
        if cpu >= BUSY:
            self.busy_since = self.busy_since or now
            self.busy_last = now
        if not self.busy_since:
            return
        for proc in self.procs:
            self.busy_names[proc["name"]] = self.busy_names.get(proc["name"], 0) + proc["cpu"]
        lasted = self.busy_last - self.busy_since
        if now - self.busy_last < (QUIET_FOR if lasted >= BUSY_FOR else 20):
            return
        if lasted >= BUSY_FOR:
            name = max(self.busy_names, key=self.busy_names.get, default="Something")
            minutes = round(lasted / 60)
            self.events.add("work", f"Heavy work ended after {minutes} min, mostly {name}",
                            ("Heavy work ended", f"Mostly {name}, for {minutes} min."))
        self.busy_since = None
        self.busy_names = {}

    def snapshot(self):
        self.last_viewed = time.monotonic()
        with self.lock:
            return dict(self.now)

    def hour(self):
        with self.lock:
            return list(self.history)


# --------------------------------------------------------------------- web


STATIC = {
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/signin.js": ("signin.js", "text/javascript; charset=utf-8"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/icon.png": ("icon.png", "image/png"),
    "/badge.png": ("badge.png", "image/png"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "RoomWatch"
    sys_version = ""
    timeout = 40
    app = None

    def log_message(self, *_):
        pass

    # ---- replies

    def _head(self, status, kind, length=None, extra=()):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' blob: data:; style-src 'self' 'unsafe-inline'; "
                         "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()

    def _json(self, status, data, extra=()):
        body = json.dumps(data).encode()
        self._head(status, "application/json", len(body), extra)
        self.wfile.write(body)

    def _file(self, name, kind):
        body = (WEB / name).read_bytes()
        self._head(200, kind, len(body))
        self.wfile.write(body)

    def _saved(self, name):
        path, kind = self.app.saved.find(name)
        if not path:
            return self._json(404, {"error": "This one has been deleted."})
        body = path.read_bytes()
        # Phones ask for a video in parts.
        part = re.match(r"^bytes=(\d+)-(\d*)$", self.headers.get("Range", ""))
        if part and int(part[1]) < len(body):
            start = int(part[1])
            end = min(int(part[2] or len(body) - 1), len(body) - 1)
            self._head(206, kind, max(0, end - start + 1),
                       [("Accept-Ranges", "bytes"), ("Content-Range", f"bytes {start}-{end}/{len(body)}")])
            return self.wfile.write(body[start:end + 1])
        self._head(200, kind, len(body), [("Accept-Ranges", "bytes")])
        self.wfile.write(body)

    # ---- checks

    def _host_ok(self):
        return bool(HOSTS.match(self.headers.get("Host", "")))

    def _should_be_secure(self):
        """Old http links move to https once Tailscale offers it."""
        return (self.headers.get("X-Forwarded-Proto") != "https" and SECURE.exists()
                and ".ts.net" in self.headers.get("Host", ""))

    def _token(self):
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == "room_watch":
                return value
        return ""

    def _cookie(self, token, age):
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        return ("Set-Cookie", f"room_watch={token}; Path=/; Max-Age={age}; HttpOnly; SameSite=Strict{secure}")

    # ---- routes

    def do_GET(self):
        if not self._host_ok():
            self.close_connection = True
            return self._json(403, {"error": "Unknown address."})
        if self._should_be_secure():
            self.close_connection = True
            return self._head(302, "text/plain", 0,
                              [("Location", f"https://{self.headers['Host'].split(':')[0]}{self.path}")])
        url = urlsplit(self.path)
        if url.path in STATIC:
            return self._file(*STATIC[url.path])
        signed_in = self.app.auth.valid(self._token())
        if url.path == "/":
            return self._file("index.html" if signed_in else "signin.html", "text/html; charset=utf-8")
        if url.path == "/api/state":
            return self._json(200, {"created": self.app.auth.has_password(), "signedIn": signed_in})
        if not signed_in:
            return self._json(401, {"error": "Sign in first."})
        if url.path == "/api/stats":
            return self._json(200, {**self.app.stats.snapshot(), "events": self.app.events.recent(),
                                    "guard": self.app.guard.status(), "recorder": self.app.recorder.status(),
                                    "controls": self.app.controls.status(), "saved": self.app.saved.list()})
        if url.path == "/api/outages":
            return self._json(200, self.app.outages.recent())
        if url.path == "/api/push":
            return self._json(200, {"key": self.app.push.public_key()})
        if url.path.startswith("/api/saved/"):
            return self._saved(unquote(url.path.removeprefix("/api/saved/")))
        if url.path == "/api/history":
            return self._json(200, self.app.stats.hour())
        if url.path == "/api/frame":
            return self._frame(parse_qs(url.query))
        if url.path == "/api/sound":
            return self._sound()
        return self._json(404, {"error": "Not found."})

    def do_POST(self):
        origin = urlsplit(self.headers.get("Origin", "")).netloc
        length = int(self.headers.get("Content-Length") or 0)
        auth = self.app.auth
        talk = self.path == "/api/talk" and auth.valid(self._token())
        if (not self._host_ok() or origin != self.headers.get("Host")
                or not 0 <= length <= (TALK_LIMIT if talk else 4000)):
            self.close_connection = True
            return self._json(403, {"error": "Request refused."})
        raw = self.rfile.read(length)
        if talk:
            error = self.app.speaker.play(raw, self.headers.get("Content-Type", ""))
            return self._json(409 if error else 200, {"error": error} if error else {"ok": True})
        try:
            body = json.loads(raw or b"{}")
            password = str(body.get("password", ""))[:200]
        except (ValueError, AttributeError):
            return self._json(400, {"error": "Request not understood."})
        if self.path in ("/api/create", "/api/signin"):
            token, error = (auth.create if self.path == "/api/create" else auth.sign_in)(password)
            if error:
                return self._json(400, {"error": error})
            if self.path == "/api/create":
                self.app.events.add("signin", "Password created")
            else:
                self.app.events.add("signin", "New sign-in",
                                    ("New sign-in to Room Watch", "If it wasn't you, sign out on all devices."))
            return self._json(200, {"ok": True}, [self._cookie(token, auth.MAX_AGE)])
        if not auth.valid(self._token()):
            return self._json(401, {"error": "Sign in first."})
        if self.path == "/api/signout":
            auth.sign_out_all()
            self.app.push.remove_all()
            return self._json(200, {"ok": True}, [self._cookie("", 0)])
        error = self._do(self.path, body)
        if error is None:
            return self._json(404, {"error": "Not found."})
        return self._json(400 if error else 200, {"error": error} if error else {"ok": True})

    def _do(self, path, body):
        """Returns an error, an empty string, or None for an unknown path."""
        app = self.app
        if path == "/api/guard":
            app.guard.set(body.get("on") is True)
        elif path == "/api/record":
            (app.recorder.start if body.get("on") is True else app.recorder.stop)()
        elif path == "/api/control":
            return app.controls.press(body.get("action"), body.get("value"))
        elif path == "/api/delete":
            return "" if app.saved.delete(str(body.get("name", ""))) else "This one has already been deleted."
        elif path == "/api/push/add":
            return app.push.add(body.get("subscription"))
        elif path == "/api/push/remove":
            app.push.remove(str(body.get("endpoint", "")))
        elif path == "/api/push/test":
            app.push.send("Alerts work", "Room Watch will tell you here when something happens.",
                          tag="test", only=str(body.get("endpoint", "")))
        else:
            return None
        return ""

    def _frame(self, query):
        after = query.get("after", ["0"])[0]
        after = int(after) if after.isdigit() else 0
        mode = query.get("mode", ["saver"])[0]
        jpeg, seq, error = self.app.camera.next_frame(after, mode if mode in Camera.MODES else "saver")
        if error:
            return self._json(503, {"error": error})
        if not jpeg:
            return self._head(204, "image/jpeg", 0)
        self._head(200, "image/jpeg", len(jpeg), [("X-Frame", str(seq))])
        self.wfile.write(jpeg)

    def _sound(self):
        listener, error = self.app.microphone.join()
        if error:
            return self._json(503, {"error": error})
        self.close_connection = True
        token = self._token()
        try:
            self._head(200, "application/octet-stream", None, [("Transfer-Encoding", "chunked")])
            count = 0
            while True:
                data = listener.get(timeout=6)
                count += 1
                if data is None or (count % 50 == 0 and not self.app.auth.valid(token)):
                    break
                self.wfile.write(b"%x\r\n%b\r\n" % (len(data), data))
            self.wfile.write(b"0\r\n\r\n")
        except (OSError, queue.Empty):
            pass
        finally:
            self.app.microphone.leave(listener)

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ConnectionError, TimeoutError):
            self.close_connection = True


class App:
    def __init__(self):
        self.push = Push(STATE / "push.json", read_json, write_private, log)
        self.events = Events(self.push)
        self.outages = Outages(self.events)
        self.auth = Auth(self.events)
        self.camera = Camera(self.events)
        self.microphone = Microphone(self.events)
        self.stats = Stats(self.events, self.outages)
        self.saved = Saved(STATE / "saved")
        self.recorder = Recorder(self.camera, self.microphone, self.saved, self.events, log)
        self.guard = Guard(STATE / "guard.json", read_json, write_private, self.events, self.camera, self.saved)
        self.away = Away(run, self.guard, self.events)
        self.speaker = Speaker(STATE, run, self.events, log, TALK_SECONDS)
        self.controls = Controls(run, self.events, lambda: self.stats.power is False)
        self.stopping = threading.Event()

    def housekeeping(self):
        count = 0
        while not self.stopping.wait(1):
            count += 1
            try:
                self.camera.turn_off_if_idle()
                self.guard.check()
                self.away.check()
                if count % Stats.EVERY == 0:
                    self.stats.sample(count // Stats.EVERY)
            except Exception as error:  # one bad reading must not end the watch
                log(f"housekeeping: {error!r}")


def main():
    if sys.argv[1:] == ["reset-password"]:
        (STATE / "auth.json").unlink(missing_ok=True)
        print("Password removed. Restart Room Watch, then create a new one on the page.")
        return
    os.umask(0o077)
    app = App()
    Handler.app = app
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    server.daemon_threads = True
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
    threading.Thread(target=app.housekeeping, daemon=True).start()
    log(f"Room Watch on http://localhost:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.stopping.set()
        app.camera.close()
        app.microphone.close()


if __name__ == "__main__":
    main()
