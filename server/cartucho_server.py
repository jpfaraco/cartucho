#!/usr/bin/env python3
"""Optional media server for the Cartucho webOS app, for libraries laid out as one folder
per movie (Jellyfin/Plex/Radarr style). Serves original files, no transcoding. LAN only,
read only, no authentication: bind it to your LAN address, never expose it to the internet.

GET /movies             -> JSON list of movie folders
GET /library            -> JSON [{folder, title, year, poster}], titles and posters from Jellyfin when
                           CARTUCHO_JELLYFIN is set, otherwise from the folder names
GET /p/<folder>.jpg     -> the movie's poster, scaled down for the TV
GET /v/<folder>         -> the folder's largest video file (HTTP Range supported)
GET /s/<folder>.vtt     -> subtitle as WebVTT, in the first language of CARTUCHO_LANGS found:
                           <EXTRA_SUBS>/<folder>.srt, then a sidecar .srt, then an embedded text track

Settings (environment): CARTUCHO_MEDIA (default /media/movies), CARTUCHO_BIND (0.0.0.0),
CARTUCHO_PORT (8099), CARTUCHO_LANGS (comma list, default "pt-br,pob,pt,por"),
CARTUCHO_EXTRA_SUBS (~/.local/share/cartucho/subtitles), CARTUCHO_CACHE (~/.cache/cartucho),
CARTUCHO_JELLYFIN (optional: Jellyfin's data folder, the one with data/library.db and metadata/, read only),
CARTUCHO_RADARR (optional: Radarr's radarr.db, read only). Radarr fills in titles and TMDB posters for
movies Jellyfin doesn't have yet; posters then come from TMDB's public image server and are cached.
"""
import json, mimetypes, os, re, sqlite3, subprocess, sys, threading, time, urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

ROOT = os.environ.get("CARTUCHO_MEDIA", "/media/movies")
BIND = (os.environ.get("CARTUCHO_BIND", "0.0.0.0"), int(os.environ.get("CARTUCHO_PORT", "8099")))
CACHE = os.path.expanduser(os.environ.get("CARTUCHO_CACHE", "~/.cache/cartucho"))
# Subtitles you add yourself, named <folder name>.srt. Checked first, useful when the media folders are read only.
EXTRA_SUBS = os.path.expanduser(os.environ.get("CARTUCHO_EXTRA_SUBS", "~/.local/share/cartucho/subtitles"))
VIDEO_EXT = (".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts")
JELLYFIN = os.path.expanduser(os.environ.get("CARTUCHO_JELLYFIN", ""))
RADARR = os.path.expanduser(os.environ.get("CARTUCHO_RADARR", ""))
LANGS = [l.strip().lower() for l in os.environ.get("CARTUCHO_LANGS", "pt-br,pob,pt,por").split(",") if l.strip()]
_lock = threading.Lock()


def folder_path(name):
    name = urllib.parse.unquote(name)
    if "/" in name or name.startswith("."):
        return None
    p = os.path.join(ROOT, name)
    return p if os.path.isdir(p) else None


def split_name(name):
    m = re.match(r"^(.*?)\s*\((\d{4})\)", name)
    return (m.group(1), int(m.group(2))) if m else (name, None)


_jf = {"at": 0, "items": {}}


