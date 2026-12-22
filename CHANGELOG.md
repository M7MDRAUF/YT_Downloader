# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.0] - Unreleased

**Files have other names now, and files saved by 1.0.0 are not recognised** (see
*Changed*).

Tried on Windows 11 (x64), and on YouTube itself with one public video and no
sign-in: MP4, MP3, English and Arabic subtitles. Half a minute of a real live
stream was recorded and stopped. The Windows app was built and
passed its first-start check on the same computer. On Linux only the tests of
whole downloads ran, in WSL with Python 3.14. **Not tried yet:** the window on
Linux, macOS, Windows on ARM64, the sign-in with a real account, a screen that is
really set to more than 100%, and this version's workflows on GitHub, a release
included.

### Added

- **A Windows app that needs nothing installed.** Python, ffmpeg and Deno are in
  the folder (on ARM64 only Python). The first start sets it up in about 10
  seconds without downloading anything. If its Python environment breaks, the
  next start rebuilds it.
- **yt-dlp updates itself** each time the window opens, together with everything
  it depends on, at the versions the yt-dlp team tested. The check and the
  download can be skipped. An update that does not work is undone and held back
  until there is a newer one. A new version of the app tries it once more. An
  update that was interrupted is repaired at the next start. A checkbox,
  `--no-update` or `YT_DOWNLOADER_NO_UPDATE=1` switches updates off.
- **A line in the window when there is a newer version of the app.** It asks
  GitHub once a day at most, and not when updates are off. The window also shows
  the versions of the app and of yt-dlp.
- **A result for every video**: saved, already there, unavailable or failed, with
  the reason. The history names each video that a playlist is missing.
- **Retry failed** runs only what failed; of a playlist, only those videos.
- **Live streams are recorded** until they end or you press Cancel. Stopping keeps
  the recording, and so does closing the window. It has "live" in its name, and
  no recording replaces another. When one ends by itself, the app cannot tell a
  finished stream from a lost connection, and says so. After a crash or a power
  cut the recording is left as a `.part` file. In a playlist or channel, a stream
  that is live right now is left out, and named.
- **Best MP4** (`-f mp4`), for players that cannot show an MKV. If it is H.264, it
  is saved as `Title [video id] 1080p H264.mp4`, beside the file of Best Quality.
- **An option to use your browser's YouTube sign-in**, for videos that need one.
  It is off. If YouTube asks for a sign-in, the window asks you. On Windows it
  works with Firefox only. Read [SECURITY.md](SECURITY.md) first: YouTube can ban
  an account for it.
- **A question before a whole playlist is downloaded**, if you did not tick
  *Download Playlist*, and before a channel is downloaded in any case. The command
  refuses both without `--playlist`.
- **What is missing is named.** Without ffmpeg or Deno, the window says so when
  it opens, and how to install it.
- **Options for the command:** `-o`, `-f`, `--subtitles`, `--sponsorblock`,
  `--playlist`, `--prefer-direct` and `--use-cookies`. Before, it had none.
- **Keys:** Enter in the link box starts the download, Shift+Enter begins a new
  line, Tab leaves the box, and Enter on a history entry opens its folder. Ctrl+C,
  Ctrl+V and the like also work with an Arabic keyboard layout.
- An icon for the app.
- For contributors: tests that download with the real yt-dlp from a stand-in for
  YouTube, tests with real windows, CI that also builds and starts the Windows
  app, a workflow that drafts releases, `CONTRIBUTING.md`, `SECURITY.md`,
  `GLOSSARY.md`, and Dependabot and pre-commit settings.

### Changed

- **File names** are `Title [video id] 1080p.mp4` and `Title [video id].mp3`, not
  just `Title.mp4`. A video that 1.0.0 saved is downloaded again, beside the old
  file.
- **A new version of the Windows app sets up its Python environment again** at its
  first start, with the yt-dlp it came with. The update check that follows brings
  the newest one; without internet, or after Skip, that waits for a later start.
