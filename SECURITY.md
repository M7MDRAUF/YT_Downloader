# Security Policy

## Supported versions

Only the latest release and the `main` branch receive security fixes.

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

### It runs JavaScript from YouTube

To work out the addresses of a video, yt-dlp usually has to run YouTube's own
player script. It fetches that script from youtube.com and runs it in Deno,
together with solver scripts of its own. This is how yt-dlp works; the app only
tells it where Deno is.

- yt-dlp starts Deno without any permissions and with `--no-prompt`, so the
  script can neither read your files nor use the network.
- The solver scripts come from the package `yt-dlp-ejs`. `requirements.txt`
  installs it (`yt-dlp[default]`), and the startup update puts it back if it is
  missing.
- Only without that package does `_default_remote_components()` (`download.py`)
  allow yt-dlp to **download the solver scripts** from the
  [GitHub releases of yt-dlp-ejs](https://github.com/yt-dlp/ejs), and packages
  for them from npm. Which it is, *EJS solver: bundled* or *remote*, is in the
  first lines of the command, and in the status line of the window at startup
  unless a tool is missing.

### It installs updates from PyPI every time the GUI starts

Before the main window opens, `updater.py` uses pip to update yt-dlp and
everything in its `[default]` dependency tree in the app's virtual environment,
and also Pillow, Deno, curl-cffi and SecretStorage if they are installed there.
That is new third-party code, installed and then run **without asking each
time**. You are trusting:

- **the package index pip is configured to use.** That is PyPI unless your pip
  configuration (`PIP_INDEX_URL`, `pip.conf`/`pip.ini`) says otherwise. Proxy
  and certificate settings come from the same place.
- **the maintainers of these packages.** yt-dlp and Pillow are updated to their
  newest release. The others get the exact versions that the yt-dlp release
  names in its `pin` extra, so a new release of one of them arrives only once
  the yt-dlp team has taken it up. If those versions cannot be had for your
  computer, the newest ones that yt-dlp allows are taken instead.
- **yt-dlp's nightly channel**, if that is what you installed. Every other
  package stays on final releases.

An update has three steps:

1. **Check:** `pip install --dry-run` finds out what is new and installs
   nothing.
2. **Download:** `pip download` fetches exactly these versions into a temporary
   folder. This step and the one before can be skipped.
3. **Install:** pip installs those files without using the network
   (`--no-index --no-deps`). Then a separate process tries the new yt-dlp with
   the app's own options and downloads a small file from a server on
   `127.0.0.1`, which runs only for this test. Nothing leaves your computer. If
   the test fails, or pip stops part-way, the previous versions are put back.

What keeps the risk down:

- **Wheels only** (`--only-binary=:all:`): no package is built from source, so
  no setup script from PyPI runs, not even during the check. A release without
  a wheel for your platform is left out. (Only a rollback may build a previous
  version from source, if there is no wheel of it.)
- The app never uses `--pre`, which would bring pre-releases of every package.
- Nothing is added but yt-dlp itself, if it is missing, and what it requires.
- Previous versions come back from the wheels that earlier updates left in the
  environment (`yt-downloader-wheels`), or from the ones the Windows app came
  with. PyPI is only asked for what is not there.
- pip and the test run with `-P`, so a file such as `pip.py` in the folder that
  the app was started from is not run.
- Only a **virtual environment** is changed. A Python shared with other programs
  (the system's, a conda base environment) is left alone, because pip does not
  check with these commands whether other programs still get along with the new
  versions. A yt-dlp installed from a repository, a local path or a direct URL
  is left alone too.
- pip runs with `--no-input` and a closed stdin, so it cannot stop and wait for
  a password. `PIP_TARGET`, `PIP_PREFIX`, `PIP_ROOT` and `PIP_USER` have no
  effect on it, and an install that still lands outside the running Python (a
  `target=` in pip.ini) is reported, not claimed as done.

The Windows app does the same in its own environment
(`%LOCALAPPDATA%\YT_Downloader\venv`). Its first start installs only the wheels
shipped in the app's folder (`--no-index --isolated`) and downloads nothing.

To turn updates off, untick **Update yt-dlp & dependencies at startup** in the
GUI, start it with `--no-update`, or set `YT_DOWNLOADER_NO_UPDATE=1`. The last
run's pip output is in `update.log` in the app's data folder.

### Other servers it asks

**GitHub, for new versions of the app.** While automatic updates are switched on, the window asks
`https://api.github.com/repos/M7MDRAUF/YT_Downloader/releases/latest` which
release is the newest, at most once a day (`newer_app_release()` in
`updater.py`). The request says nothing about you or about the version you have,
but like any server GitHub sees your IP address. The answer is kept in
`app-release.json` in the data folder.

Nothing is downloaded or installed. If there is a newer version, the window
shows a link to it, and only a page of this project is accepted as its address.
Switching automatic updates off stops the question too.

**SponsorBlock, if you want sponsor segments removed.** yt-dlp then asks
`https://sponsor.ajay.app` for them. It sends the first four characters of a
hash of the video's ID, and not the ID itself.

### The Windows app

- **Keep its folder where only you can write,** such as your user folder.
  Whoever can change the files in it (the launcher, the Python runtime, the
  wheels, ffmpeg) runs code as you the next time you start the app, and a folder
  created at the root of `C:\` is writable by every account on the PC.
- **`YT Downloader.exe` is not code-signed.** SmartScreen may warn before the
  first start, and Windows 11 with Smart App Control on blocks it outright.
  Check where a copy came from before running it.
- **How to check a copy:** the `.sha256` file beside the zip shows that the
  download is complete. It does not show who made it, since whoever could
  replace one could replace both. For that, GitHub signs a statement that this
  repository's workflow built the zip.
  `gh attestation verify <the zip> --repo M7MDRAUF/YT_Downloader` checks it.
- **What it brings:** Python, the ffmpeg build of
  [gyan.dev](https://www.gyan.dev/ffmpeg/builds/), whose SHA-256 is fixed in
  `windows/build_exe.py`, and Deno as a wheel from PyPI.
  [THIRD-PARTY-NOTICES.txt](https://github.com/M7MDRAUF/YT_Downloader/blob/main/windows/THIRD-PARTY-NOTICES.txt),
  which is in the app's folder too, has the versions and licences.
- **Python and ffmpeg change only with a new version of the app.** Deno is
  updated together with yt-dlp, but a security hole in the other two stays open
  until you install a newer app. ffmpeg reads files that come from YouTube.

### Thumbnail fetching is SSRF-guarded

If Pillow is installed, the window shows a video's thumbnail, whose address
comes from yt-dlp. `_is_safe_url()` (`gui.py`) refuses anything but HTTP(S),
`localhost`, and loopback, private, reserved and link-local IP addresses. An
address that the server redirects to has to pass the same check. No more than
5 MB are read, and the request times out after 5 seconds.

Pillow may only open the picture as a JPEG, PNG or WebP, which is what YouTube
sends, and not as one of the many other formats it knows. The picture is never
written to disk.

### Names that come from YouTube

File names are made from the video's title and ID
(`Title [id] 1080p.mp4`) and rely on yt-dlp to remove what does not belong in a
file name. The folder is what the user typed, with `~` and environment variables
such as `%USERPROFILE%` expanded once (`resolve_folder()` in `download.py`). It
is never derived from remote content.

In an exported history, a title that begins like a formula (`=`, `+`, `-`, `@`)
gets an apostrophe in front, so that a spreadsheet shows it and does not run it.

## Known limits

- **A bad release can reach you.** Updates are chosen by version number, not by
  a hash recorded beforehand. If a release of yt-dlp itself is compromised, the
  next start of the GUI installs it. The self-test finds a broken release, not
  a malicious one.
- **"Up to date" can be wrong.** If the package index answers with an error page
  (a captive portal, a proxy that refuses access), pip keeps the installed
  versions and reports no error. A lost connection is noticed.
- **The thumbnail check does not look up names.** A host name that leads to a
  private address passes. The answer is only ever tried as a picture.
- **The Windows app does not update itself.** It only says that there is a newer
  version, and says nothing while automatic updates are off.
- **The sign-in is tested with made-up cookies only,** not yet with a real
  account.
