# ytmp3

A small web form that turns a YouTube link into a tagged mp3 in the music library.

Paste or share a link and it reads the video details, prefills title, artists, album, year, track and disc numbers, genre (copied from the artist's existing tracks) and cover art, and shows where the file will be saved. MusicBrainz release choices load in the background. Confirm or edit, and it downloads the audio, converts it to mp3, writes ID3v2.3 tags with the cover, and saves it as `Album Artist/Album/NN Title.mp3`. Plex finds new files on its next scan.

## How it works

- **yt-dlp** reads the video and downloads the audio. Rebuild the image to update it.
- **MusicBrainz** supplies release candidates. The artist's own earliest official album comes first, then EPs and singles, then compilations. The YouTube details are always the last choice. If MusicBrainz is busy, the form keeps the YouTube details and offers to try again. Choices that arrive after you've edited the form never overwrite your edits.
- **Library folders** are matched ignoring case, so new tracks join existing artist and album folders. `/ \ : * ? " < > |` become `_`, and names are capped at 150 characters.
- **It never overwrites.** Rips run one at a time and write to a hidden temporary file first. If the file already exists, the rip is refused.

## Sharing a link from a phone

The form reads a link from `?url=` or anywhere in `?text=`, then starts the lookup on its own.

- **Firefox on Android:** install [HTTP Shortcuts](https://http-shortcuts.rmy.ch/) and create a browser shortcut that opens `http://SERVER-IP:8085/?text=` followed by a variable that accepts text shared into the app. With that variable set to receive shares, the shortcut appears in Android's share menu, and sharing a video from the YouTube app opens the form in Firefox.
- **Home screen icon:** open the form in Firefox and choose "Add to Home screen". The page provides an icon and app name.

## Security

The form has no login and is meant for a home network only. Don't expose it through a tunnel or reverse proxy.

- Only single-video YouTube links reach yt-dlp, after a `--` so they can't be read as options.
- Requests must be addressed to an IP or `localhost`, and the API refuses cross-site calls and non-JSON posts. That keeps other web pages, and DNS rebinding, from driving it.
- Cover images must be public https links. They're capped at 10 MB and read strictly as JPEG, PNG or WebP.
- Videos are capped at 20 minutes and 200 MB, request bodies at 64 KB, and the container at 512 MB of memory.
- Python packages are installed as root and the app runs as uid 1000, so it can't change its own code or packages.

## Deploy

[compose-service.yml](compose-service.yml) is the service entry for the stack's `docker-compose.yml`, indented to sit under `services:`. The container runs as uid 1000, matching the stack's `PUID=1000`.

To update, pull and rebuild from the compose folder:

```bash
cd /opt/compose/ytmp3 && git pull && cd .. && docker compose up -d --build ytmp3
```

To pick up new yt-dlp releases, rebuild without the cache on a schedule, for example weekly from cron:

```bash
cd /opt/compose && docker compose build --pull --no-cache ytmp3 && docker compose up -d ytmp3
```

## Local test

```bash
docker build -t ytmp3 .
```

```bash
docker run --rm -p 8085:8085 -v "$PWD/test-music:/music" ytmp3
```

Then open http://localhost:8085.
