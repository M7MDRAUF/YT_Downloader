# Security Policy

## Supported versions

Only the latest release on `main` receives security fixes.

## Reporting a vulnerability

Please report security issues privately via
[GitHub Security Advisories](https://github.com/M7MDRAUF/YT_Downloader/security/advisories/new)
rather than opening a public issue. You should get an initial response within
seven days.

## Security-relevant behaviour you should know about

This app touches a few things worth understanding before you run it.

### It can use your browser's YouTube sign-in, if you let it

YouTube shows some videos only to someone who is signed in, such as
age-restricted ones. The app can use the sign-in from your browser for them.
**This is off by default, and while it is off no browser's cookies are opened.**

It is switched on with **Use my browser's YouTube sign-in (cookies)** in the
window, with `--use-cookies` on the command line, or by answering yes when the
window asks after YouTube has refused a video. In the window it stays on until
you untick it, or until no browser is found to be signed in. Closing the browser
does not switch it off: its cookies are in a file, which can be read either way.

**On Windows this works with Firefox only.** Chrome, Edge and the other browsers
made from Chrome lock their cookies in a way that other programs cannot undo.
Sign in to YouTube in Firefox and close Firefox before you use it: while Firefox
runs, it keeps its newest cookies in a second file, which yt-dlp does not read.

**The account can be banned for this.** yt-dlp
[warns](https://github.com/yt-dlp/yt-dlp/wiki/Extractors) that YouTube may ban an
account used with it, temporarily or for good, and advises to do so only when
necessary, to keep the number of downloads low, or to use a throwaway account.

What happens when it is on, once for every batch of downloads
(`read_sign_in()` in `download.py`):

- Firefox, Chrome, Edge, Brave, Opera, Chromium and Vivaldi are tried in this
  order until one is found that is signed in to YouTube. Cancel stops the search
  before the next one.
- To read a browser's cookies, yt-dlp copies its **whole cookie database** into
  a temporary folder and deletes the copy straight afterwards. If the app is
  killed in between, the copy stays behind in the system's temporary folder
  (its name starts with `yt_dlp`).
- Of what it read, the app keeps only the cookies of `youtube.com`, which are
  the only ones yt-dlp's YouTube extractor uses. It keeps them in memory until
  the batch is done, does not write them to disk or to a log, and sends them
  only to YouTube. Anyone who had them could use YouTube as you.
- If no sign-in can be read, the downloads go on without one, the result says so,
  and the window switches the option off again.

The test suite never opens a real browser's cookies: a test that tries to fails
(`tests/conftest.py`).

### It can execute JavaScript fetched at runtime

Modern yt-dlp solves YouTube's n-signature and JSC challenges with JavaScript.
Normally those scripts come from the bundled `yt-dlp-ejs` package, installed via
the `yt-dlp[default]` extra in `requirements.txt`.

If that package is missing, `_default_remote_components()` (`download.py`) falls
back to `remote_components = ["ejs:github"]`, which makes yt-dlp **download and
execute solver JavaScript from the network at download time**. This is upstream
yt-dlp's documented design rather than something this project adds, but it is a
remote code execution surface and you should know it exists.

To avoid it, keep `yt-dlp[default]` installed. `describe_ejs_status()` reports
which mode you are in, and both the CLI banner and the GUI status bar show it at
startup.

### It installs updates from PyPI every time the GUI starts

Before the main window opens, `updater.py` runs pip in the app's virtual
environment to upgrade yt-dlp, everything in its `[default]` dependency tree,
and Pillow if it is installed. That is new third-party code, installed and then
imported **without asking each time**. You are trusting:

- **the package index pip is configured to use** — PyPI unless your pip
  configuration (`PIP_INDEX_URL`, `pip.conf`/`pip.ini`) says otherwise. Proxy
  and certificate settings come from the same place.
- **the maintainers of every package in the tree**, whose newest releases are
  installed without hash pinning. A compromised release would be picked up on
  the next start.
- **yt-dlp's nightly channel**, if that is what you installed. A pre-release
  yt-dlp is kept on nightly builds; every other package stays on final
  releases.

What limits the blast radius:

- The update checks with `pip install --dry-run` first and then installs exactly
  the versions that check chose (`--no-deps`, `name==version`). It never uses
  `--pre`, which would pull pre-releases of every package.
- **Wheels only** (`--only-binary=:all:`): no package is built from source, so
  no setup script or build backend from PyPI runs — not even while the check
  resolves metadata. A release without a wheel for your platform is skipped.
  (Rolling back may reinstall a previous version from source if that is how
  it was installed.)
- It only adds what the app needs: yt-dlp itself if it is missing, and whatever
  a new yt-dlp release newly requires. Pillow and yt-dlp's optional extras
  (`curl-cffi`, `deno`, `secretstorage`) are upgraded only when already
  installed.
- After installing, yt-dlp is imported in a separate process. If that fails, or
  pip stops part-way, the previous versions are reinstalled.
- It only modifies a **virtual environment**. A Python shared with other
  programs (the system interpreter, a conda base environment, a PEP 668 distro
  Python) is left alone: pip does not check other packages' requirements for
  these commands, so eager upgrades there could break them silently. It also
  skips packaged (frozen) builds and a yt-dlp installed from a VCS, a local
  path, or a direct URL.
- pip runs with `--no-input` and a closed stdin, so it cannot stop and wait for
  credentials. `PIP_TARGET`, `PIP_PREFIX`, `PIP_ROOT` and `PIP_USER` are
  removed from its environment, and an install that still lands outside the
  running Python (a `target=` in pip.ini) is reported, not claimed as done.

The Windows app does the same in its own virtual environment
(`%LOCALAPPDATA%\YT_Downloader\venv`). Its first start installs only the
wheels shipped in the app folder (`--no-index --isolated`), so nothing is
downloaded before the update check that follows it.

To turn it off, untick **Update yt-dlp & dependencies at startup** in the GUI,
start it with `--no-update`, or set `YT_DOWNLOADER_NO_UPDATE=1`. The last run's
pip output is kept in `update.log` in the app's data directory.

### The Windows app

- **Keep its folder where only you can write,** such as your user folder.
  Whoever can change the files in it (the launcher, the Python runtime, the
  wheels) runs code as you the next time you start the app, and a folder
  created at the root of `C:\` is writable by every account on the PC.
- **`YT Downloader.exe` is not code-signed.** SmartScreen may warn before the
  first start, and Windows 11 with Smart App Control on blocks it outright.
  Check where a copy came from before running it.

### Thumbnail fetching is SSRF-guarded

Video thumbnails are fetched over HTTP from URLs supplied by yt-dlp metadata.
`_is_safe_url()` (`gui.py`) rejects non-HTTP(S) schemes, `localhost`, and
loopback, private, reserved and link-local IP literals. The response is capped
at 5 MB and the request times out after 5 seconds.

Known limitation: the check inspects the URL host literal and does **not**
resolve DNS, so a hostname resolving to a private address would pass. The
fetched bytes are only ever handed to Pillow for display; they are never
executed or written to disk.

### Downloaded filenames

Output filenames come from the video title via yt-dlp's `%(title)s` template and
rely on yt-dlp's own sanitisation. The output directory is what the user typed,
with `~` and environment variables such as `%USERPROFILE%` expanded once
(`resolve_folder()` in `download.py`). It is never derived from remote content.
