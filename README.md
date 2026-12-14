# SpeakerDeck

Windows app to control your SOUNDBOKS speakers over Bluetooth.

> **Unofficial.** SpeakerDeck is a hobby project. It is not made by, endorsed by or affiliated
> with SOUNDBOKS. Use it at your own risk.

## Features

- Control several speakers at the same time, each with its own card
- Volume, sound profiles (Bass+, Outdoor, Indoor) and a custom 6-band EQ with saved presets
- TeamUp: create, edit and end teams, with one volume slider for the whole team
- Stereo role (left / right / mono)
- Device menu: turn off, disconnect, SKAA Pro mode, the speaker's own Bluetooth autoconnect
- Auto-connect to chosen speakers when SpeakerDeck starts
- Optional: let the Claude desktop app see and operate SpeakerDeck for help and diagnostics

## Supported speakers

| Model | Status |
|---|---|
| SOUNDBOKS Mix | Tested |
| SOUNDBOKS 4 (also with older firmware) | Tested |
| SOUNDBOKS Go, Rider, Gen. 3 | Not tested yet – testers welcome |

## Requirements

- Windows 10 or 11 with Bluetooth
- Python 3.10 or newer – <https://www.python.org/downloads/> (tick "Add python.exe to PATH")

## Install and run

```
python -m pip install -r requirements.txt
python speakerdeck.py
```

or double-click `start.bat`.

Switch Bluetooth off on your phone (or close the SOUNDBOKS app) first: a speaker can only be
controlled by one app at a time. Music from another device can keep playing.

## Claude integration (optional)

1. `python -m pip install mcp`
2. In SpeakerDeck: **Settings → Claude**, switch on *Allow Claude to control SpeakerDeck* and
   click *Add to Claude desktop app*.
3. Restart the Claude desktop app.

The connection is local only (127.0.0.1) and protected with a secret token. Raw speaker commands
are read-only; turning a speaker off needs explicit confirmation.

## Helping with other models

Do you own a SOUNDBOKS Go, Rider or Gen. 3 and a Windows PC? Please open an issue – I'd love your
help testing.

Made by Joey
