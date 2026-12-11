# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **A Windows app that needs no Python.** `python windows/build_exe.py`
  builds `dist/YT Downloader/` and a zip: a ~50 KB native `YT Downloader.exe`
  (with its own icon and version resource), a trimmed copy of CPython, the
  app, and the wheels of yt-dlp[default], its dependencies and Pillow.
  - The first start builds a virtual environment in
    `%LOCALAPPDATA%\YT_Downloader\venv` from those wheels, offline, behind a
    setup window; after that the startup update keeps it current. A frozen
    single-file executable would have pinned yt-dlp at build time.
  - Setup takes ~6 s: `venv --without-pip`, pip unpacked from its wheel
    (pip refuses to install itself from its own wheel on Windows), then
    `--no-compile` (compiling ~2000 modules up front took 14-17 s of a
    23 s setup). The seed install is `pip --isolated`: a `pip.ini` meant for
    the user's own projects has no say over it.
  - The environment is rebuilt when it is missing, half-built, belongs to
    another runtime folder or Python minor version, or names an interpreter
    path that has gone (a junction or subst drive it was built through). It
    is built from the interpreter's real path. Setup takes the app's own
    single-instance lock, so it does not replace the environment while a
    copy of the app holds that lock, and two first starts cannot build it at
    once.
  - **It repairs itself.** When the app cannot load its dependencies, or an
    update broke yt-dlp and could not be undone, it removes the marker of the
    environment it runs from and says to start it again; the next start
    rebuilds the environment from the shipped wheels. (If the marker cannot
    be removed, it names the folder to delete instead.)
  - **Failed starts are not silent.** `YT Downloader.exe` waits for the
    start-up script (`app/bootstrap.py`). If the bundled Python cannot start
    or the script crashes, it shows the end of `bootstrap.log`, where the
    script's output goes; failures the script explains itself get its own
    message. The app's output goes to `gui.log`, and an error that stops the
    app while it opens is shown in a message (for every install).
  - The app runs with `python -E`, and pip and the import self-test no
    longer inherit `PYTHONHOME`/`PYTHONPATH` set for another Python either.
  - The app's windows now carry an icon (`assets/icon.ico`, drawn by
    `windows/make_icon.py`).
- **Dependencies update themselves when the GUI starts.** Before the main
  window loads, `updater.py` upgrades yt-dlp and its whole `[default]`
  dependency tree (`--upgrade-strategy eager`) in the app's virtual
  environment, plus Pillow and yt-dlp's optional extras when they are
  installed. A splash window shows progress, and
  the main window's status line reports the outcome — green when something was
  updated, yellow when the check or install failed.
  - It runs **before yt-dlp is imported**. Windows refuses to replace a loaded
    native extension (brotli, pycryptodomex and websockets ship one), and
    upgrading an imported package mixes old and new code in one process. That
    is why `python gui.py` and `yt-downloader-gui` now start through a new
    `launcher.py`.
  - **Two phases.** A `pip install --dry-run --report` check, which Skip,
    closing the window, or a timeout can abandon safely. Then an install of
    exactly the versions the check chose (`--no-deps`, `name==version`), which
    is never interrupted, because an interrupted install can leave a package
    half-removed.
  - **All or nothing.** pip installs in an order it picks (yt-dlp first) and
    keeps whatever it installed before a failure. A new yt-dlp beside the old
    version of an exact pin such as `yt-dlp-ejs` can break every download. So a
    failed install is undone completely, as is an update after which yt-dlp no
    longer imports (checked in a fresh process).
  - **The yt-dlp channel is kept.** A nightly build is upgraded to the newest
    nightly and a stable release to the newest stable one, with a pre-release
    specifier rather than `--pre`, which would pull alphas of every package.
    pip takes the highest version allowed, so a stable release made after
    the last nightly replaces it; that release is remembered (in
    `yt-downloader-update-state.json`, inside the environment it describes)
    so the next nightly is still picked up.
  - **Wheels only** (`--only-binary=:all:`) in the check and the install.
    Resolving a source-only release runs its build code, and building one
    usually fails on Windows anyway; without a wheel, the installed version
    is kept. A rollback may still reinstall a previous source build.
  - **A broken release is held back.** One that fails the import self-test
    is rolled back and not tried again until a newer release appears,
    instead of costing an install, a rollback and two self-tests on every
    start. Install failures (a locked file, the network) are retried.
  - **Offline is reported as offline.** When the index is unreachable, pip
    falls back to the installed versions and exits 0 with an empty report, which
    reads as "up to date". The check now treats urllib3's connection-retry
    warning as a failure and stops pip at the first one: an offline start went
    from 51 seconds to about 4. (An index that answers with an error page —
    a captive portal, a proxy refusing access — is still not detected.)
  - An **Update yt-dlp & dependencies at startup** checkbox (config key
    `auto_update`, saved as soon as it changes), a `--no-update` flag, and a
    `YT_DOWNLOADER_NO_UPDATE` environment variable switch it off. It never
    touches a Python shared with other programs (anything but a virtual
    environment — pip checks no other package's requirements for these
    commands, so eager upgrades there could break them silently), a packaged
    build, or a yt-dlp installed from source. `PIP_TARGET`/`PIP_PREFIX`/
    `PIP_ROOT`/`PIP_USER` are dropped from pip's environment, and an install
    that still lands elsewhere is reported rather than claimed.
  - The last run's pip output goes to `update.log` in the app's data directory.
