"""Web form that rips a YouTube video to a tagged mp3 and files it in the music library."""

import ipaddress
import json
import re
import shutil
import socket
import subprocess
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
from yt_dlp.version import __version__ as YT_DLP_VERSION

MUSIC_ROOT = Path("/music")
VERSION = (Path(__file__).parent / "version").read_text().strip()  # commit hash written by the Docker build
PORT = 8085
USER_AGENT = "ytmp3/0.1 ( https://musicbrainz.org/doc/MusicBrainz_API )"
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
MAX_SECONDS = 20 * 60
MAX_COVER_BYTES = 10_000_000
MAX_BODY_BYTES = 64_000
RIP_LOCK = threading.Lock()  # One rip at a time, so the exists check and the write can't race
STATIC_FILES = {
    path: ((Path(__file__).parent / name).read_bytes(), content_type)
    for path, name, content_type in [
        ("/", "index.html", "text/html; charset=utf-8"),
        ("/manifest.webmanifest", "manifest.webmanifest", "application/manifest+json"),
        ("/icon.png", "icon.png", "image/png"),
    ]
}

# Bracketed video-title noise like "(Official Video)" or "[Lyrics]"
TITLE_NOISE = re.compile(
    r"\s*[\(\[][^\)\]]*\b(official|lyrics?|audio|video|visuali[sz]er|hd|hq|4k)\b[^\)\]]*[\)\]]", re.I
)
FEATURING = re.compile(r"\s+(feat\.?|ft\.?|featuring)\s+.*$", re.I)
# Channel-name endings like "EminemMusic", "TaylorSwiftVEVO" or "Drake - Topic"
CHANNEL_SUFFIX = re.compile(r"(\s*(- Topic|VEVO|Official|Music))+$")


def youtube_url(url):
    # Only single-video YouTube links reach yt-dlp, so a pasted value can't become an option, fetch another
    # site, or make yt-dlp walk a whole playlist or channel
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or parts.hostname not in YOUTUBE_HOSTS:
        raise ValueError("Paste a YouTube or YouTube Music link")
    single_video = (len(parts.path) > 1 if parts.hostname == "youtu.be"
                    else parts.path == "/watch" and "v" in urllib.parse.parse_qs(parts.query)
                    or re.fullmatch(r"/(shorts|live|embed)/[\w-]+", parts.path))
    if not single_video:
        raise ValueError("Paste a link to a single video, not a playlist or channel")
    return url


def yt_dlp(*options, url, timeout):
    return subprocess.run(["yt-dlp", "--no-playlist", "--quiet", "--no-warnings", *options, "--", youtube_url(url)],
                          check=True, capture_output=True, text=True, timeout=timeout).stdout


def credit(artist_credit):
    return "".join(c["name"] + c.get("joinphrase", "") for c in artist_credit)


def channel_artist(channel):
    # Prefer an existing artist folder that matches ignoring case, spaces and punctuation, so "TaylorSwiftVEVO"
    # becomes "Taylor Swift"
    name = CHANNEL_SUFFIX.sub("", channel)
    key = lambda text: re.sub(r"[\W_]", "", text).casefold()
    return next((folder for folder in artist_names() if key(folder) == key(name)), name)


def from_youtube(info):
    channel = info.get("channel") or info.get("uploader") or ""
    if info.get("track"):
        title = info["track"]
        artist = ", ".join(info.get("artists") or []) or info.get("artist") or channel
        album_artist = (info.get("album_artists") or info.get("artists") or [artist])[0]
    else:
        parts = re.split(r"\s+[-–—]\s+", TITLE_NOISE.sub("", info["title"]).strip(), maxsplit=1)
        artist, title = parts if len(parts) == 2 else (channel_artist(channel), parts[0])
        album_artist = FEATURING.sub("", artist)
    year = info.get("release_year") or (info.get("release_date") or info.get("upload_date") or "")[:4]
    return {"source": "YouTube", "title": title, "artist": artist, "album_artist": album_artist,
            "album": info.get("album") or f"{title} - Single", "year": str(year or ""),
            "track": str(info.get("track_number") or 1), "track_total": "" if info.get("album") else "1",
            "disc": "1", "disc_total": "1", "cover": info.get("thumbnail") or ""}


