# Room Watch

A private web page for checking on this PC and the room it's in. It turns a Linux
laptop into a room guard you can reach from your phone.

Made for [Omarchy](https://omarchy.org). The camera, sound, guard and readings use
ordinary Linux tools; the lock, screensaver and power mode buttons need Omarchy.
It's a hobby project, not a certified alarm: it can't warn you when the laptop has
no power or no internet.

<p align="center">
  <img src="docs/phone.png" width="360" alt="Room Watch on a phone: the camera behind a closed shutter, the guard switched on, the electricity status, and buttons to lock the PC and keep it running with the lid closed.">
  <img src="docs/phone-dials.png" width="360" alt="Further down the page: round dials for CPU and memory use, the last hour of CPU temperature and use, disk, fans and internet.">
</p>

![Room Watch on a computer, with the week's power cuts beside the camera](docs/desktop.png)

The numbers in these pictures are made up.

- **Room:** live camera, live sound, talk through the PC's speakers, photos, and
  clips with sound (up to 1 minute).
- **Guard:** watches the room, saves a photo and alerts you when something moves
  or the light changes. It learns the room for 30 seconds first, and it stays on
  after a restart. While it's on, it also alerts you when the laptop's lid is
  closed or opened, and it turns itself off when you unlock the PC (Omarchy).
- **PC:** electricity and power cuts, battery, CPU heat, CPU and memory dials, disk,
  fans, internet.
- **Away:** lock this PC, and lid mode (keeps running with the lid closed). There is
  no unlock button. Lid mode shows only with a script at the path in `controls.py`
  that takes `on` and `off` and runs `lid-awake.service`. The camera sits in the lid,
  so guard is blind with it closed.
- **Buttons:** power mode, charge to 100% once, start the screensaver.
- **Phone alerts:** power cuts, battery at 30% and 15%, overheating, movement,
  long heavy work ending, wrong passwords and new sign-ins.

## Privacy

- It listens on this PC only (`http://localhost:8737`). Reach it from outside
  through Tailscale. Never turn on Tailscale Funnel for it, never open a port.
- The camera and microphone run only while someone is watching, listening or
  recording, or while guard is on (camera only). The page lists each time.
- Clips and guard photos stay on this PC, in `~/.local/state/room-watch/saved`:
  the newest 100 photos and 20 clips.
- Alerts are encrypted on this PC, then delivered by the phone browser's
  notification service (Google's, for Chrome). If the internet is down they wait
  up to 6 hours.
- While you listen, the mic level drops to 30% so it doesn't distort, then goes
  back to what it was.

## Set it up

It needs Python 3, ffmpeg and PipeWire, and `python-cryptography` for phone alerts.

    git clone https://github.com/arkan-leki/room-watch ~/room-watch
    cp ~/room-watch/room-watch.service ~/.config/systemd/user/
    systemctl --user daemon-reload
    systemctl --user enable --now room-watch

Open `http://localhost:8737` and create a password right away.

To reach it from your phone, install [Tailscale](https://tailscale.com) on both,
turn on HTTPS certificates in Tailscale's DNS settings, then run:

    tailscale serve --bg 8737
    touch ~/.local/state/room-watch/https    # old http links move to https

Phone alerts and Talk need that https address. `room-watch-link.service` is
optional: it runs a separate Tailscale without admin rights, just for this page.

## Commands

    systemctl --user status room-watch          # is it running?
    systemctl --user disable --now room-watch room-watch-link   # turn it off
    systemctl --user enable --now room-watch room-watch-link    # turn it on

Forgot the password:

    python3 server.py reset-password && systemctl --user restart room-watch

The power mode during a power cut is Omarchy's own setting. To change it:

    omarchy powerprofiles set battery performance

That also changes the mode right away, so set `ac` again after it.

## Files

`server.py` web server, sign-in, camera, sound, readings. `guard.py` movement.
`away.py` lid and unlock while guard is on.
`recorder.py` clips and saved photos. `controls.py` talk and buttons.
`push.py` phone alerts. `web/` the page.

Tests: `python3 -m unittest tests/test_away.py`

## License

Copyright 2026 Arkan Leki. Free for any noncommercial use, under the
[PolyForm Noncommercial License 1.0.0](LICENSE.md). Selling it or using it in a
business needs my permission.