- `gui_tests/`: real-window tests for the splash, the main window and the
  launcher's hand-over — Skip, the install-phase close guard, the worker thread
  feeding the Tk main loop — plus a CI `gui` job running them on Windows and on
  Linux under Xvfb. `tests/` cannot cover these because its conftest stubs out
  tkinter.
- `FakePip` test double, which follows real pip's behaviour for the commands
  the updater emits — including its offline exit 0 and its install order, both
  observed in real runs rather than assumed.
- **CLI flags**: `-o/--output-dir`, `-f/--format`, `--subtitles`,
  `--sponsorblock`, `--playlist`, `--prefer-direct`. The CLI was previously
  hardwired to defaults and none of these features were reachable from it.
- `has_ffmpeg()` preflight in both front ends. The CLI previously downloaded both
  streams in full before failing in postprocessing.
- `CONTRIBUTING.md`, `SECURITY.md`, this changelog, a Dependabot config, and a
  pre-commit config.
- A CI `packaging` job that runs `pip install .` and `yt-downloader --help`.

### Changed

- **Failed downloads show an actionable hint.** `_friendly_error` in `gui.py`
  maps known yt-dlp failures to a short hint plus the cleaned reason:
  extractor errors, "page needs to be reloaded" and n-challenge failures say
  to restart so the app can update; a sign-in or bot check, a private,
  unavailable or members-only video, and HTTP 429 each get their own hint.
  yt-dlp's "please report this issue" boilerplate is stripped. Cancellation
  messages are unchanged.
- **Dev environment.** The project `.venv` moved from yt-dlp 2026.9.16 dev
  and yt-dlp-ejs 0.8.0, which fails YouTube's current player JS with
  `a.addOnDisposeCallback is not a function`, to yt-dlp 2026.12.10.232943 dev
  and yt-dlp-ejs 0.9.0 (certifi 2026.11.20). The yt-dlp floor in
  `requirements.txt` and `pyproject.toml` is raised from 2026.8.19 to
  2026.12.6, the first stable release whose `[default]` extra pins
  yt-dlp-ejs 0.9.0, so a fresh install cannot get yt-dlp-ejs 0.8.0. The
  portable build in `dist/` was rebuilt with these wheels.
- **Every dependency updated to its latest release.** Runtime floors:
  yt-dlp >=2026.8.19, Pillow >=12.3.0. Dev tooling floors: ruff 0.16.9, mypy
  2.3.1, pytest 9.1.1, pytest-cov 7.1.0, bandit 1.9.4, pip-audit 2.10.1,
  vulture 2.16. Pre-commit hooks: ruff-pre-commit v0.16.9 (now the `ruff-check`
  hook id) and mirrors-mypy v2.3.1. CI: actions/checkout v7 and
  actions/setup-python v7.
- `yt-downloader-gui` now points at `launcher:main`. `gui.main()` still exists
  for scripts installed from older versions.
- The single-instance lock moved from `gui.py` to `launcher.py` and is taken
  *before* the update, so two starts can never run pip against the same
  environment at once.
- Colours and fonts moved to `theme.py`, shared by the window and the splash.
- The startup status line puts the update result and the EJS solver status on
  separate lines, so it no longer wraps mid-phrase.
- The 85% core coverage floor now includes `updater.py` (99%). Total coverage
  went from 48.6% to 62.2%.
- **CI now actually runs.** `.gitignore` excluded `.github/` entirely, so the
  workflow had never been committed and had never executed once. Only
  `.github/instructions/` (vendor boilerplate) remains ignored.
- `.github/copilot-instructions.md` claimed the repo defined no tests, lint,
  format or CI commands and told agents not to invent any. That was false, and it
  is why the toolchain was invisible to automated contributors.
- CI split into `quality` / `test` / `packaging` / `audit` jobs. The suite no
  longer runs twice, pip is cached, `ruff format`, `bandit` and `vulture` now
  actually run, and `pip-audit` moved to a weekly schedule so an unrelated PR
  cannot be reddened by a fresh yt-dlp CVE.
- Test matrix now includes Python 3.14, the version the project is developed on.
- **Tests no longer read your browser cookie databases.** `build_ydl_opts()`
  reaches `get_cookies_browser()`, and 25 tests called it with nothing mocking it.
  Suite runtime dropped from 0.59s to ~0.35s as a side effect.