def release_rank(recording, release, artist, youtube_album):
    # Prefer the exact artist searched for, then the album YouTube named, then the artist's own earliest official
    # album, single or EP. Lead artists are compared, so a featured artist doesn't make an album look like a compilation.
    group = release["release-group"]
    lead = recording["artist-credit"][0]
    type_rank = {"Album": 0, "EP": 1, "Single": 2}.get(group.get("primary-type"), 3)
    compilation = bool(group.get("secondary-types")) or (
        (release.get("artist-credit") or recording["artist-credit"])[0]["artist"]["id"] != lead["artist"]["id"])
    return (lead["name"].casefold() != artist.casefold(), release["title"].casefold() != youtube_album.casefold(),
            release.get("status") != "Official", compilation, type_rank, release.get("date") or "9999")


def musicbrainz_matches(title, artist, youtube_album):
    phrase = lambda text: re.sub(r'["\\]', "", text)  # Strip characters that break a quoted Lucene phrase
    base_title = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", title) or title  # "Song (2010 Version)" searches as "Song"
    query = f'recording:"{phrase(base_title)}" AND artist:"{phrase(artist)}"'
    request = urllib.request.Request(
        "https://musicbrainz.org/ws/2/recording?" + urllib.parse.urlencode({"query": query, "fmt": "json", "limit": 100}),
        headers={"User-Agent": USER_AGENT})
    for attempt in range(3):  # MusicBrainz is often slow or answers 503 when busy; it allows one request a second
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                recordings = json.load(response)["recordings"]
            break
        except (urllib.error.URLError, TimeoutError) as error:
            if getattr(error, "code", 503) != 503 or attempt == 2:
                raise
            time.sleep(1.5)
    candidates = [
        (recording, release)
        for recording in recordings
        if recording["score"] >= 90
        for release in recording.get("releases", [])
    ]
    candidates.sort(key=lambda pair: release_rank(*pair, artist, youtube_album))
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
    # NTFS-safe, never hidden or empty, and well under the 255-character name limit
    return re.sub(r'[\\/:*?"<>|]', "_", " ".join(name.split()))[:150].strip(". ") or "Unknown"


def whole_number(form, field):
    value = form[field].strip()
    if value and not re.fullmatch(r"[0-9]{1,4}", value):
        raise ValueError(f"{field.replace('_', ' ').capitalize()} must be a whole number")
    return int(value or 0)


def destination(form):
    numbers = {field: whole_number(form, field) for field in ("track", "track_total", "disc", "disc_total")}
    track, disc = numbers["track"], numbers["disc"] or 1
    multi_disc = disc > 1 or numbers["disc_total"] > 1
    prefix = (f"{disc}-{track:02d} " if multi_disc else f"{track:02d} ") if track else ""
    artist_dir = MUSIC_ROOT / existing_name(MUSIC_ROOT, safe_name(form["album_artist"] or form["artist"]))
    album_dir = artist_dir / existing_name(artist_dir, safe_name(form["album"]))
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
    info = json.loads(yt_dlp("--dump-single-json", url=url, timeout=60))
    if (info.get("duration") or 0) > MAX_SECONDS:
        raise ValueError(f"Videos over {MAX_SECONDS // 60} minutes aren't supported")
    youtube = from_youtube(info)
    return {"url": info["webpage_url"], "youtube": youtube, "genre": library_genre(youtube["album_artist"]),
            "video": {key: info.get(key) for key in ("title", "channel", "duration_string", "thumbnail")}}


def preview(form):
    path = destination(form)
    return {"path": str(path), "artist_exists": path.parent.parent.is_dir(),
            "album_exists": path.parent.is_dir(), "file_exists": path.exists()}


def check_public_https(url):
    # Covers come from the internet only, never from the LAN or the Docker network
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("The cover must be an https link")
    try:
        addresses = socket.getaddrinfo(parts.hostname, 443)
    except socket.gaierror as error:
        raise ValueError(f"Couldn't find the cover image's server ({error})") from error
    if not all(ipaddress.ip_address(address[4][0]).is_global for address in addresses):
        raise ValueError("The cover link points to a private address")


class PublicRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        check_public_https(newurl)
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def image_demuxer(data):
    # Name the format so ffmpeg reads the download only as an image, never as a playlist or other media
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg_pipe"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png_pipe"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp_pipe"
    raise ValueError("The cover must be a JPEG, PNG or WebP image")


