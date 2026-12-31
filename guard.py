"""Guard mode: watches the room and tells phones when something moves.

ffmpeg shrinks each picture to 64x36 grey cells, which averages the camera's
noise away. Every cell learns its own usual brightness and flicker, so a
screensaver reflected in the TV doesn't count as movement.
"""

import array
import json
import sys
import threading
import time

WIDTH, HEIGHT, FPS = 64, 36, 4
CELLS = WIDTH * HEIGHT


class Guard:
    FILTER = f"fps={FPS},scale={WIDTH}:{HEIGHT}:flags=area,format=gray16le"
    SIZE = CELLS * 2

    SETTLE = 5 * FPS  # pictures to skip while the camera adjusts
    LEARN = 25 * FPS  # pictures to learn the room from
    LEAST = 3.0  # brightness steps of 256 a cell must change by, at least
    MOVING_CELLS = 14
    MOVING_FOR = 3  # pictures in a row
    LIGHT_SHARE = 0.45  # more of the picture than this is the light, not a person
    LIGHT_FOR = 3 * FPS
    CALM = 60  # seconds without movement before the next alert
    PHOTO_AT = (0, 2, 5)  # seconds into a movement
    PHOTO_EVERY = 30  # seconds after those

    def __init__(self, path, read_json, write_private, events, camera, saved):
        self.path = path
        self.write = write_private
        self.events = events
        self.camera = camera
        self.saved = saved
        self.lock = threading.Lock()
        self.on = False
        self.blind = False
        self.last_picture = 0.0
        self.moved_at = 0.0
        self._forget()
        camera.on_picture = self.see
        if read_json(path, {}).get("on"):
            self.set(True, quiet=True)

    def _forget(self):
        self.count = 0
        self.mean = [0.0] * CELLS
        self.flicker = [0.0] * CELLS
        self.limit = None
        self.moving = self.lit = 0
        self.started = None  # when the current movement began
        self.photos = 0

    def set(self, on, quiet=False):
        with self.lock:
            if on == self.on:
                return
            self.on = on
            self.blind = False
            self.last_picture = time.monotonic()
            self._forget()
            self.write(self.path, json.dumps({"on": on}))
        self.camera.keep_on("guard", on)
        if not quiet:
            self.events.add("guard", "Guard turned on" if on else "Guard turned off")

    def status(self):
        with self.lock:
            ready = self.count >= self.SETTLE + self.LEARN
            left = 0 if ready else (self.SETTLE + self.LEARN - self.count) // FPS + 1
            return {"on": self.on, "ready": ready, "left": left, "blind": self.blind}

    def check(self):
        """Every second: a guard that can't see must say so."""
        with self.lock:
            if not self.on:
                return
            silent = time.monotonic() - self.last_picture > 30
            changed, self.blind = silent != self.blind, silent
        if changed and silent:
            reason = self.camera.latest()[2] or "The camera stopped sending pictures."
            self.events.add("blind", "Guard can't see the room", ("Guard can't see the room", reason))
        elif changed:
            self.events.add("guard", "Guard can see the room again")

    def see(self, data, first):
        """Called for every tiny picture."""
        cells = array.array("H", data)
        if sys.byteorder == "big":
            cells.byteswap()
        with self.lock:
            if not self.on:
                return
            self.last_picture = time.monotonic()
            if first:
                self._forget()
            what = self._judge([value / 256 for value in cells])
        if what:
            self._act(*what)

    def _judge(self, now):
        self.count += 1
        learned = self.count - self.SETTLE
        if learned <= 0:
            return None
        mean, flicker = self.mean, self.flicker
        if learned <= self.LEARN:
            for i, value in enumerate(now):
                change = value - mean[i]
                mean[i] += change / learned
                if learned > 3:
                    flicker[i] += (abs(change) - flicker[i]) / (learned - 3)
            return None
        if self.limit is None or self.count % (2 * FPS) == 0:
            self.limit = self._limits()

        change = [value - usual for value, usual in zip(now, mean)]
        # Clouds and the camera's own adjustments move every cell together.
        shift = sorted(change)[CELLS // 2]
        moved = [abs(c - shift) > most for c, most in zip(change, self.limit)]
        share = sum(moved) / CELLS
        for i, c in enumerate(change):
            pace = 0.005 if moved[i] else 0.02
            mean[i] += c * pace
            flicker[i] += (abs(c - shift) - flicker[i]) * pace

        light = share > self.LIGHT_SHARE or abs(shift) > 8
        self.lit = self.lit + 1 if light else 0
        self.moving = self.moving + 1 if not light and self._biggest(moved) >= self.MOVING_CELLS else 0
        if self.lit >= self.LIGHT_FOR:
            self._forget()
            return "light", 0
        if self.moving < self.MOVING_FOR:
            return None
        return self._photo_due()

    def _limits(self):
        """A flickering cell makes its neighbours less trusted too."""
        f = self.flicker
        limits = []
        for i in range(CELLS):
            x = i % WIDTH
            near = max(f[i], f[i - 1] if x else 0, f[i + 1] if x < WIDTH - 1 else 0,
                       f[i - WIDTH] if i >= WIDTH else 0, f[i + WIDTH] if i < CELLS - WIDTH else 0)
            limits.append(max(self.LEAST, 6 * near))
        return limits

    @staticmethod
    def _biggest(moved):
        """Size of the largest group of touching cells, so scattered specks don't add up."""
        left = {i for i, m in enumerate(moved) if m}
        biggest = 0
        while left:
            todo = [left.pop()]
            size = 0
            while todo:
                i = todo.pop()
                size += 1
                x = i % WIDTH
                for near, inside in ((i - 1, x), (i + 1, x < WIDTH - 1), (i - WIDTH, True), (i + WIDTH, True)):
                    if inside and near in left:
                        left.discard(near)
                        todo.append(near)
            biggest = max(biggest, size)
        return biggest

    def _photo_due(self):
        now = time.monotonic()
        new = self.started is None or now - self.moved_at > self.CALM
        self.moved_at = now
        if new:
            self.started = now
            self.photos = 0
        extra = self.photos - len(self.PHOTO_AT)
        due = self.PHOTO_AT[self.photos] if extra < 0 else self.PHOTO_AT[-1] + (extra + 1) * self.PHOTO_EVERY
        if now - self.started < due:
            return None
        self.photos += 1
        return ("moved" if new else "still"), self.photos

    def _act(self, what, _count):
        jpeg = self.camera.latest()[0]
        if jpeg:
            self.saved.add("guard", "jpg", jpeg)
        at = time.strftime("%H:%M")
        if what == "moved":
            self.events.add("moved", "Something moved in the room",
                            ("Something moved in your room", f"At {at}. Open Room Watch to see the photo."))
        elif what == "light":
            self.events.add("moved", "The light in the room changed",
                            ("The light in your room changed", f"At {at}. Open Room Watch to see the photo."))
