# Contributing

Thanks for helping out. This is a small project, so the process is light.

## Setup

```bash
git clone https://github.com/M7MDRAUF/YT_Downloader.git
cd YT_Downloader
python -m venv .venv
pip install -r requirements.txt -r requirements-dev.txt
pre-commit install
```

Activate the venv with `.venv\Scripts\activate` on Windows, or
`source .venv/bin/activate` elsewhere.

You also need `ffmpeg` on `PATH` for real downloads. `Pillow` (thumbnails) and
`deno` (JS runtime) are optional and **must stay optional** — code that assumes
either is present will be rejected.

## Before you open a PR

Everything CI runs, you can run locally.

```bash
python -m pytest tests/
```

```bash
python -m ruff check . && python -m ruff format --check .
```

```bash
python -m mypy config.py download.py gui.py launcher.py theme.py updater.py windows tests gui_tests
```

```bash
python -m bandit -c pyproject.toml -r . && python -m vulture
```

The real-window GUI tests need a display and must run in their own pytest
process (`tests/conftest.py` swaps tkinter for a stub). On Linux without a
desktop, prefix the command with `xvfb-run -a`.

```bash
python -m pytest gui_tests
```

Coverage must not regress. The gate is 45% overall, with a separate 85% floor on
`download.py`, `config.py` and `updater.py`.

Read the headline number with one caveat: `_build_ui` and `_apply_styles` are
marked `# pragma: no cover`, hiding ~92 statements of pure `pack()` wiring that
cannot run under the headless tkinter stub. Unexcluded, coverage is ~44% rather
than ~49%. Do not add new pragmas to make a number look better — extract the
logic and test it instead.

```bash
python -m pytest tests/ --cov=. --cov-report=term-missing --cov-fail-under=45
```

```bash
python -m coverage report --include="download.py,config.py,updater.py" --fail-under=85
```

## Architecture rules

Module ownership is deliberate — please keep it.

- **`download.py`** owns everything yt-dlp: URL validation, cookie detection,
  format presets and labels, tool detection (`has_ffmpeg`), stream
  classification, and the canonical `build_ydl_opts()`. **When adding a download
  feature, extend `build_ydl_opts()`** rather than assembling a second options
  dict in the GUI.
- **`gui.py`** owns UI state, worker threads, and the history UI.
- **`config.py`** owns platform-specific data locations and atomic JSON writes.
- **`launcher.py`** owns start-up: the single-instance lock, the update splash,
  and handing over to `gui.run_app()`. Both `python gui.py` and the
  `yt-downloader-gui` command go through it.
- **`updater.py`** owns the startup dependency upgrade: what to upgrade, the
  two pip phases (a skippable `--dry-run` check, then an install that is never
  interrupted), the import self-test and the rollback.
- **`theme.py`** owns colours, fonts and the window icon, shared by the window
  and the splash.
- **`windows/`** is the Windows app: `bootstrap.py` (first start: builds the
  app's venv, then starts the GUI from it), `launcher.c` (the `.exe`),
  `build_exe.py` and `make_icon.py`. Run `python windows/build_exe.py` after
  changing any of it and start the result; its unit tests cannot cover the
  launcher or a real first start. `bootstrap.py` and `launcher.c` share one
  contract: exit code 0 or `EXIT_REPORTED` means the user has been told
  everything, and any other makes the launcher show the end of
  `bootstrap.log` (a test keeps the two values in step).

**Nothing may import yt-dlp — or any other third-party package — before the
update has finished.** `launcher.py`, `updater.py`, `theme.py` and `config.py`
import only the standard library at module level, and the launcher imports
`gui` lazily. So does `windows/bootstrap.py`, which runs on the bundled
runtime before the app's environment even exists. On Windows a loaded native extension cannot be replaced, and
upgrading an imported package mixes old and new code in one process. For the
same reason the block at the very top of `gui.py` hands `python gui.py` to the
launcher before `gui.py`'s own imports run: keep it first.

## Threading

tkinter is main-thread only. Read widget state on the main thread *before*
starting a worker, and route every background-to-UI update through
`_safe_after()`. Preserve the `_cancel_event` checks and the progress and
postprocessor hooks so Cancel keeps working during ffmpeg post-processing.

Do not remove the `_track_child_processes()` context manager without an
equivalent cleanup path. It is what stops orphaned ffmpeg processes, and the
try/finally it replaced caused a bug that permanently disabled the app.

## Testing

The suite is offline and fast (~2s) and must stay that way. No network, and no
reading the developer's real browser cookie stores — `tests/conftest.py`
enforces the latter with an autouse fixture. If you need the genuine cookie
probe, use the `real_cookie_probe` fixture and supply your own fake `YoutubeDL`.

pip never runs in `tests/`: `FakePip` in `tests/helpers.py` plays its part on a
fake environment and index, following real pip's behaviour for the commands the
updater emits (dry runs install nothing, installs go in reverse name order and
stop at the first failure, a report without `--dry-run` installs). When pip's
behaviour matters to a change, check it against the real thing and update the
fake to match; do not bend the fake to suit the code.

Do not test a copy of the logic. If something is hard to test because it is
buried in a widget-bound method, extract it to module scope and test the real
function. There was a class of tests here that asserted against a hand-pasted
duplicate of the implementation; it could never have caught a regression.

## Style

Built-in generics (`list[str]`), `|` unions, and explicit return types on every
function. Optional integrations must fail soft: a missing cookie store, a
missing Pillow, or a failed config write must never crash the app.
