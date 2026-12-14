"""Web form that rips a YouTube video to a tagged mp3 and files it in the music library."""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import mutagen
from mutagen.id3 import APIC, COMM, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK

MUSIC_ROOT = Path("/music")
PORT = 8085
USER_AGENT = "ytmp3/0.1 ( https://musicbrainz.org/doc/MusicBrainz_API )"
INDEX_HTML = (Path(__file__).parent / "index.html").read_bytes()

# Bracketed video-title noise like "(Official Video)" or "[Lyrics]"
TITLE_NOISE = re.compile(
    r"\s*[\(\[][^\)\]]*\b(official|lyrics?|audio|video|visuali[sz]er|hd|hq|4k)\b[^\)\]]*[\)\]]", re.I
)
FEATURING = re.compile(r"\s+(feat\.?|ft\.?|featuring)\s+.*$", re.I)


def yt_dlp(*args):
    return subprocess.run(["yt-dlp", "--no-playlist", "--quiet", "--no-warnings", *args],
                          check=True, capture_output=True, text=True).stdout


def upgrade_yt_dlp_daily():
    # YouTube changes often; the CLI is run per request so an upgrade applies without a restart
    while True:
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                        "--upgrade", "yt-dlp[default]"])
        time.sleep(24 * 60 * 60)


def credit(artist_credit):
    return "".join(c["name"] + c.get("joinphrase", "") for c in artist_credit)


def from_youtube(info):
    if info.get("track"):
        title = info["track"]
        artist = ", ".join(info.get("artists") or []) or info.get("artist") or info["channel"]
        album_artist = (info.get("album_artists") or info.get("artists") or [artist])[0]
    else:
        parts = re.split(r"\s+[-–—]\s+", TITLE_NOISE.sub("", info["title"]).strip(), maxsplit=1)
        artist, title = parts if len(parts) == 2 else (
            info["channel"].removesuffix(" - Topic").removesuffix("VEVO"), parts[0])
        album_artist = FEATURING.sub("", artist)
    year = info.get("release_year") or (info.get("release_date") or info.get("upload_date") or "")[:4]
    return {"source": "YouTube", "title": title, "artist": artist, "album_artist": album_artist,
            "album": info.get("album") or f"{title} - Single", "year": str(year or ""),
            "track": str(info.get("track_number") or 1), "track_total": "" if info.get("album") else "1",
            "disc": "1", "disc_total": "1", "cover": info["thumbnail"]}


def release_rank(recording, release, youtube_album):
    # Prefer the album YouTube named, then the artist's own earliest official album, single or EP
    group = release["release-group"]
    type_rank = {"Album": 0, "EP": 1, "Single": 2}.get(group.get("primary-type"), 3)
    compilation = bool(group.get("secondary-types")) or credit(
        release.get("artist-credit") or recording["artist-credit"]) != credit(recording["artist-credit"])
    return (release["title"].casefold() != youtube_album.casefold(), release.get("status") != "Official",
            compilation, type_rank, release.get("date") or "9999")


def musicbrainz_matches(title, artist, youtube_album):
    phrase = lambda text: re.sub(r'["\\]', "", text)  # Strip characters that break a quoted Lucene phrase
    base_title = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", title) or title  # "Song (2010 Version)" searches as "Song"
    query = f'recording:"{phrase(base_title)}" AND artist:"{phrase(artist)}"'
    request = urllib.request.Request(
        "https://musicbrainz.org/ws/2/recording?" + urllib.parse.urlencode({"query": query, "fmt": "json", "limit": 100}),
        headers={"User-Agent": USER_AGENT})
    for attempt in range(6):  # MusicBrainz often answers 503 when busy; it allows about one request a second
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                recordings = json.load(response)["recordings"]
            break
        except urllib.error.HTTPError as error:
            if error.code != 503 or attempt == 5:
                raise
            time.sleep(1.2)
    candidates = [
        (recording, release)
        for recording in recordings
        if recording["score"] >= 90
        for release in recording.get("releases", [])
    ]
    candidates.sort(key=lambda pair: release_rank(*pair, youtube_album))
    matches, seen_groups = [], set()
    for recording, release in candidates:
        group = release["release-group"]
        if group["id"] in seen_groups:
            continue
        seen_groups.add(group["id"])
        medium = release["media"][0]
        album = release["title"] + (" - Single" if group.get("primary-type") == "Single" else "")
        matches.append({
            "source": " · ".join(filter(None, [group.get("primary-type"), *group.get("secondary-types", [])])),
            "title": recording["title"], "artist": credit(recording["artist-credit"]),
            "album_artist": credit(release.get("artist-credit") or recording["artist-credit"]),
            "album": album, "year": (release.get("date") or "")[:4],
            "track": str(medium.get("track-offset", 0) + 1), "track_total": str(medium["track-count"]),
            "disc": str(medium["position"]), "disc_total": str(release.get("count") or 1),
            "cover": f"https://coverartarchive.org/release-group/{group['id']}/front-500",
        })
    return matches[:5]


def existing_name(parent, name):
    # Reuse a folder that differs only in case, so "Florence + The Machine" joins "Florence + the Machine"
    if parent.is_dir():
        for child in parent.iterdir():
            if child.is_dir() and child.name.casefold() == name.casefold():
                return child.name
    return name


def safe_name(name):
    return re.sub(r'[\\/:*?"<>|]', "_", " ".join(name.split())).rstrip(". ")


