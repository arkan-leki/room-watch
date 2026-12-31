"""Photos and clips kept on this PC, and the clip recorder."""

import os
import queue
import re
import secrets
import subprocess
import threading
import time


class Saved:
    NAME = re.compile(r"^(guard|clip)-(\d{8}-\d{6})-[0-9a-f]{4}\.(jpg|mp4)$")
    KEEP = {"guard": 100, "clip": 20}
    TYPES = {"jpg": "image/jpeg", "mp4": "video/mp4"}

    def __init__(self, folder):
        self.folder = folder

    def new_path(self, kind, extension):
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        return self.folder / f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}.{extension}"

    def add(self, kind, extension, data):
        fd = os.open(self.new_path(kind, extension), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as file:
            file.write(data)
        self.tidy(kind)

    def tidy(self, kind):
        """Keeps only the newest, so a busy room can't fill the disk."""
        for path in sorted(self.folder.glob(f"{kind}-*"))[:-self.KEEP[kind]]:
            path.unlink(missing_ok=True)

    def list(self):
        items = []
        for path in self.folder.glob("*") if self.folder.is_dir() else ():
            match = self.NAME.match(path.name)
            if match:
                at = int(time.mktime(time.strptime(match[2], "%Y%m%d-%H%M%S")))
                items.append({"name": path.name, "kind": match[1], "t": at, "size": path.stat().st_size})
        return sorted(items, key=lambda item: item["name"][len(item["kind"]):], reverse=True)

    def find(self, name):
        match = self.NAME.match(name)
        path = self.folder / name
        return (path, self.TYPES[match[3]]) if match and path.is_file() else (None, "")

    def delete(self, name):
        path, _ = self.find(name)
        if path:
            path.unlink(missing_ok=True)
        return bool(path)


class Recorder:
    """Records the camera and the room's sound, then makes one mp4."""

    LONGEST = 60
    FPS = 10

    def __init__(self, camera, microphone, saved, events, log):
        self.camera = camera
        self.microphone = microphone
        self.saved = saved
        self.events = events
        self.log = log
        self.lock = threading.Lock()
        self.state = "idle"  # idle, recording, saving
        self.note = ""
        self.began = 0.0
        self.stopping = threading.Event()

    def status(self):
        with self.lock:
            seconds = int(time.monotonic() - self.began) if self.state == "recording" and self.began else 0
            return {"state": self.state, "seconds": seconds, "note": self.note}

    def start(self):
        with self.lock:
            if self.state != "idle":
                return
            self.state = "recording"
            self.note = ""
            self.began = 0.0
            self.stopping.clear()
        threading.Thread(target=self._record, daemon=True).start()

    def stop(self):
        self.stopping.set()

    def _finish(self, note):
        with self.lock:
            self.state = "idle"
            self.note = note

    def _record(self):
        self.camera.keep_on("recorder", True)
        listener, sound_error = self.microphone.join()
        frames, sound = [], []
        try:
            give_up = time.monotonic() + 8
            first = self.camera.latest()[1]
            while not self.camera.latest()[0] or self.camera.latest()[1] == first:
                if time.monotonic() > give_up:
                    return self._finish(self.camera.latest()[2] or "The camera didn't start.")
                time.sleep(0.05)
            self._collect(listener)
            began = time.monotonic()
            with self.lock:
                self.began = began
            while not self.stopping.is_set() and len(frames) < self.LONGEST * self.FPS:
                frames.append(self.camera.latest()[0] or frames[-1])
                sound += self._collect(listener)
                wait = began + len(frames) / self.FPS - time.monotonic()
                if wait > 0:
                    self.stopping.wait(wait)
        finally:
            if listener:
                self.microphone.leave(listener)
            self.camera.keep_on("recorder", False)
        with self.lock:
            self.state = "saving"
        try:
            self._encode(frames, b"".join(sound))
            self.events.add("clip", f"Recorded {max(1, round(len(frames) / self.FPS))} seconds")
            self._finish(f"Saved without sound. {sound_error}" if sound_error else "")
        except (OSError, subprocess.SubprocessError) as error:
            self.log(f"recorder: {error!r}")
            self._finish("The recording couldn't be saved.")

    @staticmethod
    def _collect(listener):
        chunks = []
        while listener:
            try:
                chunk = listener.get_nowait()
            except queue.Empty:
                break
            if chunk is None:
                break
            chunks.append(chunk)
        return chunks

    def _encode(self, frames, sound):
        path = self.saved.new_path("clip", "mp4")
        audio = path.with_suffix(".sound")
        part = path.with_suffix(".part")
        try:
            audio.write_bytes(sound)
            command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                       "-f", "image2pipe", "-framerate", str(self.FPS), "-c:v", "mjpeg", "-i", "pipe:0"]
            if sound:
                command += ["-f", "mulaw", "-ar", "16000", "-ac", "1", "-i", str(audio),
                            "-map", "0:v", "-map", "1:a", "-af", "volume=3,alimiter=limit=0.9",
                            "-c:a", "aac", "-b:a", "64k"]
            command += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "25", "-pix_fmt", "yuv420p",
                        "-threads", "4", "-movflags", "+faststart", "-f", "mp4", str(part)]
            subprocess.run(command, input=b"".join(frames), check=True, timeout=120, capture_output=True)
            part.replace(path)
        finally:
            audio.unlink(missing_ok=True)
            part.unlink(missing_ok=True)
        self.saved.tidy("clip")
