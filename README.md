<p align="right"><b>English</b> | <a href="README.ru.md">Русский</a></p>

<h3 align="center"><img src="assets/readme/logo.png" width="24" height="27" align="absmiddle" alt=""> Kotletka Coordinator 2.0</h3>

<img src="assets/readme/coordinator.svg" width="900" alt="Kotletka Coordinator 2.0 with six dongles: Pair all pairs the trackers one by one, Unpair all unpairs them, then the same in the dark theme">

Kotletka Coordinator 2.0 pairs VIVE Trackers with SteamVR Dongles (Vive Dongle, Watchman Dongle), shows their channels and sets up dongles running [Kotletka Dongle 2.0](https://github.com/Kot-Kotletka/Kotletka-Dongle-2.0) firmware.

- **Fast pairing.** Pair and Unpair are sent to the dongle directly over USB HID, not through `lighthouse_console` (as in [watchman-pairing-assistant](https://github.com/ugokutennp/watchman-pairing-assistant)). This is why the dongle responds to a click immediately. Stock dongles are supported too.
- **Channels and RSSI.** The table shows the 7 radio channels of every dongle. For dongles running [Kotletka Dongle 2.0](https://github.com/Kot-Kotletka/Kotletka-Dongle-2.0) firmware, the tracker's signal strength (RSSI) is shown on each channel.
- **USB.** Shows the computer's USB controller that the dongle is connected to, not an individual port or hub.
- **Optimize.** For every dongle running [Kotletka Dongle 2.0](https://github.com/Kot-Kotletka/Kotletka-Dongle-2.0) firmware, picks an ID, a sync group and a starting channel so that neighboring dongles do not interfere with each other. The settings are stored in the dongle, so there is no need to set it up again or keep the app open.

## Download

`KotletkaCoordinator2.exe` in [Releases](../../releases/latest): a single file for Windows 10/11 x64.

## Building from source

Windows 10/11 x64, Visual Studio Build Tools (MSVC x64, Windows SDK), CPython 3.12.13.

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -r tools\requirements-release.txt
powershell -ExecutionPolicy Bypass -File tools\build_kotletka_coordinator_release.ps1
```

The script runs the tests first and builds only from a clean git working tree. The finished file is `build\KotletkaCoordinatorRelease\KotletkaCoordinator2.exe`.

## Acknowledgements

[Codex](https://openai.com/codex/) and [Claude Code](https://claude.com/claude-code) — for help with developing Kotletka Coordinator 2.0 and [Kotletka Dongle 2.0](https://github.com/Kot-Kotletka/Kotletka-Dongle-2.0).
