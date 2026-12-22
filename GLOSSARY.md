# Glossary

The words the app, its code and its documentation use, each for one thing.

**Saved**: downloaded in this run, and the finished file is on disk.

**Already there**: the finished file was on disk before this run, so nothing
was downloaded.

**Unavailable**: a video of a playlist that is private, deleted, for members
only or blocked in this country. Trying again gives the same answer. So is a
stream that is live right now: it would have no end. It does not count as a
failure of the playlist.

**Failed**: not saved, for a reason that may be gone on the next attempt. A
single link that is private counts as failed too, since nothing came of it.

**Playlist**: a list of videos with an end. A channel, or one tab of it, is
treated as one, but the window asks before it downloads a channel even when
playlists are switched on.

**Mix**: a list that YouTube makes up while it is being read (`list=RD...`). It
has no end, so the app stops after the first 200 videos.

**Recording**: what was saved of a live stream, from the start of the download
until the stream ended or the user stopped it. It counts as saved, although it is
not the whole video, and has "live" in its name.

**Queue**: the links in the URL box, downloaded one after the other in one run.

**Dependency update**: newer versions of yt-dlp and the other Python packages,
which the app installs by itself when it starts. The app stays the same.

**Held back**: a dependency update that failed its self-test after installing.
The app has undone it and waits for a newer one. A new version of the app tries
it once more.

**New version**: a newer release of the app itself, to be downloaded by the
user.

**Sign-in cookies**: what a browser keeps to stay signed in to YouTube. Whoever
has them can act as that account.
