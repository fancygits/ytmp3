# ytmp3

A small web form that turns a YouTube link into a tagged mp3 in the music library.

Paste a link and it reads the video details, looks the track up on MusicBrainz, and prefills title, artists, album, year, track and disc numbers, genre (copied from the artist's existing tracks) and cover art. It also shows where the file will be saved. Confirm or edit, and it downloads the audio, converts it to mp3, writes ID3v2.3 tags with the cover, and saves it as `Album Artist/Album/NN Title.mp3`. Plex finds new files through its folder watching or, at the latest, its nightly scan.

## How it works

- **yt-dlp** reads the video and downloads the audio. It runs as a command per request and upgrades itself daily, so YouTube changes are picked up without a restart.
- **MusicBrainz** supplies release candidates. The artist's own earliest official album comes first, then EPs and singles, then compilations. The YouTube details are always the last choice.
- **Library folders** are matched ignoring case, so new tracks join existing artist and album folders. `/ \ : * ? " < > |` become `_`.
- **It never overwrites.** If the file already exists, the form says so and the rip is refused.

## Configuration

Mount the library at `/music`. The form listens on port 8085.

## Deploy

[compose-service.yml](compose-service.yml) is the service entry for the stack's `docker-compose.yml`, indented to sit under `services:`. The container runs as uid 1000, matching the stack's `PUID=1000`.

To update, pull and rebuild from the compose folder:

```bash
cd /opt/compose/ytmp3 && git pull && cd .. && docker compose up -d --build ytmp3
```

## Local test

```bash
docker build -t ytmp3 .
```

```bash
docker run --rm -p 8085:8085 -v "$PWD/test-music:/music" ytmp3
```

Then open http://localhost:8085.
