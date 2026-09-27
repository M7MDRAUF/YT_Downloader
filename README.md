# YT Downloader

A clean, dark-themed desktop GUI for downloading YouTube videos and playlists — powered by [yt-dlp](https://github.com/yt-dlp/yt-dlp).

[![CI](https://github.com/M7MDRAUF/YT_Downloader/actions/workflows/ci.yml/badge.svg)](https://github.com/M7MDRAUF/YT_Downloader/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11%2B-blue)
![License](https://img.shields.io/badge/License-MIT-green)
![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)

## Features

- **Multiple quality presets** — Best, 1080p, 720p, 480p, or Audio-only (MP3)
- **Playlist support** — Download full playlists or single videos
- **SponsorBlock integration** — Auto-remove sponsor segments, self-promos, and interaction reminders
- **Subtitles** — Download English and Arabic subtitles (SRT format)
- **Cookie-based auth** — Automatically reads cookies from your browser (Firefox, Chrome, Edge, etc.)
- **Download history** — Tracks your last 50 downloads with status
- **Persistent settings** — Remembers your last output folder and options
- **Progress tracking** — Real-time progress bar, speed, and ETA
- **Cancel support** — Stop any download mid-way cleanly
- **Always-current dependencies** — Every launch upgrades yt-dlp and everything it depends on (plus Pillow, if installed) before the app loads, so a YouTube change that breaks downloads is usually fixed by simply restarting

## Requirements

- Python 3.11+
- [ffmpeg](https://ffmpeg.org/download.html) — required for video/audio merging and MP3 conversion
- [yt-dlp](https://github.com/yt-dlp/yt-dlp) **with the `[default]` extra** — installs `yt-dlp-ejs`, the EJS challenge solver scripts required by modern YouTube extractors. Without it, downloads fail with *"No video formats found"*.

Optional:
- [Deno](https://deno.land/) — JavaScript runtime that runs the EJS solver scripts. Auto-detected on `PATH` (and the WinGet shim on Windows). If `deno` is missing, the app falls back to enabling `--remote-components ejs:github` so yt-dlp can still solve the challenges using GitHub-hosted scripts.

## Installation

```bash
git clone https://github.com/M7MDRAUF/YT_Downloader.git
cd YT_Downloader
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
```

### Development Setup

```bash
pip install -r requirements-dev.txt
```

### Quality Tools

```bash
ruff check .              # Lint
ruff format .             # Format
mypy config.py download.py gui.py launcher.py theme.py updater.py tests gui_tests  # Type check
pytest tests/             # Tests (offline, headless)
pytest tests/ --cov=.     # Tests with coverage
pytest gui_tests          # Real-window GUI tests (needs a display; run on their own)
bandit -r . --exclude ./.venv -c pyproject.toml  # Security scan
pip-audit                 # Dependency vulnerabilities
vulture                   # Dead code
```

## Usage

### GUI

```bash
python gui.py
```

#### Automatic updates on startup

Every time the GUI opens from its virtual environment, a small window checks
PyPI and upgrades **yt-dlp and its entire dependency tree** (`yt-dlp-ejs`,
`requests`, `urllib3`, `certifi`, `websockets`, `brotli`, `mutagen`,
`pycryptodomex`, ...) plus **Pillow** if you installed it. The main window then
opens and its status line says what changed, for example *Updated yt-dlp
2026.8.19, certifi 2026.7.22 and 2 more*.

- **It runs before yt-dlp is loaded.** Windows cannot replace a loaded native
  extension, and upgrading a package that is already imported mixes old and new
  code in one process.
- **Your yt-dlp channel is kept.** On a nightly build (`2026.9.16.232951.dev0`)
  you get the newest nightly, and you stay on nightly even when a stable
  release briefly outranks it. On a stable release you get the newest stable
  one. Only yt-dlp follows the nightly channel — every other package stays on
  stable releases.
- **Wheels only.** A release published without a wheel for your platform is
  skipped (you keep the version you have), so no package is ever built from
  source — which would run its build code — during an unattended update.
- **Skip** is available while the app checks for updates. The check gives up
  at the first failed connection, so being offline costs a few seconds and is
  reported as such. (An index that answers with an error page instead — a
  captive portal, a proxy refusing access — can still look like "up to
  date".) Once pip starts installing it cannot be skipped, because an
  interrupted install can leave a package half-removed.
- **A bad update is undone.** After installing, yt-dlp is imported in a fresh
  process. If that fails, or pip stops part-way, the previous versions are put
  back. An update that failed that self-test is not tried again on every
  start: it is held back until a newer release appears.
- The last run's pip output is written to `update.log` in the app's data
  directory (see [Configuration](#configuration)).

To start without updating, untick **Update yt-dlp & dependencies at startup**
under *Options* (saved immediately), start with `python gui.py --no-update`, or
set `YT_DOWNLOADER_NO_UPDATE=1`.

It only ever updates the app's own **virtual environment** (see
[Installation](#installation)). Started with a Python shared with other
programs — the system Python, a conda base environment — it leaves packages
alone and says so in the status line: eagerly upgrading `requests`, `urllib3`
and friends there could silently break other software. It also does nothing in
a packaged (frozen) build or when yt-dlp was installed from source (git or a
local path).

### CLI

```bash
python download.py "https://youtu.be/VIDEO_ID"
```

Fully scriptable — it prompts only for values you omit, and only when attached
to a terminal, so piped and non-interactive use works:

```bash
python download.py "https://youtu.be/VIDEO_ID" -o ~/Videos -f 1080p --subtitles
```

| Flag | Description |
|------|-------------|
| `-o`, `--output-dir` | Save folder (default: `./downloads`) |
| `-f`, `--format` | `best`, `1080p`, `720p`, `480p`, `audio` (default: `best`) |
| `--subtitles` | Download EN/AR subtitles |
| `--sponsorblock` | Strip sponsor segments |
| `--playlist` | Download the whole playlist |
| `--prefer-direct` | Prefer direct HTTP formats over segmented transports |

Exit codes: `0` success, `1` error, `130` cancelled with Ctrl-C.

### Installed commands

```bash
pip install .
```

This provides `yt-downloader` (CLI) and `yt-downloader-gui` (GUI). The GUI
command starts through the launcher, so it updates the dependencies too.

### Windows app (no Python needed)

A portable Windows build: extract the zip into a folder of your own (see
[SECURITY.md](SECURITY.md#the-windows-app)) and double-click
**`YT Downloader.exe`**. The folder carries its own Python, so nothing else
needs installing — except [ffmpeg](https://ffmpeg.org/download.html), as for
every install (`winget install Gyan.FFmpeg`).

- **First start:** a small window sets up the app's own Python environment in
  `%LOCALAPPDATA%\YT_Downloader\venv` from the wheels shipped in the folder
  (about 10 seconds, nothing downloaded). The app then opens and checks for
  updates, as on every start.
- **Every start** checks for updates exactly like the Python version (see
  [Automatic updates on startup](#automatic-updates-on-startup)), so the app
  keeps working when YouTube changes. `YT Downloader.exe --no-update` and the
  Options checkbox work here too.
- **Moved the folder, or unpacked a build with a newer Python?** The next start
  notices and sets the environment up again.
- **Something broke?** If the app says a dependency failed to load, or that an
  update broke yt-dlp, start it again: it rebuilds its environment from the
  wheels in its folder. Deleting `%LOCALAPPDATA%\YT_Downloader\venv` does the
  same by hand. The logs are in `%APPDATA%\YT_Downloader`: `setup.log` (the
  first start), `bootstrap.log` (what the app's Python printed while starting),
  `update.log` and `gui.log` (what the app printed while it ran).
- **Pin `YT Downloader.exe`** (or a shortcut to it) to the taskbar, not the
  running window: that window belongs to the app's `pythonw.exe`, so pinning it
  would pin Python.
- **Uninstall:** delete the folder and `%LOCALAPPDATA%\YT_Downloader`; settings
  and history live in `%APPDATA%\YT_Downloader`.
- The executable is not code-signed: SmartScreen may ask first (**More info →
  Run anyway**), and Windows 11 with Smart App Control on blocks it outright.

Why not a single frozen `.exe` (PyInstaller and the like)? Those embed yt-dlp
inside the executable, where nothing can update it — and YouTube breaks old
yt-dlp versions within weeks. Here the executable is a ~50 KB native launcher;
everything that goes stale lives in an environment the updater can refresh.

To build it (Windows, run from the project's venv):

```bash
python windows/build_exe.py
```

That writes `dist/YT Downloader/` and `dist/YT-Downloader-<version>-windows-x64.zip`
(`-arm64` when built with an ARM64 Python). It copies the CPython the command
runs on (trimmed to what the app uses, then started once to check the copy),
downloads the wheels, and compiles the launcher, which needs MinGW-w64 `gcc`
and `windres` on PATH (`winget install BrechtSanders.WinLibs.POSIX.UCRT`).
`--channel stable|nightly` picks the yt-dlp channel to ship; the default
follows the venv doing the build.

## Project Structure

```
YT_Downloader/
├── gui.py              # tkinter GUI — main application window
├── launcher.py         # GUI start-up: instance lock, update splash, hand-over to gui.py
├── updater.py          # Upgrades yt-dlp's dependency tree before it is imported
├── theme.py            # Colours and fonts shared by the GUI and the splash
├── download.py         # yt-dlp wrapper, URL validation, CLI entry point
├── config.py           # Persistent JSON config (saves output dir, format, etc.)
├── tests/              # Pytest test suite (offline, headless)
│   ├── conftest.py     # Shared fixtures; keeps the suite offline and hermetic
│   ├── helpers.py      # FakeYDL and FakePip test doubles
│   ├── test_config.py
│   ├── test_download.py
│   ├── test_gui.py
│   ├── test_launcher.py
│   ├── test_bootstrap.py
│   ├── test_build_exe.py
│   ├── test_theme.py
│   └── test_updater.py
├── gui_tests/          # Real-window GUI tests (need a display; run separately)
├── windows/            # The Windows app: build_exe.py, bootstrap.py (first start),
│                       # launcher.c (the .exe), make_icon.py
├── assets/icon.ico     # App icon (generated by windows/make_icon.py)
├── .github/
│   ├── workflows/ci.yml    # Lint, types, tests, coverage, GUI tests, packaging
│   ├── dependabot.yml
│   └── copilot-instructions.md
├── pyproject.toml      # Project metadata + tool configs (ruff, mypy, pytest, etc.)
├── requirements.txt    # Core runtime dependencies
├── requirements-dev.txt# Dev/QA tool dependencies
├── .pre-commit-config.yaml
├── .gitignore
├── CHANGELOG.md
├── CONTRIBUTING.md
├── SECURITY.md
├── LICENSE
└── README.md
```

## Configuration

Settings are auto-saved to `.yt_config.json` under the app's platform-specific data directory on each download. On Windows this is typically `%APPDATA%\YT_Downloader`. The following options are persisted:

| Key           | Default                        | Description                        |
|---------------|--------------------------------|------------------------------------|
| `output_dir`  | `~/Downloads/YouTube`          | Where files are saved              |
| `format`      | `best`                         | Quality preset                     |
| `subtitles`   | `false`                        | Download subtitles                 |
| `sponsorblock`| `false`                        | Remove sponsor segments            |
| `playlist`    | `false`                        | Download full playlist             |
| `prefer_direct_formats` | `false`              | Prefer direct HTTP formats when available |
| `auto_update` | `true`                         | Upgrade yt-dlp and its dependencies when the GUI starts (saved as soon as the checkbox changes) |

Download history is kept separately in `.yt_history.json` in the same directory,
capped at the 50 most recent entries. Both files are migrated automatically from
the older location beside the source files, if one exists. The same directory
holds `update.log`, the pip output of the most recent startup update. What the
updater has to remember — the nightly channel, and any update held back after
failing its self-test — describes one environment's packages, so it lives in
that virtual environment: `yt-downloader-update-state.json`.

## Security notes

This app reads your browser cookie stores to authenticate downloads, installs
the newest yt-dlp and dependency releases from PyPI every time the GUI starts,
and — when the bundled `yt-dlp-ejs` solver is missing — lets yt-dlp fetch and
execute challenge-solving JavaScript from the network at download time. None of
this is unusual for a yt-dlp front end, but all of it is worth understanding.
See [SECURITY.md](SECURITY.md).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). All checks in
[the CI workflow](.github/workflows/ci.yml) must pass, and coverage must not
regress.

## License

[MIT](LICENSE)