def destination(form):
    artist_dir = MUSIC_ROOT / existing_name(MUSIC_ROOT, safe_name(form["album_artist"] or form["artist"]))
    album_dir = artist_dir / existing_name(artist_dir, safe_name(form["album"]))
    track, disc = int(form["track"] or 0), int(form["disc"] or 1)
    multi_disc = disc > 1 or int(form["disc_total"] or 1) > 1
    prefix = (f"{disc}-{track:02d} " if multi_disc else f"{track:02d} ") if track else ""
    return album_dir / f"{safe_name(prefix + form['title'])}.mp3"


def library_genre(artist):
    # Copy the genre from a track already filed under this artist
    artist_dir = MUSIC_ROOT / existing_name(MUSIC_ROOT, safe_name(artist))
    for path in list(artist_dir.rglob("*.mp3"))[:10] if artist_dir.is_dir() else []:
        try:
            genre = ((mutagen.File(path, easy=True) or {}).get("genre") or [""])[0]
        except mutagen.MutagenError:  # an unreadable file shouldn't block the lookup
            continue
        if genre:
            return genre
    return ""


def lookup(url):
    info = json.loads(yt_dlp("--dump-single-json", url))
    youtube = from_youtube(info)
    try:
        matches = musicbrainz_matches(youtube["title"], youtube["album_artist"], info.get("album") or "")
        warning = "" if matches else "No MusicBrainz match; using YouTube details."
    except Exception as error:
        matches, warning = [], f"MusicBrainz lookup failed ({error}); using YouTube details."
    choices = [*matches, youtube]
    return {"url": info["webpage_url"], "warning": warning, "choices": choices,
            "genre": library_genre(choices[0]["album_artist"]),
            "video": {key: info.get(key) for key in ("title", "channel", "duration_string", "thumbnail")}}


def preview(form):
    path = destination(form)
    return {"path": str(path), "artist_exists": path.parent.parent.is_dir(),
            "album_exists": path.parent.is_dir(), "file_exists": path.exists()}


def cover_jpeg(url, workdir):
    source, cropped = workdir / "cover-source", workdir / "cover.jpg"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            source.write_bytes(response.read())
    except urllib.error.URLError as error:
        raise RuntimeError(f"Couldn't download the cover image ({error})") from error
    subprocess.run(["ffmpeg", "-v", "error", "-i", source, "-vf", "crop='min(iw,ih)':'min(iw,ih)'",
                    "-frames:v", "1", "-q:v", "2", cropped], check=True, capture_output=True, text=True)
    return cropped.read_bytes()


def number_pair(number, total):
    return f"{number}/{total}" if total else number


def write_tags(mp3, form, cover):
    tags = ID3()
    tags.add(TIT2(encoding=3, text=form["title"]))
    tags.add(TPE1(encoding=3, text=form["artist"]))
    tags.add(TPE2(encoding=3, text=form["album_artist"] or form["artist"]))
    tags.add(TALB(encoding=3, text=form["album"]))
    for frame, value in ((TDRC, form["year"]), (TCON, form["genre"]),
                         (TRCK, form["track"] and number_pair(form["track"], form["track_total"])),
                         (TPOS, form["disc"] and number_pair(form["disc"], form["disc_total"]))):
        if value:
            tags.add(frame(encoding=3, text=value))
    tags.add(COMM(encoding=3, lang="eng", desc="Source", text=form["url"]))
    if cover:
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover))
    tags.save(mp3, v2_version=3)  # ID3v2.3 for the widest player support


def rip(form):
    path = destination(form)
    if path.exists():
        raise FileExistsError(f"{path} already exists")
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        yt_dlp("--format", "bestaudio/best", "--extract-audio", "--audio-format", "mp3",
               "--audio-quality", "0", "--output", str(workdir / "audio.%(ext)s"), form["url"])
        mp3 = workdir / "audio.mp3"
        write_tags(mp3, form, cover_jpeg(form["cover"], workdir) if form["cover"] else None)
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(mp3, path)  # copyfile, not move: the NTFS library can't take copied permissions
    return {"path": str(path)}


def artist_names():
    return sorted((p.name for p in MUSIC_ROOT.iterdir() if p.is_dir()), key=str.casefold)


def album_names(artist):
    artist_dir = MUSIC_ROOT / existing_name(MUSIC_ROOT, safe_name(artist))
    return sorted(p.name for p in artist_dir.iterdir() if p.is_dir()) if artist_dir.is_dir() else []


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        routes = {
            "/api/lookup": lambda: lookup(query["url"]),
            "/api/artists": artist_names,
            "/api/albums": lambda: album_names(query["artist"]),
        }
        if url.path == "/":
            self.respond(200, INDEX_HTML, "text/html; charset=utf-8")
        elif url.path in routes:
            self.respond_json(routes[url.path])
        else:
            self.respond(404, b"Not found", "text/plain")

    def do_POST(self):
        form = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        routes = {"/api/preview": preview, "/api/rip": rip}
        if self.path in routes:
            self.respond_json(lambda: routes[self.path](form))
        else:
            self.respond(404, b"Not found", "text/plain")

    def respond_json(self, handler):
        try:
            status, body = 200, handler()
        except FileExistsError as error:
            status, body = 409, {"error": str(error)}
        except subprocess.CalledProcessError as error:
            status, body = 502, {"error": error.stderr.strip() or str(error)}
        except Exception as error:
            traceback.print_exc()
            status, body = 500, {"error": f"{type(error).__name__}: {error}"}
        self.respond(status, json.dumps(body).encode(), "application/json")

    def respond(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    threading.Thread(target=upgrade_yt_dlp_daily, daemon=True).start()
    print(f"Listening on :{PORT}, library at {MUSIC_ROOT}", flush=True)
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()