def jellyfin_items():
    """{folder name: (title, year, poster path)} read from Jellyfin's database, cached for a minute.
    Works with Jellyfin 10.10 (library.db) and 10.11+ (jellyfin.db). Any error just means no metadata."""
    if not JELLYFIN:
        return {}
    if time.time() - _jf["at"] < 60:
        return _jf["items"]
    items, meta = {}, os.path.join(JELLYFIN, "metadata")
    def add(path, name, year, poster):
        if path and name:
            poster = (poster or "").replace("%MetadataPath%", meta)
            items[os.path.basename(os.path.dirname(path))] = (name, year, poster if os.path.isfile(poster) else None)
    try:
        old = os.path.join(JELLYFIN, "data", "library.db")
        new = os.path.join(JELLYFIN, "data", "jellyfin.db")
        if os.path.exists(old):
            with sqlite3.connect(f"file:{old}?mode=ro", uri=True, timeout=5) as c:
                for path, name, year, images in c.execute(
                        "select Path, Name, ProductionYear, Images from TypedBaseItems "
                        "where type = 'MediaBrowser.Controller.Entities.Movies.Movie'"):
                    poster = next((f.split("*")[0] for f in (images or "").split("|")
                                   if f.count("*") >= 2 and f.split("*")[2] == "Primary"), None)
                    add(path, name, year, poster)
        if not items and os.path.exists(new):
            with sqlite3.connect(f"file:{new}?mode=ro", uri=True, timeout=5) as c:
                for path, name, year, poster in c.execute(
                        "select b.Path, b.Name, b.ProductionYear, "
                        "(select i.Path from BaseItemImageInfos i where i.ItemId = b.Id and i.ImageType = 0 limit 1) "
                        "from BaseItems b where b.Type = 'MediaBrowser.Controller.Entities.Movies.Movie'"):
                    add(path, name, year, poster)
    except Exception as e:
        sys.stderr.write(f"jellyfin metadata unavailable: {e}\n")
    _jf.update(at=time.time(), items=items)
    return items


_rd = {"at": 0, "items": {}}


def radarr_items():
    """{folder name: (title, year, TMDB poster URL)} from Radarr's database, cached for a minute."""
    if not RADARR:
        return {}
    if time.time() - _rd["at"] < 60:
        return _rd["items"]
    items = {}
    try:
        with sqlite3.connect(f"file:{RADARR}?mode=ro", uri=True, timeout=5) as c:
            for path, title, year, images in c.execute(
                    "select m.Path, mm.Title, mm.Year, mm.Images from Movies m "
                    "join MovieMetadata mm on m.MovieMetadataId = mm.Id"):
                url = next((i.get("remoteUrl") for i in json.loads(images or "[]")
                            if i.get("coverType") == "poster"), None)
                if url:
                    url = url.replace("/t/p/original/", "/t/p/w342/")
                items[os.path.basename(path.rstrip("/"))] = (title, year, url)
    except Exception as e:
        sys.stderr.write(f"radarr metadata unavailable: {e}\n")
    _rd.update(at=time.time(), items=items)
    return items


def movie_info(folder_name):
    """(title, year, poster) where poster is a local file, a TMDB URL or None."""
    jf, rd = jellyfin_items().get(folder_name), radarr_items().get(folder_name)
    if jf and jf[2]:
        return jf
    if rd:
        return rd
    return jf or (split_name(folder_name) + (None,))


def library():
    out = []
    for d in sorted(d for d in os.listdir(ROOT) if os.path.isdir(os.path.join(ROOT, d))):
        if not video_file(os.path.join(ROOT, d)):
            continue  # empty folder, e.g. a movie Radarr hasn't downloaded yet
        title, year, poster = movie_info(d)
        out.append({"folder": d, "title": title, "year": year, "poster": bool(poster)})
    out.sort(key=lambda m: re.sub(r"^(the|o|a|os|as)\s+", "", m["title"].lower()))
    return out


def poster_jpg(folder_name):
    src = movie_info(folder_name)[2]
    if not src:
        return None
    os.makedirs(os.path.join(CACHE, "posters"), exist_ok=True)
    cached = os.path.join(CACHE, "posters", re.sub(r"[^\w.-]", "_", folder_name) + ".jpg")
    remote = src.startswith("https://")
    with _lock:
        stale = not os.path.exists(cached) or (not remote and os.path.getmtime(cached) < os.path.getmtime(src))
        if stale:
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-vf", "scale=300:-2", "-q:v", "4", cached],
                           check=True, timeout=60)
    with open(cached, "rb") as fh:
        return fh.read()


def video_file(folder):
    vids = [f for f in os.listdir(folder) if f.lower().endswith(VIDEO_EXT) and not f.startswith(".")]
    if not vids:
        return None
    return os.path.join(folder, max(vids, key=lambda f: os.path.getsize(os.path.join(folder, f))))


def srt_to_vtt(text):
    text = text.lstrip("﻿").replace("\r\n", "\n")
    text = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", text)
    return "WEBVTT\n\n" + text