def cover_jpeg(url):
    check_public_https(url)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.build_opener(PublicRedirects).open(request, timeout=15) as response:
            data = response.read(MAX_COVER_BYTES + 1)
    except (urllib.error.URLError, TimeoutError) as error:
        raise ValueError(f"Couldn't download the cover image ({error})") from error
    if len(data) > MAX_COVER_BYTES:
        raise ValueError(f"The cover image is over {MAX_COVER_BYTES // 1_000_000} MB")
    try:
        return subprocess.run(["ffmpeg", "-v", "error", "-f", image_demuxer(data), "-i", "pipe:0",
                               "-vf", "crop='min(iw,ih)':'min(iw,ih)'", "-frames:v", "1", "-q:v", "2",
                               "-f", "mjpeg", "pipe:1"], input=data, check=True, capture_output=True).stdout
    except subprocess.CalledProcessError as error:
        raise ValueError("Couldn't read the cover image") from error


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
    youtube_url(form["url"])
    path = destination(form)
    if form["year"] and not re.fullmatch(r"[0-9]{4}", form["year"]):
        raise ValueError("Year must be four digits")
    with RIP_LOCK, tempfile.TemporaryDirectory() as tmp:
        if path.exists():
            raise FileExistsError(f"{path} already exists")
        cover = cover_jpeg(form["cover"]) if form["cover"] else None
        mp3 = Path(tmp, "audio.mp3")
        yt_dlp("--format", "bestaudio/best", "--max-filesize", "200M", "--match-filter", f"duration<={MAX_SECONDS}",
               "--extract-audio", "--audio-format", "mp3", "--audio-quality", "0",
               "--output", str(Path(tmp, "audio.%(ext)s")), url=form["url"], timeout=600)
        if not mp3.exists():  # yt-dlp skips, without failing, videos over the length or size limits
            raise ValueError(f"Nothing was downloaded. Videos must be under {MAX_SECONDS // 60} minutes and 200 MB.")
        write_tags(mp3, form, cover)
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(f".{path.name}.part")  # hidden from Plex until complete
        try:
            shutil.copyfile(mp3, partial)  # copyfile, not move: the NTFS library can't take copied permissions
            partial.rename(path)
        finally:
            partial.unlink(missing_ok=True)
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
            "/api/matches": lambda: musicbrainz_matches(query["title"], query["artist"], query["album"]),
            "/api/artists": artist_names,
            "/api/albums": lambda: album_names(query["artist"]),
            "/api/version": lambda: {"app": VERSION, "yt_dlp": YT_DLP_VERSION},
        }
        if not self.trusted(api=url.path in routes):
            self.respond(403, b"Forbidden", "text/plain")
        elif url.path in STATIC_FILES:
            self.respond(200, *STATIC_FILES[url.path])
        elif url.path in routes:
            self.respond_json(routes[url.path])
        else:
            self.respond(404, b"Not found", "text/plain")

    def do_POST(self):
        routes = {"/api/preview": preview, "/api/rip": rip}
        length = int(self.headers.get("Content-Length") or 0)
        content_type = self.headers.get("Content-Type", "").split(";")[0].strip()
        if self.path not in routes:
            self.respond(404, b"Not found", "text/plain")
        elif not self.trusted(api=True) or content_type != "application/json":
            self.respond(403, b"Forbidden", "text/plain")
        elif length > MAX_BODY_BYTES:
            self.respond(413, b"Request too large", "text/plain")
        else:
            self.respond_json(lambda: routes[self.path](json.loads(self.rfile.read(length))))

    def trusted(self, api):
        # Only requests addressed to an IP or localhost, which stops DNS rebinding,
        # and for the API only same-origin calls, which stops other web pages from using it
        host_header = self.headers.get("Host", "")
        host = urllib.parse.urlsplit(f"//{host_header}").hostname or ""
        if host != "localhost":
            try:
                ipaddress.ip_address(host)
            except ValueError:
                return False
        return not api or (self.headers.get("Sec-Fetch-Site") in (None, "same-origin", "none")
                           and self.headers.get("Origin") in (None, f"http://{host_header}"))

    def respond_json(self, handler):
        try:
            status, body = 200, handler()
        except FileExistsError as error:
            status, body = 409, {"error": str(error)}
        except ValueError as error:
            status, body = 400, {"error": str(error)}
        except subprocess.CalledProcessError as error:
            status, body = 502, {"error": error.stderr.strip() or str(error)}
        except subprocess.TimeoutExpired:
            status, body = 504, {"error": "YouTube took too long to answer"}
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
    print(f"Listening on :{PORT}, library at {MUSIC_ROOT}", flush=True)
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()