- Coverage 32% to 48.6%; `download.py` 62% to 98%; `config.py` 73% to 89%. Gate
  raised from 35 to 45, with a new 85% floor on `download.py` and `config.py` so
  the blended number cannot let the core hide behind untestable GUI code.
  Stated plainly: `_build_ui` and `_apply_styles` carry `# pragma: no cover`,
  which hides ~92 statements. Unexcluded, coverage is **44.0%**, not 48.6%. The
  exclusion is defensible — the headless tkinter stub has bodyless widget
  classes, so `_build_ui` genuinely cannot execute under test — but the number
  should not be read as if those 92 statements were verified.
- Format labels, stream classification, and the extract-then-download flow are
  now single-sourced in `download.py`. The GUI and CLI copies had already drifted
  apart.
- `tests/test_gui.py` tested a hand-copied duplicate of the stream-type logic
  rather than the real function. It now tests the real one.
- `yt-downloader-gui` is a `gui-script`, so Windows no longer opens a console
  window behind the app. The instance lock is released on exit; the empty lock
  file is deliberately left in place (unlinking it would let two instances
  run at once — see `launcher.py`).

### Fixed

- **Every YouTube download failed with `KeyError('main')`.** `build_ydl_opts`
  in `download.py` pinned `extractor_args` `player_js_variant=["main"]`.
  Current yt-dlp (2026.12.10 nightly) forces the requested variant through
  its per-player variant map, and for players with an 8-digit signature
  timestamp (e.g. `6a2b8527-tcl`) that map has no `main`, so extraction
  raised `KeyError('main')`. The pin is gone and yt-dlp picks the variant
  itself. A regression test, `test_no_youtube_player_js_variant_pin`, covers
  every format preset. Verified live: 480p MP4 and MP3 downloads succeed.
- **The startup update reported success while downloads were broken.** The
  post-update self-test only imported yt-dlp. It now builds the app's real
  options with `download.build_ydl_opts` (offline, no browser cookie
  probing), validates `extractor_args`, and constructs the YouTube extractor
  with them. A failure goes through the existing rollback / held-back path.
- `mypy .` aborted on the portable build. `pyproject.toml` now excludes
  `dist/`, `build/` and `.venv/` from mypy.
- `types-yt-dlp` was missing from `requirements-dev.txt`. CI installs that file
  rather than the pyproject `dev` extra, so CI type-checked `yt_dlp` as `Any`
  while any machine with the stubs checked it for real.
- **The app could become permanently unusable.** `_download_thread` bound the
  original `subprocess.Popen.__init__` *inside* the `try` block whose `finally`
  restored it, after `os.makedirs` had already run. Any invalid output path
  raised before the binding, so the `finally` itself raised `UnboundLocalError`
  and the worker died before re-enabling the UI. The Download button stayed
  greyed out, every later click returned early, and closing the window took five
  seconds. Replaced with a `_track_child_processes()` context manager that makes
  bind and restore structurally inseparable.
- Exporting history to a read-only location raised out of the Tk callback with
  no visible error, and no stderr at all under `pythonw`.
- Orphaned ffmpeg processes: `_child_procs` was mutated from yt-dlp's worker
  thread while the main thread did `list()` then `clear()`, losing anything
  registered between the two statements. Now lock-guarded and drained
  atomically.
- `_safe_after` suppressed bare `Exception`, hiding genuine Tcl threading
  errors. It now suppresses only `RuntimeError` and `TclError`.
- The CLI could not be used non-interactively: it prompted for a save folder via
  `input()` even when the URL came from `argv`, dying with `EOFError` when piped.
- The CLI exited `0` on Ctrl-C, reporting success for an aborted download. It now
  exits `130`.
- Neither `pip install .` nor either console script worked. `pyproject.toml` had
  no `[build-system]`, setuptools could not auto-discover the flat layout, and
  `yt-downloader-gui` pointed at a `gui:main` that did not exist.
- Removed an unreachable `describe_ejs_status()` branch — the one carrying the
  actionable "run `pip install -U yt-dlp[default]`" advice.
- README documented `prefer_direct_formats` as defaulting to `true`; it is
  `false`.
- The thumbnail fetch timeout of 10s blocked Cancel for that whole window; now
  5s.
- `_prompt` raised `ValueError` on a closed stdin: a closed file object is still
  truthy, so the falsy guard missed it and `isatty()` blew up. An embedding host
  that closed stdin before calling `main()` got a traceback rather than a clean
  fallback.
- A network failure was reported as a disk failure. `URLError`, `TimeoutError`
  and `ConnectionResetError` are all `OSError` subclasses, so the CLI's handler
  printed "Cannot write to '<dir>'" for a dropped connection, sending users
  after the wrong problem. Disk failures now surface as `DownloadError` from
  `download_video`'s own guard, and the `OSError` message is generic.
- A video title containing non-Latin-1 characters (CJK, Arabic, emoji) crashed
  the CLI with `UnicodeEncodeError` whenever stdout was redirected, aborting a
  download that had already succeeded. Output streams are now reconfigured with
  `errors="replace"`. This matters more now that the CLI is scriptable.

## [1.0.0]

Initial release: dark-themed tkinter GUI over yt-dlp, quality presets, playlist
support, SponsorBlock, EN/AR subtitles, browser-cookie auth, download history,
and a minimal CLI.