def sidecar_srt(folder, video):
    base = os.path.splitext(os.path.basename(video))[0]
    srts = [f for f in os.listdir(folder) if f.lower().endswith(".srt")]
    def score(f):
        tag = (f[len(base):] if f.startswith(base) else f).lower() + "."
        for i, lang in enumerate(LANGS):
            if "." + lang + "." in tag:
                return i
        if f == base + ".srt":
            return len(LANGS)  # untagged sidecar: assume it is in your language
        return 999
    srts = sorted((s for s in srts if score(s) < 999), key=score)
    return os.path.join(folder, srts[0]) if srts else None


def embedded_pt(video):
    """Index of an embedded text subtitle stream in the preferred language, or None."""
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "s",
                          "-show_entries", "stream=index,codec_name:stream_tags=language",
                          "-of", "json", video], capture_output=True, text=True, timeout=60).stdout
    best = None
    for s in json.loads(out or "{}").get("streams", []):
        lang = (s.get("tags", {}).get("language") or "").lower()
        if lang in LANGS and s.get("codec_name") in ("subrip", "ass", "ssa", "mov_text", "webvtt"):
            rank = LANGS.index(lang)
            if best is None or rank < best[0]:
                best = (rank, s["index"])
    return best[1] if best else None


def subtitle_vtt(folder):
    video = video_file(folder)
    if not video:
        return None
    extra = os.path.join(EXTRA_SUBS, os.path.basename(folder) + ".srt")
    srt = extra if os.path.exists(extra) else sidecar_srt(folder, video)
    if srt:
        with open(srt, encoding="utf-8", errors="replace") as fh:
            return srt_to_vtt(fh.read())
    idx = embedded_pt(video)
    if idx is None:
        return None
    os.makedirs(CACHE, exist_ok=True)
    key = re.sub(r"[^\w.-]", "_", os.path.basename(folder)) + f".{idx}.vtt"
    cached = os.path.join(CACHE, key)
    with _lock:
        if not (os.path.exists(cached) and os.path.getmtime(cached) >= os.path.getmtime(video)):
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", video, "-map", f"0:{idx}", "-f", "webvtt", cached],
                           check=True, timeout=600)
    with open(cached, encoding="utf-8", errors="replace") as fh:
        return fh.read()


class H(BaseHTTPRequestHandler):
    server_version = "Cartucho/1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Range")
        self.send_header("Access-Control-Expose-Headers", "Content-Range, Content-Length, Accept-Ranges")

    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            if path in ("/movies", "/filmes"):
                names = sorted(d for d in os.listdir(ROOT) if os.path.isdir(os.path.join(ROOT, d)))
                return self._send(200, json.dumps(names, ensure_ascii=False), "application/json; charset=utf-8")
            if path == "/library":
                return self._send(200, json.dumps(library(), ensure_ascii=False), "application/json; charset=utf-8")
            m = re.fullmatch(r"/p/(.+)\.jpg", path)
            if m:
                name = urllib.parse.unquote(m.group(1))
                jpg = poster_jpg(name) if folder_path(name) else None
                return self._send(200, jpg, "image/jpeg") if jpg else self._send(404, "no poster")
            m = re.fullmatch(r"/s/(.+)\.vtt", path)
            if m:
                folder = folder_path(m.group(1))
                vtt = subtitle_vtt(folder) if folder else None
                return self._send(200, vtt, "text/vtt; charset=utf-8") if vtt else self._send(404, "no subtitle")
            m = re.fullmatch(r"/v/(.+)", path)
            if m:
                folder = folder_path(m.group(1))
                video = video_file(folder) if folder else None
                if not video:
                    return self._send(404, "movie not found")
                return self._stream(video)
            return self._send(404, "not found")
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _stream(self, video):
        size = os.path.getsize(video)
        ctype = {".mkv": "video/x-matroska"}.get(os.path.splitext(video)[1].lower()) \
            or mimetypes.guess_type(video)[0] or "application/octet-stream"
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        m = re.match(r"bytes=(\d*)-(\d*)", rng or "")
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self._cors()
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(video, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(1 << 20, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)


if __name__ == "__main__":
    srv = ThreadingHTTPServer(BIND, H)
    srv.daemon_threads = True
    print(f"cartucho server on http://{BIND[0]}:{BIND[1]}", flush=True)
    srv.serve_forever()