- **Best Quality is the highest resolution there is**, as an MKV if it does not
  belong in an MP4. It used to take only MP4s, and so could save a 4K video in
  1080p without a word.
- **Playlists are downloaded in full.** They used to end at 200 videos and be
  called complete. Only a YouTube Mix, which never ends, still stops there, and
  the app says so.
- **Prefer direct HTTP formats** no longer goes before the resolution.
- **The link box** takes links with words, brackets or Arabic punctuation around
  them, and two links on one line. *Paste* adds to what is there. A copied link is
  pasted by itself only once. After a run, only finished links leave the box.
- **The window** always shows all of its buttons, on small screens too. It is
  drawn for the scale of the screen instead of being stretched, and buttons and
  fields are easier to see.
- **Clearing the history, and closing the window during a download, ask first.**
- **Errors are explained**: what to do about a sign-in, a private video, too many
  requests, or a change at YouTube.
- **The command can be used in scripts.** It no longer asks questions outside a
  terminal, checks for ffmpeg first, and ends with `1` if anything failed and
  `130` after Ctrl+C, which used to be `0`.
- yt-dlp 2026.12.6 is the oldest version that is installed now. Older ones cannot
  handle YouTube's current player.
- For contributors: the window and the command share `engine.py`; start-up,
  updates, colours and the version have modules of their own. The project can be
  installed with `pip install .`. CI checks formatting, types, security and dead
  code, and Python 3.14.

### Fixed

- **Every download failed with `KeyError('main')`.** The app asked for a variant of
  YouTube's player that no longer exists for current players.
- **Two videos with the same title:** the second was never saved, but reported as
  complete, and so was one video in a second quality. An MP3 replaced the one
  with the same title.
- **Videos with a piece missing were reported as complete**, after an error in the
  middle or when a cancelled download was started again.
- **A connection slower than 100 KB/s** made every download fail.
- **One deleted or private video** ended the whole playlist.
- **Subtitles that could not be fetched** cost the video as well. Now it is saved,
  with a warning. A SponsorBlock that does not answer is a warning too.
- **Subtitles such as `en-US` or `ar-EG`** were not found.
- **Upright videos** were measured by their height: a 1080x1920 video did not count
  as 1080p, and was saved smaller.
- **Cancel** did not stop the look-up of a video, nor a running ffmpeg.
- **A link to a channel** looked up every one of its videos, although playlists
  were switched off.
- **A failure was only counted**, as in *All 1 download(s) failed*, without the
  reason.
- **An address that expires** during a long download is looked up again, and the
  download goes on.
- **A virus scanner** that has a finished file open for a moment no longer makes
  the download fail.
- **`~` and `%USERPROFILE%` in the save folder** made a folder of that very name.
- **Open Folder** opened what the box said by then, not where the files were saved.
- **The app could become unusable** until it was restarted, with the Download
  button grey, after a save folder that could not be created.
- **ffmpeg could go on running** after the app was closed.
- **The exported history** showed Arabic titles as garbage in Excel, and an export
  that could not be written failed without a message.
- **The command crashed on titles** in Arabic, Chinese or with emoji when its output
  went to a file.
- `pip install .` and the commands it provides did not work.
- *Already Running* appeared when the app could not write to its data folder.
- Settings and history could be empty after a power cut.

### Security

- **The app no longer opens your browsers' cookies unless you switch it on.** It
  used to do so for every download, and gave yt-dlp the cookies of all websites.
  With the option on, only those of `youtube.com` are kept, and nothing is written
  to disk.
- **Thumbnails** are only opened as JPEG, PNG or WebP, and an address that a server
  redirects to is checked like the first one.
- **Open Folder** cannot start a program that has the same name as the folder.
- **Exported history:** a title that begins like a formula stays text in a
  spreadsheet.

## [1.0.0]

Initial release: dark-themed tkinter GUI over yt-dlp, quality presets, playlist
support, SponsorBlock, EN/AR subtitles, browser-cookie auth, download history,
and a minimal CLI.
