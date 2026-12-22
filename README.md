# YT Downloader

A clean, dark-themed desktop GUI for downloading YouTube videos and playlists — powered by [yt-dlp](https://github.com/yt-dlp/yt-dlp).

[![CI](https://github.com/M7MDRAUF/YT_Downloader/actions/workflows/ci.yml/badge.svg)](https://github.com/M7MDRAUF/YT_Downloader/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11%2B-blue)
![License](https://img.shields.io/badge/License-MIT-green)
![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)

## Features

- **Quality presets** — Best Quality, Best MP4, 1080p, 720p, 480p, or Audio Only (MP3); see [Quality](#quality)
- **Whole playlists and channels** — However long they are. Only a YouTube Mix, which never ends, stops after 200 videos. A private or deleted video does not stop the rest
- **Live streams** — Recorded from the moment you start, until the stream ends or you stop it; see [Live streams](#live-streams)
- **A result for every video** — Saved, already there, unavailable or failed, and why. **Retry failed** runs only what failed
- **SponsorBlock** — Cuts sponsor segments, self-promotion and interaction reminders out of new downloads
- **Subtitles** — English and Arabic, regional ones such as `en-US` included. Where a video has none in a language, YouTube's automatic captions or its translation are taken
- **YouTube sign-in, if you want** — For videos that need one, the app can use the sign-in of your browser. Off by default; [read this first](SECURITY.md#it-can-use-your-browsers-youtube-sign-in-if-you-let-it)
- **Download history** — Your last 50 entries, which can be exported as CSV
- **Cancel** — At any moment. What is finished stays, and so does the recording of a live stream
- **Keeps yt-dlp current** — Every start of the window updates yt-dlp and what it depends on, so a YouTube change that breaks downloads is usually fixed by restarting the app

## Requirements

The [Windows app](#windows-app-no-python-needed) for ordinary (x64) PCs needs
nothing: Python, ffmpeg and Deno are in it. To run the app from source you need:

- **Python 3.11 or newer**, with tkinter. On Linux that is often a package of its own, such as `python3-tk`.
- **[ffmpeg](https://ffmpeg.org/download.html)** joins picture and sound, makes the MP3s and cuts out sponsor segments. Without it the app downloads nothing. Its companion `ffprobe` usually comes with it and is only needed for the sponsor segments.
- **[Deno](https://deno.com)** (2.3 or newer) runs YouTube's JavaScript, which yt-dlp needs to work out the addresses of a video. The app starts without it, but downloads may fail or be of low quality. Nothing else takes its place: the solver scripts that come with yt-dlp are JavaScript too.

| | ffmpeg | Deno |
|---|---|---|
| Windows | `winget install Gyan.FFmpeg` | `winget install DenoLand.Deno` |
| macOS (Homebrew) | `brew install ffmpeg` | `brew install deno` |
| Debian, Ubuntu | `sudo apt install ffmpeg` | `pip install deno` |

`pip install deno`, run in the app's virtual environment, also works on macOS
and on Windows (x64). The app then keeps Deno up to date together with yt-dlp.

If one of the two is missing, the window says so when it opens. Start the app
again after installing it.

Optional: [Pillow](https://pypi.org/project/pillow/) shows the thumbnail of a
video (`pip install Pillow`).

## Installation

Windows:

```powershell
git clone https://github.com/M7MDRAUF/YT_Downloader.git
cd YT_Downloader
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

If PowerShell refuses to run the activation script, use Command Prompt.

macOS and Linux:

```bash
git clone https://github.com/M7MDRAUF/YT_Downloader.git
cd YT_Downloader
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

This installs yt-dlp with two of its extras: `default` brings what it needs for
YouTube, such as the solver scripts (`yt-dlp-ejs`), and `pin` the exact versions
of these packages that the yt-dlp team tested.

### Quality tools

For working on the code, also run `pip install -r requirements-dev.txt`.
[CONTRIBUTING.md](https://github.com/M7MDRAUF/YT_Downloader/blob/main/CONTRIBUTING.md) has the details.

| Command | What it does |
|---|---|
| `ruff check .` | Lint |
| `ruff format .` | Format |
| `mypy config.py download.py engine.py gui.py launcher.py theme.py updater.py version.py windows tests gui_tests` | Type check |
| `pytest tests/` | Tests, without a display or the internet |
| `pytest tests/ --cov=.` | The same with coverage |
| `pytest gui_tests` | Tests with real windows; they need a display and a run of their own |
| `bandit -c pyproject.toml -r .` | Security scan |
| `vulture` | Dead code |
| `pip-audit` | Known vulnerabilities in the dependencies |

## Usage

### GUI

```bash
python gui.py
```

Paste one or more links and press Enter. If a link leads to a playlist, the app
asks before it downloads all of it, unless **Download Playlist** is ticked. For a
channel it always asks, because some have thousands of videos. A link to a video
that was opened from a playlist downloads only that video.

After a run, finished links leave the box. Those that failed stay, and **Retry
failed** runs them again; of a playlist, only the videos that failed.

| Key | What it does |
|---|---|
| Enter in the link box | Starts the download |
| Shift+Enter | Begins a new line |
| Tab, Shift+Tab | Go to the next or the previous field, out of the link box too |
| Enter on a button | Presses it |
| Enter on a history entry (or a double-click) | Opens its folder |

#### Quality

- **Best Quality** takes the highest resolution there is, as an MP4 if possible
  and otherwise as an MKV. YouTube often has nothing above 1080p that belongs
  in an MP4.
- **Best MP4** takes the best MP4 there is, even if another format has a higher
  resolution. It is for players that need one. A video that has no MP4 at all is
  saved as with Best Quality.
- **1080p, 720p and 480p** take that resolution or the next lower one, and a
  higher one only if there is no other. The shorter side counts, so an upright
  1080x1920 video is 1080p.
- **Audio Only** makes an MP3 with 192 kbit/s.
- **Prefer direct HTTP formats** only decides between formats with the same
  resolution, frame rate and language.

#### What the files are called

| | |
|---|---|
| Video | `Title [video id] 1080p.mp4`, or `.mkv` |
| Best MP4, if it is H.264 | `Title [video id] 1080p H264.mp4`, so that it can be beside the one of Best Quality |
| MP3 | `Title [video id].mp3` |
| Subtitles | The same name with the language, such as `Title [video id] 1080p.en.srt` |
| Recording of a live stream | `Title <date and time> [video id] 1080p live.mp4`; as an MP3, `Title <date and time> [video id] live.mp3` |

A video whose file is there already is not downloaded again, nor are sponsor
segments cut out of it: to have that done, delete the file first.

Versions before 1.1.0 used only `Title.mp4`. The app does not recognise those
files: it downloads such a video again, beside the old one.

#### Live streams

A link to a live stream is recorded from that moment on, until the stream ends
or you press **Cancel** (Ctrl+C for the command). Stopping keeps the recording,
and so does closing the window. An MP3 is made after that; if there is no time
for it, or it fails, the recording stays as it is.

- In a playlist or channel, a stream that is live right now is left out, and the
  app says so: it would have no end. Paste its own link to record it.
- A recording never replaces another one. If its name is taken, it gets a
  number: `1080p live (2)`.
- When a recording ends by itself, the app cannot tell whether the stream was
  over or the connection was lost, and says so. Look at the end of it.
- After a crash or a power cut, what was recorded is in a file whose name ends
  in `.part`. The app does not rename it. Take the `.part` off the name to play
  it; the player of Windows may refuse it.
- Sponsor segments are not cut out of a recording.

#### Automatic updates on startup

Every time the GUI opens from its virtual environment, a small window looks on
PyPI for a newer **yt-dlp** and installs it with everything it depends on
(`yt-dlp-ejs`, `requests`, `urllib3`, `certifi`, `websockets`, ...). **Pillow**
and **Deno** are updated too if you installed them with pip. The main window then
says what changed, for example *Updated yt-dlp 2026.12.12, certifi 2026.11.20,
requests 2.34.2 and 2 more*.

- **Tested versions.** The dependencies get the exact versions that the yt-dlp
  team tested that release with. If those cannot be had for your computer, the
  newest ones that yt-dlp allows are taken.
- **Your yt-dlp channel is kept.** On a nightly build you get the newest
  nightly, on a stable release the newest stable one. Everything else stays on
  stable releases.
- **Skip** works while the app looks for updates and while it downloads them.
  Only the installation cannot be skipped. It uses the files that were just
  downloaded and takes seconds. Without a connection, the check gives up after
  a few seconds and the app says so.
- **A bad update is undone.** After installing, the app tries the new yt-dlp in
  a separate process: with its own options, and with a small download from your
  computer to itself. If that fails, the previous versions come back, from
  copies on your computer or else from PyPI.
- **It is not tried again** either: such a release is held back until there is a
  newer one, or a new version of the app, which tries it once more. The other
  packages are still updated.
- **An interrupted installation is repaired.** If the power goes off half-way,
  the next start checks what is there and restores the previous versions.
- **Wheels only.** A release without a ready-made package for your computer is
  left out, so an update never builds anything from source.

The details of the last update are in `update.log` in the app's
[data folder](#configuration).

To start without updating, untick **Update yt-dlp & dependencies at startup**,
start with `python gui.py --no-update`, or set the environment variable
`YT_DOWNLOADER_NO_UPDATE=1`.

The app only updates its own **virtual environment**. Started with a Python that
other programs use too, it leaves the packages alone and says so. The same goes
for a yt-dlp that was installed from source.

#### New versions of the app itself

These are not installed, only mentioned. While automatic updates are switched
on, the app asks GitHub at most once a day for its latest release. If that is
newer, *Version X is available* appears at the top of the window. Click it to
open the release page.

### CLI

```bash
python download.py "https://youtu.be/VIDEO_ID"
```

If you leave out the link or the folder, it asks for it, but only in a terminal.
So it works in scripts too:

```bash
python download.py "https://youtu.be/VIDEO_ID" -o ~/Videos -f 1080p --subtitles
```

| Flag | Description |
|------|-------------|
| `-o`, `--output-dir` | Save folder (default: `./downloads`) |
| `-f`, `--format` | `best`, `mp4`, `1080p`, `720p`, `480p`, `audio` (default: `best`) |
| `--subtitles` | Download English and Arabic subtitles |
| `--sponsorblock` | Cut out sponsor segments |
| `--playlist` | Download the whole playlist or channel. Without it, a link to one is refused |
| `--prefer-direct` | Between otherwise equal formats, prefer a direct download to one in segments |
| `--use-cookies` | Use your browser's YouTube sign-in ([read this first](SECURITY.md#it-can-use-your-browsers-youtube-sign-in-if-you-let-it)) |

| Exit code | Meaning |
|---|---|
| `0` | Nothing failed. Videos that were already there, or that are unavailable in a playlist, are no failure |
| `1` | Something failed, or the download could not start |
| `2` | An option is wrong |
| `130` | Cancelled with Ctrl+C. Stopping the recording of a live stream that way is a success: `0` |

The command does not update yt-dlp; only the GUI does. To do it by hand:

```bash
python -m pip install --upgrade -r requirements.txt
```

### Installed commands

```bash
pip install .
```

This provides `yt-downloader` (CLI) and `yt-downloader-gui` (GUI, automatic
updates included). Do it in a virtual environment: elsewhere the app does not
update yt-dlp.

### Windows app (no Python needed)

A portable build for Windows. Download
`YT-Downloader-<version>-windows-x64.zip` from the
[Releases page](https://github.com/M7MDRAUF/YT_Downloader/releases) (or
[build it](#building-the-windows-app), if there is none yet), extract it into a
folder of [your own](SECURITY.md#the-windows-app) and double-click
**`YT Downloader.exe`**.

It is about 172 MB zipped and 350 MB unpacked, because it carries its own
Python, ffmpeg and Deno. A build for Windows on ARM64 has Python only: ffmpeg
and Deno have to be installed there.

**Check the download.** In PowerShell:

```powershell
Get-FileHash "YT-Downloader-1.1.0-windows-x64.zip"
```

The hash has to be the one in the `.sha256` file on the release page; capital
letters make no difference. With the [GitHub CLI](https://cli.github.com) you
can also check that this repository's workflow built the file:

```powershell
gh attestation verify "YT-Downloader-1.1.0-windows-x64.zip" --repo M7MDRAUF/YT_Downloader
```

- **SmartScreen:** the program is not code-signed, so Windows may ask first
  (**More info → Run anyway**). Windows 11 with Smart App Control on blocks it.
- **First start:** a small window sets up the app's own Python environment in
  `%LOCALAPPDATA%\YT_Downloader\venv` from the files in the folder. That takes
  about 10 seconds and 150 MB, and downloads nothing. After that the app opens
  and looks for updates, as on every start.
- **Updates** work as [described above](#automatic-updates-on-startup), Deno
  included. `YT Downloader.exe --no-update` and the checkbox work here too.
  Python and ffmpeg only change with a new version of the app.
- **New version of the app:** extract the new zip and delete the old folder.
  Settings and history stay. The next start sets the environment up again, as
  it does when you move the folder.
- **Something broke?** If the app says that a dependency failed to load, or
  that an update broke yt-dlp, start it again: it then rebuilds its environment
  from the files in its folder. Deleting `%LOCALAPPDATA%\YT_Downloader\venv`
  does the same by hand. The logs are in `%APPDATA%\YT_Downloader`: `setup.log`
  (the first start), `bootstrap.log` (what the app's Python printed while
  starting), `update.log`, and `gui.log` (what the app printed while it ran).
- **Taskbar:** pin `YT Downloader.exe` or a shortcut to it, not the running
  window. That one belongs to the app's `pythonw.exe`.
- **Uninstall:** delete the folder, `%LOCALAPPDATA%\YT_Downloader`, and
  `%APPDATA%\YT_Downloader` with your settings and history.

Why not a single `.exe`? That would have yt-dlp inside, where nothing can
update it, and YouTube breaks old yt-dlp versions within weeks. Here the
executable is a ~50 KB launcher, and what goes stale is in an environment that
the app can update.

#### Building the Windows app

On Windows, from the project's virtual environment:

```powershell
python windows/build_exe.py
```

That writes the folder `dist/YT Downloader/`,
`dist/YT-Downloader-<version>-windows-x64.zip` and its `.sha256` file
(`-arm64` when built with an ARM64 Python). It copies the Python it runs on,
which has to be one from python.org, downloads the packages and ffmpeg, whose
SHA-256 has to be the expected one, and compiles the launcher. For that it needs
MinGW-w64 `gcc` and `windres` on PATH
(`winget install BrechtSanders.WinLibs.POSIX.UCRT`). `--channel stable` or
`--channel nightly` picks the yt-dlp to ship; by default it is the channel of
the environment that runs the build.

Then start the result as a PC with nothing installed would, in a temporary
profile and without opening a window:

```powershell
python windows/check_build.py "dist/YT-Downloader-1.1.0-windows-x64.zip"
```

Releases are built the same way by
[a workflow](https://github.com/M7MDRAUF/YT_Downloader/blob/main/.github/workflows/release.yml), for every tag `v<version>`. It
leaves a draft on GitHub, for a person to publish.

## Project Structure

```
YT_Downloader/
├── gui.py              # tkinter GUI — main application window
├── launcher.py         # GUI start-up: instance lock, update splash, hand-over to gui.py
├── updater.py          # Updates yt-dlp's dependency tree before it is imported
├── engine.py           # Downloads one link and reports on every video behind it
├── download.py         # yt-dlp options, link checks, finding ffmpeg and Deno, CLI entry point
├── config.py           # Settings file and data folder
├── theme.py            # Colours, fonts and the icon, for the GUI and the splash
├── version.py          # The app's version
├── tests/              # Tests without a display or the internet
│   ├── conftest.py     # Shared fixtures; keeps browsers, GitHub and real settings out
│   ├── helpers.py      # FakePip and FakeBrowsers test doubles
│   ├── media.py        # A stand-in for YouTube on 127.0.0.1, for the real yt-dlp
│   ├── journeys.py     # Runs the window and the command as a user would
│   └── test_*.py
├── gui_tests/          # Tests with real windows (need a display; run separately)
├── windows/            # The Windows app
│   ├── build_exe.py    # Builds it
│   ├── check_build.py  # Starts a finished build for the first time
│   ├── bootstrap.py    # Its first start
│   ├── launcher.c      # YT Downloader.exe
│   ├── make_icon.py
│   └── THIRD-PARTY-NOTICES.txt
├── assets/icon.ico     # App icon (generated by windows/make_icon.py)
├── .github/
│   ├── workflows/ci.yml       # Lint, types, tests, GUI tests, Windows app, packaging
│   ├── workflows/release.yml  # Drafts a release of the Windows app for a version tag
│   ├── dependabot.yml
│   └── copilot-instructions.md
├── pyproject.toml      # Project metadata + tool configs (ruff, mypy, pytest, etc.)
├── requirements.txt    # Core runtime dependencies
├── requirements-dev.txt# Dev/QA tool dependencies
├── .pre-commit-config.yaml
├── .gitignore
├── CHANGELOG.md
├── CONTRIBUTING.md
├── GLOSSARY.md         # What the words in the app and the docs mean
├── SECURITY.md
├── LICENSE
└── README.md
```

## Configuration

The app keeps its files in one data folder:

| System | Folder |
|---|---|
| Windows | `%APPDATA%\YT_Downloader` |
| macOS | `~/Library/Application Support/YT_Downloader` |
| Linux | `$XDG_CONFIG_HOME/YT_Downloader`, usually `~/.config/YT_Downloader` |

The settings of the window are in `.yt_config.json`. They are saved when a
download starts, and at once when you change one of the last two in this table.
The command does not use them.

| Key           | Default                        | Description                        |
|---------------|--------------------------------|------------------------------------|
| `output_dir`  | `~/Downloads/YouTube`          | Where files are saved. `~` and variables such as `%USERPROFILE%` work |
| `format`      | `best`                         | Quality preset, as for `--format`  |
| `subtitles`   | `false`                        | Download subtitles                 |
| `sponsorblock`| `false`                        | Cut out sponsor segments           |
| `playlist`    | `false`                        | Download whole playlists without asking; a channel is always a question |
| `prefer_direct_formats` | `false`              | Prefer direct HTTP formats between otherwise equal ones |
| `use_cookies` | `false`                        | Use the browser's YouTube sign-in  |
| `auto_update` | `true`                         | Update yt-dlp and its dependencies when the GUI starts |

The download history is in `.yt_history.json`, which holds the last 50 entries.
Both files are copied over from the older place beside the source files, if they
are still there. `update.log` is about the last startup update, and
`app-release.json` holds what GitHub last said about new versions.

What the updater has to remember, such as a release that is held back, is about
the packages of one virtual environment. So it is kept in there, in
`yt-downloader-update-state.json` and the folder `yt-downloader-wheels`.

## Security notes

This app installs new yt-dlp releases from PyPI every time the GUI starts, runs
JavaScript from YouTube in Deno, and can use your browser's YouTube sign-in if
you switch that on. None of this is unusual for a yt-dlp front end, but all of
it is worth understanding. See [SECURITY.md](SECURITY.md).

## Contributing

See [CONTRIBUTING.md](https://github.com/M7MDRAUF/YT_Downloader/blob/main/CONTRIBUTING.md).
All checks in
[the CI workflow](https://github.com/M7MDRAUF/YT_Downloader/blob/main/.github/workflows/ci.yml)
must pass, and coverage must not regress.

## License

[MIT](LICENSE). The Windows app also contains software of others; see
[THIRD-PARTY-NOTICES.txt](https://github.com/M7MDRAUF/YT_Downloader/blob/main/windows/THIRD-PARTY-NOTICES.txt).
