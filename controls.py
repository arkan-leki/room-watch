"""The few things a phone may do to this PC: speak, and press fixed buttons."""

import subprocess
import threading
import time
from pathlib import Path

# The bar's Lid Awake button; sharing its script keeps the two in step.
LID = Path.home() / ".config/omarchy/plugins/arkan.lid-awake/lid-awake.sh"


class Speaker:
    """Plays a voice message from the phone through this PC's speakers."""

    FORMATS = {"audio/webm": "matroska", "audio/ogg": "ogg", "audio/mp4": "mov"}

    def __init__(self, folder, run, events, log, longest):
        self.path = folder / "voice.tmp"
        self.ready = folder / "voice.wav"
        self.run = run
        self.events = events
        self.log = log
        self.longest = longest
        self.lock = threading.Lock()

    def play(self, data, kind):
        """Waits until it has been heard. Returns an error, or an empty string."""
        form = self.FORMATS.get(kind.split(";")[0].strip().lower())
        if not form or not data:
            return "The phone sent sound this PC can't play."
        if "yes" in self.run("pactl", "get-sink-mute", "@DEFAULT_SINK@"):
            return "The PC's speakers are muted."
        if not self.lock.acquire(blocking=False):
            return "The last message is still playing."
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.path.write_bytes(data)
            done = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                 "-protocol_whitelist", "file", "-f", form, "-i", str(self.path),
                 "-t", str(self.longest), "-vn",
                 # Even out the voice, and wait half a second for the speakers to wake.
                 "-af", "highpass=f=90,loudnorm=I=-14:TP=-1.5,adelay=500:all=1,apad=pad_dur=0.3",
                 "-ar", "48000", "-y", "-f", "wav", str(self.ready)],
                capture_output=True, timeout=30)
            # ffmpeg can play sound too, but it stops before the end has been heard.
            if not done.returncode:
                done = subprocess.run(["paplay", "--client-name=Room Watch", str(self.ready)],
                                      capture_output=True, timeout=self.longest + 20)
            if done.returncode:
                self.log(f"speaker: {done.stderr[-300:].decode(errors='replace')}")
                return "The PC couldn't play that message."
            self.events.add("talk", "Your voice played in the room")
            return ""
        except (OSError, subprocess.TimeoutExpired) as error:
            self.log(f"speaker: {error!r}")
            return "The PC couldn't play that message."
        finally:
            self.path.unlink(missing_ok=True)
            self.ready.unlink(missing_ok=True)
            self.lock.release()


class Controls:
    MODES = ("power-saver", "balanced", "performance")
    FRESH = 8  # seconds to reuse a reading

    def __init__(self, run, events, on_battery):
        self.run = run
        self.events = events
        self.on_battery = on_battery
        self.lock = threading.Lock()
        self.read_at = 0.0
        self.seen = {}

    def status(self):
        with self.lock:
            if time.monotonic() - self.read_at > self.FRESH:
                mode = self.run("busctl", "get-property", "org.freedesktop.UPower.PowerProfiles",
                                "/org/freedesktop/UPower/PowerProfiles",
                                "org.freedesktop.UPower.PowerProfiles", "ActiveProfile")
                self.seen = {
                    "mode": mode.strip().removeprefix("s ").strip('"') or None,
                    "charge": self.run("omarchy-battery-limit", "status").strip() or None,
                    "screensaver": bool(self.run("pgrep", "-f", "^/usr/lib/omarchy-screensaver/")),
                    "locked": self._locked(),
                    "lid": self._lid(),
                }
                self.read_at = time.monotonic()
            return dict(self.seen)

    def _locked(self):
        return self.run("omarchy-shell", "lock", "isLocked").strip() == "true"

    def _lid(self):
        """Whether the PC keeps running with the lid closed; None without the script."""
        if not LID.is_file():
            return None
        return self.run("systemctl", "--user", "is-active", "lid-awake.service").strip() == "active"

    def _lock_pc(self):
        """The lock command always says it worked, so ask the lock screen itself."""
        try:
            # Its own unit, for the desktop's environment, which this service lacks.
            subprocess.run(["systemd-run", "--user", "--collect", "--quiet", "omarchy-system-lock"],
                           capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass
        locked = False
        for _ in range(10):
            locked = self._locked()
            if locked:
                break
            time.sleep(0.4)
        with self.lock:
            self.read_at = 0.0
        if not locked:
            return "The PC did not lock. Try again."
        self.events.add("control", "PC locked")
        return ""

    def press(self, action, value):
        """Returns an error, or an empty string."""
        if action == "lock":
            return self._lock_pc()
        if action == "mode" and value in self.MODES:
            # On battery the choice lasts for this power cut only.
            command = (["powerprofilesctl", "set", value] if self.on_battery()
                       else ["omarchy-powerprofiles-set", "ac", value])
            text = f"Power mode set to {value}"
        elif action == "charge":
            command, text = ["omarchy-battery-limit", "once"], "Charging to 100% this once"
        elif action == "screensaver":
            # Its own unit, so restarting Room Watch doesn't close it.
            command = ["systemd-run", "--user", "--collect", "--quiet",
                       "omarchy-launch-screensaver", "force"]
            text = "Screensaver started"
        elif action == "lid" and isinstance(value, bool) and LID.is_file():
            command = ["bash", str(LID), "on" if value else "off"]
            text = "Lid mode turned on" if value else "Lid mode turned off"
        else:
            return "This button isn't known."
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            done = None
        with self.lock:
            self.read_at = 0.0
        if done is None or done.returncode:
            return "The PC refused. Nothing changed."
        self.events.add("control", text)
        return ""
