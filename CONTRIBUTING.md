# Contributing

Thanks for helping out. This is a small project, so the process is light.

## Setup

Install the app in a virtual environment as the
[README](README.md#installation) says, and activate that environment. Then:

```bash
pip install -r requirements-dev.txt pre-commit
```

```bash
pre-commit install
```

You also need `ffmpeg` for real downloads. The tests that convert real media or
record a live stream need it with `ffprobe`; without `ffmpeg` they skip
themselves, also in CI. `Pillow` (thumbnails) and `deno`
(JS runtime) **must stay optional** in the code: what assumes that either is
there will be rejected.

## Before you open a PR

Everything CI runs, you can run locally.

```bash
python -m pytest tests/
```

```bash
python -m ruff check . && python -m ruff format --check .
```

```bash
python -m mypy config.py download.py engine.py gui.py launcher.py theme.py updater.py version.py windows tests gui_tests
```

```bash
python -m bandit -c pyproject.toml -r . && python -m vulture
```

Windows PowerShell 5 does not know `&&`; run the two commands one after the
other there.

The real-window GUI tests need a display and must run in their own pytest
process (`tests/conftest.py` swaps tkinter for a stub). On Linux without a
desktop, prefix the command with `xvfb-run -a`.

```bash
python -m pytest gui_tests
```

Without a display they skip themselves. CI sets `REQUIRE_DISPLAY=1`, which makes
that a failure.

Coverage must not regress. CI stops below 45% overall, and below 85% for the
modules that do the work:

```bash
python -m pytest tests/ --cov=. --cov-report=term-missing --cov-fail-under=45
```

```bash
python -m coverage report --include="download.py,engine.py,config.py,updater.py" --fail-under=85
```

In December 2026 it was 84% overall and 99% for those four, on Windows. What is
missing is mostly in `gui.py` and `launcher.py`: building and showing windows,
which the stub cannot do. `gui_tests/` cover that, but do not count here. Do not
add `# pragma: no cover` to make a number look better: extract the logic and
test it instead.

## Architecture rules

Module ownership is deliberate — please keep it.

- **`download.py`** owns what is settled before a download starts: link checks,
  the browser's sign-in (`read_sign_in()`), quality presets and their labels,
  finding ffmpeg and Deno, file names, and the canonical `build_ydl_opts()`.
  **When adding a download feature, extend `build_ydl_opts()`** rather than
  assembling a second options dict elsewhere. The command (`main()`) is here
  too.
- **`engine.py`** owns the download itself. The window and the command both call
  `download_url()`, which never raises and returns a result for every video. It
  calls a video saved only after looking at the finished file. Cancelling,
  recording live streams, error messages for people and the summary line are here
  too. It replaces some methods of yt-dlp's `YoutubeDL`: a new one has to be added
  to `_REPLACED`, so that `self_test()` notices when yt-dlp renames it.
- **`gui.py`** owns UI state, worker threads, and the history UI.
- **`config.py`** owns platform-specific data locations and atomic JSON writes.
- **`launcher.py`** owns start-up: the single-instance lock, the update splash,
  and handing over to `gui.run_app()`. Both `python gui.py` and the
  `yt-downloader-gui` command go through it.
- **`updater.py`** owns the startup dependency update: what to update, the three
  steps (a check and a download that can be skipped, then an install without the
  network that never is), the self-test, the rollback, and the record of an
  install that was interrupted. It also asks GitHub for new versions of the app.
- **`version.py`** owns the app's version. The package metadata, the Windows
  build, the release workflow and the notice about new versions all use it.
- **`theme.py`** owns colours, fonts and the window icon, shared by the window
  and the splash.
- **`windows/`** is the Windows app: `bootstrap.py` (first start: builds the
  app's venv, then starts the GUI from it), `launcher.c` (the `.exe`),
  `build_exe.py`, `check_build.py` and `make_icon.py`. After changing any of it,
  run `python windows/build_exe.py`, then `python windows/check_build.py` with
  the zip, and start the result: the unit tests cannot cover the launcher or a
  real first start. For another ffmpeg, change its version and SHA-256 in
  `build_exe.py`, and `THIRD-PARTY-NOTICES.txt` with it. `bootstrap.py` and
  `launcher.c` share one contract: exit code 0 or `EXIT_REPORTED` means the user
  has been told everything, and any other makes the launcher show the end of
  `bootstrap.log` (a test keeps the two values in step).

**A new module** has to be named in `pyproject.toml` (`py-modules` and vulture's
`paths`), in `APP_MODULES` in `windows/build_exe.py`, and in the mypy commands
of `ci.yml` and `.pre-commit-config.yaml`. Tests compare some of these lists, but
not all.

**Nothing may import yt-dlp — or any other third-party package — before the
update has finished.** `launcher.py`, `updater.py`, `theme.py`, `config.py` and
`version.py` import only the standard library at module level, and the launcher
imports `gui` lazily. `windows/bootstrap.py` keeps to it as well: it runs on the
bundled runtime before the app's environment even exists. On Windows a loaded
native extension cannot be replaced, and upgrading an imported package mixes old
and new code in one process. For the same reason the block at the very top of
`gui.py` hands `python gui.py` to the launcher before `gui.py`'s own imports
run: keep it first.

## Threading and cancelling

tkinter is main-thread only. Read widget state on the main thread *before*
starting a worker, and route every background-to-UI update through
`_safe_after()`.

Cancelling lives in `engine.py`. It looks at the cancel event before every
request, with every block of data and before every post-processing step, and
then raises `DownloadCancelled`. Not `DownloadError`: yt-dlp takes that for a
segment or a video it can leave out, and goes on. New code that waits or works
for long has to look at the event too.

A live stream is the exception, since a cancel is the only way to end it and must
not lose it. `_record()` then asks ffmpeg to finish its file and ends it after 7
seconds if it does not (it has been seen to take five). From there on the event is ignored until that video is
done, so that the recording can still be mended or become an MP3.

An ffmpeg or Deno that is running cannot look at an event. `_stop_worker()` in
`gui.py` calls `terminate()` on those that `_track_child_processes()` keeps; the
ffmpeg that records takes that as a request to finish. Do not remove that context
manager without an equivalent: it is what stops orphaned ffmpeg processes, and the
try/finally it replaced caused a bug that permanently disabled the app.

## Testing

`tests/` has some 1,200 tests and takes a few minutes. They never use the
internet and must stay that way, and never open the developer's real browsers:
`tests/conftest.py` fails a test that tries to read cookies. For a browser that
is signed in, use the `browsers` fixture, which stands in for all of them.

Downloads are tested with the real yt-dlp. The `tube` fixture (`tests/media.py`)
replaces only YouTube, with a server on `127.0.0.1` that can be slow, refuse a
request or stop in the middle, and any connection to another machine fails the
test. `tests/journeys.py` runs the window or the command from the outside, as a
user would. Prefer these over mocks of yt-dlp, and give a test of a defect a
control beside it: the same without the trigger.

pip never installs or downloads anything in `tests/`: `FakePip` in
`tests/helpers.py` plays its part on a fake environment and index, following real
pip's behaviour for the commands the updater emits (dry runs install nothing,
installs go in reverse name order and stop at the first failure, a report without
`--dry-run` installs). When pip's behaviour matters to a change, check it against
the real thing and update the fake to match; do not bend the fake to suit the
code.

Do not test a copy of the logic. If something is hard to test because it is
buried in a widget-bound method, extract it to module scope and test the real
function. There was a class of tests here that asserted against a hand-pasted
duplicate of the implementation; it could never have caught a regression.

## Releasing

1. Set the version in `version.py` and give the changes a date and that version
   in `CHANGELOG.md`.
2. Push a tag `v<version>`. `release.yml` refuses a tag that does not match
   `version.py`.
3. The workflow runs the tests, builds the Windows app, starts it once with
   `check_build.py`, and leaves a **draft** release with the zip and its
   SHA-256. Look at it, then publish it by hand. Only then does the app tell
   its users about the new version.

## Style

Built-in generics (`list[str]`), `|` unions, and explicit return types on every
function. Optional integrations must fail soft: a browser that is not there, a
missing Pillow, or a failed config write must never crash the app.

Use the words of [GLOSSARY.md](GLOSSARY.md), in the app and in the documents.
