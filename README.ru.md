<p align="right"><a href="README.md">English</a> | <b>Русский</b></p>

<h3 align="center"><img src="assets/readme/logo.png" width="24" height="27" align="absmiddle" alt=""> Kotletka Coordinator 2.0</h3>

<img src="assets/readme/coordinator.svg" width="900" alt="Kotletka Coordinator 2.0 с шестью донглами: Pair all привязывает трекеры по одному, Unpair all отвязывает их, затем то же в тёмной теме">

Kotletka Coordinator 2.0 привязывает VIVE Trackers к SteamVR Dongles (Vive Dongle, Watchman Dongle), показывает их каналы и настраивает донглы с прошивкой [Kotletka Dongle 2.0](https://github.com/Kot-Kotletka/Kotletka-Dongle-2.0).

- **Быстрая привязка.** Pair и Unpair передаются донглу напрямую по USB HID, а не через `lighthouse_console` (как в [watchman-pairing-assistant](https://github.com/ugokutennp/watchman-pairing-assistant)). Поэтому донгл реагирует на нажатие сразу. Стоковые донглы тоже поддерживаются.
- **Каналы и RSSI.** Таблица показывает 7 радиоканалов каждого донгла. Для донглов с прошивкой [Kotletka Dongle 2.0](https://github.com/Kot-Kotletka/Kotletka-Dongle-2.0) под каждым каналом виден уровень сигнала трекера (RSSI).
- **USB.** Показывает USB-контроллер компьютера, к которому подключён донгл, а не отдельный порт или хаб.
- **Optimize.** Для каждого донгла с прошивкой [Kotletka Dongle 2.0](https://github.com/Kot-Kotletka/Kotletka-Dongle-2.0) подбирает ID, группу синхронизации и начальный канал так, чтобы соседние донглы не мешали друг другу. Настройки хранятся в донгле, поэтому повторно настраивать его и держать программу открытой не нужно.

## Скачать

`KotletkaCoordinator2.exe` в [Releases](../../releases/latest): один файл для Windows 10/11 x64.

## Сборка из исходников

Windows 10/11 x64, Visual Studio Build Tools (MSVC x64, Windows SDK), CPython 3.12.13.

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -r tools\requirements-release.txt
powershell -ExecutionPolicy Bypass -File tools\build_kotletka_coordinator_release.ps1
```

Скрипт сначала запускает тесты и собирает только из чистой рабочей копии git. Готовый файл появится в `build\KotletkaCoordinatorRelease\KotletkaCoordinator2.exe`.

## Благодарности

[Codex](https://openai.com/codex/) и [Claude Code](https://claude.com/claude-code) — за помощь в разработке Kotletka Coordinator 2.0 и [Kotletka Dongle 2.0](https://github.com/Kot-Kotletka/Kotletka-Dongle-2.0).
