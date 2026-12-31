import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from away import Away


class FakeGuard:
    on = True

    def status(self):
        return {"on": self.on}

    def set(self, on, quiet=False):
        self.on = on


class FakeEvents(list):
    def add(self, kind, text, alert=None):
        self.append((kind, bool(alert)))


class AwayTest(unittest.TestCase):
    def setUp(self):
        self.guard, self.events = FakeGuard(), FakeEvents()
        self.closed, self.screen = False, ""
        self.away = Away(lambda *_: self.screen, self.guard, self.events, lambda: self.closed)

    def see(self, closed=False, locked=False, last="secure=true", raw=None):
        self.closed = closed
        self.screen = json.dumps({"locked": locked, "lastEvent": last}) if raw is None else raw
        self.away.check()

    def test_lid_alerts_once_per_change(self):
        for closed in (False, True, True, False):
            self.see(closed=closed)
        self.assertEqual(self.events, [("lid", True), ("lid", True)])

    def test_lid_already_closed_when_guard_starts(self):
        self.see(closed=True)
        self.assertEqual(self.events, [])

    def test_no_lid(self):
        self.see(closed=None)
        self.see(closed=None)
        self.assertEqual(self.events, [])

    def test_unlock_ends_guard(self):
        self.see(locked=True)
        self.see(last="unlocked")
        self.assertFalse(self.guard.on)
        self.assertEqual(self.events, [("guard", True)])

    def test_guard_on_while_unlocked_stays_on(self):
        self.see(last="unlocked")
        self.see(last="unlocked")
        self.assertTrue(self.guard.on)

    def test_lock_screen_failure_is_not_an_unlock(self):
        self.see(locked=True)
        for raw in ("", "nonsense", "[]", "null"):
            self.see(raw=raw)
        self.see(last="init")
        self.assertTrue(self.guard.on)

    def test_nothing_happens_while_guard_is_off(self):
        self.guard.on = False
        self.see(locked=True)
        self.see(closed=True, last="unlocked")
        self.assertEqual(self.events, [])

    def test_an_unlock_before_guard_does_not_count(self):
        self.see(locked=True)
        self.guard.on = False
        self.see(last="unlocked")
        self.guard.on = True
        self.see(last="unlocked")
        self.assertTrue(self.guard.on)


if __name__ == "__main__":
    unittest.main()
