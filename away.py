"""While guard is on: tells phones when the lid moves, and ends guard when the
owner unlocks the PC."""

import json
from pathlib import Path


def lid_closed():
    """True or False, or None on a PC without a lid."""
    for path in Path("/proc/acpi/button/lid").glob("*/state"):
        try:
            return "closed" in path.read_text()
        except OSError:
            pass
    return None


class Away:
    def __init__(self, run, guard, events, lid=lid_closed):
        self.run = run
        self.guard = guard
        self.events = events
        self.lid = lid
        self.closed = None  # None until guard has looked once
        self.locked = False

    def check(self):
        """Every second. Only changes that happen while guard is on count."""
        if not self.guard.status()["on"]:
            self.closed, self.locked = None, False
            return
        self._check_lid()
        self._check_lock()

    def _check_lid(self):
        before, self.closed = self.closed, self.lid()
        if before is None or self.closed is None or before == self.closed:
            return
        if self.closed:
            self.events.add("lid", "The laptop lid was closed",
                            ("Your laptop was closed", "The lid was closed, so guard can't see the room."))
        else:
            self.events.add("lid", "The laptop lid was opened",
                            ("Your laptop was opened", "Somebody opened the lid while guard was on."))

    def _check_lock(self):
        try:
            screen = json.loads(self.run("omarchy-shell", "lock", "status"))
            locked, last = screen["locked"], screen["lastEvent"]
        except (ValueError, KeyError, TypeError):
            return  # no answer is not an unlock
        if locked:
            self.locked = True
        elif self.locked and last == "unlocked":
            # A lock screen that crashed or restarted isn't "unlocked" either.
            self.locked = False
            self.guard.set(False, quiet=True)
            self.events.add("guard", "Guard turned off, the PC was unlocked",
                            ("Your PC was unlocked", "Guard is off now. If this wasn't you, open Room Watch."))
