# Project Guidelines

## Architecture
- This workspace is a small Python 3.11+ desktop app with two entry points: [gui.py](../gui.py) for the tkinter app (started through [launcher.py](../launcher.py)) and [download.py](../download.py) for CLI downloads. Both download through `download_url()` in [engine.py](../engine.py).
- Keep module responsibilities stable: [download.py](../download.py) owns URL validation, the browser's YouTube sign-in, format presets, finding ffmpeg and Deno, and the canonical `build_ydl_opts()` implementation; [engine.py](../engine.py) owns the download itself, cancelling, and the result of every video; [gui.py](../gui.py) owns UI state, worker-thread orchestration, and the history UI; [config.py](../config.py) owns platform-aware data locations and atomic JSON writes; [version.py](../version.py) owns the app's version.
- When adding download features, extend `build_ydl_opts()` instead of building a second yt-dlp options dict elsewhere.
- A video counts as saved only when its finished file is on disk. Never infer it from yt-dlp returning without an error.
- [launcher.py](../launcher.py) owns GUI start-up (single-instance lock, update splash, hand-over to `gui.run_app()`); [updater.py](../updater.py) owns the startup dependency update (skippable check and download, uninterruptible install without the network, self-test, rollback) and the question for new versions of the app; [theme.py](../theme.py) owns colours and fonts.
- Nothing may import yt-dlp or any other third-party package before the update finishes: `launcher.py`, `updater.py`, `theme.py`, `config.py` and `version.py` import only the standard library at module level, and the block at the top of `gui.py` that hands `python gui.py` to the launcher must stay above `gui.py`'s imports. On Windows a loaded native extension cannot be replaced.

## Build And Run
- Use Python 3.11+.
- Follow setup and usage in [README.md](../README.md).
- Run the GUI with `python gui.py`.
- Run the CLI with `python download.py <url>`.
- Quality toolchain (all configured in `pyproject.toml`, all must stay green):
  - `pytest tests/` — tests without a display or the internet, a few minutes; `pytest tests/ --cov=. --cov-report=term-missing` for coverage.
  - `ruff check .` and `ruff format --check .` — lint and formatting.
  - `mypy config.py download.py engine.py gui.py launcher.py theme.py updater.py version.py windows tests gui_tests` — type checking.
  - `pytest gui_tests` — real-window GUI tests; need a display and their own pytest process (`xvfb-run -a` on headless Linux).
  - `bandit -c pyproject.toml -r .`, `vulture`, `pip-audit` — security and dead code.
- CI runs these on every push and PR to `main`, `pip-audit` once a week (`.github/workflows/ci.yml`).
- The Windows app is built with `python windows/build_exe.py` (MinGW-w64 gcc/windres on PATH) and tried with `python windows/check_build.py <the zip>`; `windows/bootstrap.py` must stay standard-library only, like the launcher, and its exit codes (0, `EXIT_REPORTED`) are mirrored in `windows/launcher.c`.
- Real downloads require `ffmpeg` (`find_ffmpeg()` in [download.py](../download.py) says where it is looked for). `Pillow` and `deno` are optional and must remain optional.

## Conventions
- Match the existing typing style: built-in generics, `|` unions, and explicit return types.
- Keep platform-specific filesystem and OS behavior in helper functions instead of scattering conditionals through call sites.
- Persist settings and history through the existing helpers. Current code stores user data under `config.DATA_DIR` and `HISTORY_FILE`, with legacy migration from the repo directory.
- Keep optional integrations fail-soft: a browser that is not there, missing Pillow, and config/history write failures should not crash the app.

## Tkinter And Threading
- Treat tkinter as main-thread only. Read widget state on the main thread before starting worker threads, and route background-thread UI updates through `_safe_after()` in [gui.py](../gui.py).
- Cancelling lives in [engine.py](../engine.py): it checks the cancel event before every request, with every block of data and before every post-processing step, and raises `DownloadCancelled`, never `DownloadError`, which yt-dlp skips over. Keep it working in all of these places. Only the recording of a live stream is kept: a cancel ends it (`_record()`), and then the video is seen through.
- Do not remove `_track_child_processes()` in [gui.py](../gui.py) without an equivalent cleanup path; it prevents orphan ffmpeg processes when cancelling or closing the app.

## Safety Checks
- Keep `_is_safe_url()` protections around thumbnail fetching in [gui.py](../gui.py); do not relax the localhost/private-address guard, which redirects have to pass too.
- Never open a browser's cookies unless the user has switched the sign-in on, and keep only those of `youtube.com`. Keep Firefox first in [download.py](../download.py): on Windows it is the only browser whose cookies can be read.
- Keep the single-instance lock in [launcher.py](../launcher.py), taken before the dependency update, unless the task explicitly changes the process model.
- Never let the install step of the startup update be interrupted, and never pass `--pre` to pip: only yt-dlp may follow the nightly channel, through a pre-release specifier.
