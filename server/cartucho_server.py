#!/usr/bin/env python3
"""Optional media server for the Cartucho webOS app, for libraries laid out as one folder
per movie (Jellyfin/Plex/Radarr style). Serves original files, no transcoding. LAN only,
read only, no authentication: bind it to your LAN address, never expose it to the internet.

GET /movies             -> JSON list of movie folders
GET /library            -> JSON [{folder, title, year, poster, added, released, rating}], titles and posters from Jellyfin when
                           CARTUCHO_JELLYFIN is set, otherwise from the folder names
GET /p/<folder>.jpg     -> the movie's poster, scaled down for the TV
GET /v/<folder>         -> the folder's largest video file (HTTP Range supported)
GET /s/<folder>.vtt     -> subtitle as WebVTT, in the first language of CARTUCHO_LANGS found:
                           <EXTRA_SUBS>/<folder>.srt, then a sidecar .srt, then an embedded text track
GET /subs/<folder>.json -> {tracks: [{id, label}], default}: every subtitle the movie has, your languages first
GET /s/<folder>.vtt?t=<id> -> that one
GET /a/<folder>.json    -> {original, tracks: [{lang, title, default}], pick}: the movie's audio tracks and
                           the one in its original language (from Radarr), so the app can skip a dubbed default

Settings (environment): CARTUCHO_MEDIA (default /media/movies), CARTUCHO_BIND (0.0.0.0),
CARTUCHO_PORT (8099), CARTUCHO_LANGS (comma list, default "pt-br,pob,pt,por"),
CARTUCHO_EXTRA_SUBS (~/.local/share/cartucho/subtitles), CARTUCHO_CACHE (~/.cache/cartucho),
CARTUCHO_JELLYFIN (optional: Jellyfin's data folder, the one with data/library.db and metadata/, read only),
CARTUCHO_RADARR (optional: Radarr's radarr.db, read only). Radarr fills in titles and TMDB posters for
movies Jellyfin doesn't have yet; posters then come from TMDB's public image server and are cached.
CARTUCHO_PREFETCH (seconds between library scans for embedded subtitles to extract ahead of time,
default 600, 0 turns it off).
"""
import gzip, json, mimetypes, os, re, shutil, sqlite3, subprocess, sys, threading, time, urllib.parse, urllib.request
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
PREFETCH = int(os.environ.get("CARTUCHO_PREFETCH", "600"))
IDLE_BEFORE_PREFETCH = 120
_lock = threading.Lock()  # subtitle extraction
_poster_lock = threading.Lock()
_streams = {"active": 0, "last": 0.0}
_streams_lock = threading.Lock()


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
    items, extra, meta = {}, {}, os.path.join(JELLYFIN, "metadata")
    def add(path, name, year, poster, created=None, premiere=None, providers=None):
        if path and name:
            poster = (poster or "").replace("%MetadataPath%", meta)
            folder = os.path.basename(os.path.dirname(path))
            items[folder] = (name, year, poster if os.path.isfile(poster) else None)
            imdb = re.search(r"Imdb=(tt\d+)", providers or "")
            extra[folder] = {"added": (created or "")[:19] or None, "released": (premiere or "")[:10] or None,
                             "imdb": imdb.group(1) if imdb else None}
    try:
        old = os.path.join(JELLYFIN, "data", "library.db")
        new = os.path.join(JELLYFIN, "data", "jellyfin.db")
        if os.path.exists(old):
            with sqlite3.connect(f"file:{old}?mode=ro", uri=True, timeout=5) as c:
                for path, name, year, images, created, premiere, providers in c.execute(
                        "select Path, Name, ProductionYear, Images, DateCreated, PremiereDate, ProviderIds "
                        "from TypedBaseItems where type = 'MediaBrowser.Controller.Entities.Movies.Movie'"):
                    poster = next((f.split("*")[0] for f in (images or "").split("|")
                                   if f.count("*") >= 2 and f.split("*")[2] == "Primary"), None)
                    add(path, name, year, poster, created, premiere, providers)
        if not items and os.path.exists(new):
            with sqlite3.connect(f"file:{new}?mode=ro", uri=True, timeout=5) as c:
                for path, name, year, poster, created, premiere, imdb in c.execute(
                        "select b.Path, b.Name, b.ProductionYear, "
                        "(select i.Path from BaseItemImageInfos i where i.ItemId = b.Id and i.ImageType = 0 limit 1), "
                        "b.DateCreated, b.PremiereDate, "
                        "(select 'Imdb=' || p.ProviderValue from BaseItemProviders p "
                        " where p.ItemId = b.Id and p.ProviderId = 'Imdb' limit 1) "
                        "from BaseItems b where b.Type = 'MediaBrowser.Controller.Entities.Movies.Movie'"):
                    add(path, name, year, poster, str(created or ""), str(premiere or ""), imdb)
    except Exception as e:
        sys.stderr.write(f"jellyfin metadata unavailable: {e}\n")
    _jf.update(at=time.time(), items=items, extra=extra)
    return items


_rd = {"at": 0, "items": {}}


def radarr_items():
    """{folder name: (title, year, TMDB poster URL)} from Radarr's database, cached for a minute."""
    if not RADARR:
        return {}
    if time.time() - _rd["at"] < 60:
        return _rd["items"]
    items, langs, extra = {}, {}, {}
    try:
        with sqlite3.connect(f"file:{RADARR}?mode=ro", uri=True, timeout=5) as c:
            for path, title, year, images, lang, added, cinemas, digital, ratings, imdb in c.execute(
                    "select m.Path, mm.Title, mm.Year, mm.Images, mm.OriginalLanguage, m.Added, mm.InCinemas, "
                    "mm.DigitalRelease, mm.Ratings, mm.ImdbId from Movies m "
                    "join MovieMetadata mm on m.MovieMetadataId = mm.Id"):
                url = next((i.get("remoteUrl") for i in json.loads(images or "[]")
                            if i.get("coverType") == "poster"), None)
                if url:
                    url = url.replace("/t/p/original/", "/t/p/w342/")
                name = os.path.basename(path.rstrip("/"))
                items[name] = (title, year, url)
                langs[name] = RADARR_LANGS.get(lang, ())
                rating = (json.loads(ratings or "{}").get("imdb") or {}).get("value")
                extra[name] = {"added": (added or "").replace("T", " ")[:19] or None,
                               "released": (cinemas or digital or "")[:10] or None,
                               "imdb": imdb or None, "rating": rating or None}
    except Exception as e:
        sys.stderr.write(f"radarr metadata unavailable: {e}\n")
    _rd.update(at=time.time(), items=items, langs=langs, extra=extra)
    return items


# Radarr's Language ids -> ISO 639-2 codes a video file may use for that language (B and T forms).
RADARR_LANGS = {1: ("eng",), 2: ("fre", "fra"), 3: ("spa",), 4: ("ger", "deu"), 5: ("ita",), 6: ("dan",),
                7: ("dut", "nld"), 8: ("jpn",), 9: ("ice", "isl"), 10: ("chi", "zho"), 11: ("rus",),
                12: ("pol",), 13: ("vie",), 14: ("swe",), 15: ("nor", "nob", "nno"), 16: ("fin",),
                17: ("tur",), 18: ("por",), 19: ("dut", "nld"), 20: ("gre", "ell"), 21: ("kor",),
                22: ("hun",), 23: ("heb",), 24: ("lit",), 25: ("cze", "ces"), 26: ("hin",),
                27: ("rum", "ron"), 28: ("tha",), 29: ("bul",), 30: ("por",), 31: ("ara",)}


def original_language(folder_name):
    radarr_items()
    return _rd.get("langs", {}).get(folder_name, ())


def audio_info(folder):
    video = video_file(folder)
    if not video:
        return None
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a",
                          "-show_entries", "stream=index:stream_tags=language,title:stream_disposition=default",
                          "-of", "json", video], capture_output=True, text=True, timeout=60).stdout
    tracks = [{"lang": (st.get("tags", {}).get("language") or "und").lower(),
               "title": st.get("tags", {}).get("title") or "",
               "default": bool(st.get("disposition", {}).get("default"))}
              for st in json.loads(out or "{}").get("streams", [])]
    orig = original_language(os.path.basename(folder))
    pick = next((i for i, t in enumerate(tracks) if t["lang"] in orig), None)
    return {"original": orig[0] if orig else None, "tracks": tracks, "pick": pick}


def movie_info(folder_name):
    """(title, year, poster) where poster is a local file, a TMDB URL or None."""
    jf, rd = jellyfin_items().get(folder_name), radarr_items().get(folder_name)
    if jf and jf[2]:
        return jf
    if rd:
        return rd
    return jf or (split_name(folder_name) + (None,))


IMDB_URL = "https://datasets.imdbws.com/title.ratings.tsv.gz"
_imdb = {"file": None, "mtime": 0, "ratings": {}, "busy": False}


def imdb_ratings(ids):
    """{tt id: rating} from IMDb's public ratings file (about 9 MB, refreshed once a day in the background).
    Only the ids asked for are kept. CARTUCHO_IMDB=0 turns it off."""
    if os.environ.get("CARTUCHO_IMDB", "1") == "0" or not ids:
        return {}
    path = os.path.join(CACHE, "imdb-title-ratings.tsv.gz")
    if (not os.path.exists(path) or time.time() - os.path.getmtime(path) > 86400) and not _imdb["busy"]:
        _imdb["busy"] = True
        def fetch():
            try:
                os.makedirs(CACHE, exist_ok=True)
                req = urllib.request.Request(IMDB_URL, headers={"User-Agent": "cartucho"})
                with urllib.request.urlopen(req, timeout=120) as r, open(path + ".part", "wb") as fh:
                    shutil.copyfileobj(r, fh)
                os.replace(path + ".part", path)
            except Exception as e:
                sys.stderr.write(f"imdb ratings unavailable: {e}\n")
            finally:
                _imdb["busy"] = False
        threading.Thread(target=fetch, daemon=True).start()
    if not os.path.exists(path):
        return {}
    mtime = os.path.getmtime(path)
    if _imdb["mtime"] != mtime or not set(ids) <= set(_imdb["ratings"]):
        want, found = set(ids) | set(_imdb["ratings"]), {}
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            for line in fh:
                tid, _, rest = line.partition("\t")
                if tid in want:
                    found[tid] = float(rest.split("\t")[0])
        found.update({i: None for i in want if i not in found})
        _imdb.update(mtime=mtime, ratings=found)
    return {i: _imdb["ratings"].get(i) for i in ids}


def library():
    """Movies with title, year, poster flag and what the app sorts by: added (when it entered the library),
    released (release date) and rating (IMDb)."""
    out = []
    jf_extra, rd_extra = {}, {}
    for d in sorted(d for d in os.listdir(ROOT) if os.path.isdir(os.path.join(ROOT, d))):
        video = video_file(os.path.join(ROOT, d))
        if not video:
            continue  # empty folder, e.g. a movie Radarr hasn't downloaded yet
        title, year, poster = movie_info(d)
        jf_extra, rd_extra = _jf.get("extra", {}), _rd.get("extra", {})
        j, r = jf_extra.get(d, {}), rd_extra.get(d, {})
        added = j.get("added") or r.get("added") or time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(os.path.getmtime(video)))
        released = j.get("released") or r.get("released") or (f"{year}-01-01" if year else None)
        out.append({"folder": d, "title": title, "year": year, "poster": bool(poster or local_poster(d)), "added": added,
                    "released": released, "imdb": j.get("imdb") or r.get("imdb"), "rating": r.get("rating")})
    ratings = imdb_ratings([m["imdb"] for m in out if m["imdb"]])
    for m in out:
        m["rating"] = ratings.get(m.pop("imdb")) or m["rating"]
    out.sort(key=lambda m: re.sub(r"^(the|o|a|os|as)\s+", "", m["title"].lower()))
    return out


LOCAL_POSTERS = ("poster.jpg", "poster.png", "folder.jpg", "folder.png", "cover.jpg", "cover.png")


def local_poster(folder_name):
    """A poster you put in the movie's folder wins over Jellyfin's and Radarr's (Jellyfin and Plex read it too)."""
    for f in LOCAL_POSTERS:
        p = os.path.join(ROOT, folder_name, f)
        if os.path.isfile(p):
            return p
    return None


def poster_jpg(folder_name):
    src = local_poster(folder_name) or movie_info(folder_name)[2]
    if not src:
        return None
    os.makedirs(os.path.join(CACHE, "posters"), exist_ok=True)
    cached = os.path.join(CACHE, "posters", re.sub(r"[^\w.-]", "_", folder_name) + ".jpg")
    remote = src.startswith("https://")
    with _poster_lock:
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


TEXT_SUBS = ("subrip", "ass", "ssa", "mov_text", "webvtt")
LANG_NAMES = {"por": "Portuguese", "pt": "Portuguese", "pt-br": "Portuguese (Brazil)", "pob": "Portuguese (Brazil)",
              "eng": "English", "en": "English", "spa": "Spanish", "es": "Spanish", "fre": "French",
              "fra": "French", "fr": "French", "ger": "German", "deu": "German", "de": "German",
              "ita": "Italian", "it": "Italian", "jpn": "Japanese", "ja": "Japanese", "kor": "Korean",
              "chi": "Chinese", "zho": "Chinese", "rus": "Russian", "pol": "Polish", "dut": "Dutch",
              "nld": "Dutch", "swe": "Swedish", "dan": "Danish", "nor": "Norwegian", "fin": "Finnish",
              "ara": "Arabic", "heb": "Hebrew", "hin": "Hindi", "tur": "Turkish", "gre": "Greek",
              "ell": "Greek", "cze": "Czech", "ces": "Czech", "hun": "Hungarian", "rum": "Romanian",
              "ron": "Romanian", "ukr": "Ukrainian", "tha": "Thai", "vie": "Vietnamese", "ind": "Indonesian"}


def embedded_tracks(video):
    """[(stream index, language, title)] for the text subtitle tracks inside the video."""
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "s",
                          "-show_entries", "stream=index,codec_name:stream_tags=language,title",
                          "-of", "json", video], capture_output=True, text=True, timeout=60).stdout
    return [(st["index"], (st.get("tags", {}).get("language") or "").lower(), st.get("tags", {}).get("title") or "")
            for st in json.loads(out or "{}").get("streams", []) if st.get("codec_name") in TEXT_SUBS]


def embedded_pt(video):
    """Index of an embedded text subtitle stream in the preferred language, or None."""
    best = None
    for idx, lang, _ in embedded_tracks(video):
        if lang in LANGS and (best is None or LANGS.index(lang) < best[0]):
            best = (LANGS.index(lang), idx)
    return best[1] if best else None


def own_srt(folder, video):
    extra = os.path.join(EXTRA_SUBS, os.path.basename(folder) + ".srt")
    return extra if os.path.exists(extra) else sidecar_srt(folder, video)


def cache_path(folder, idx):
    return os.path.join(CACHE, re.sub(r"[^\w.-]", "_", os.path.basename(folder)) + f".{idx}.vtt")


def is_fresh(cached, video):
    return os.path.exists(cached) and os.path.getmtime(cached) >= os.path.getmtime(video)


def extract(video, pairs, background=False):
    """Writes each (stream index, cached path) in one read of the file. Reading text tracks out of a big
    file means reading all of it, which competes with a movie being streamed from the same disk. In the
    background it runs at idle priority and gives up as soon as a stream starts. True when all are ready."""
    os.makedirs(CACHE, exist_ok=True)
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", video]
    for idx, cached in pairs:
        cmd += ["-map", f"0:{idx}", "-f", "webvtt", cached + ".part"]
    if background:
        cmd = ["nice", "-n", "19"] + (["ionice", "-c", "3"] if shutil.which("ionice") else []) + cmd
    proc = subprocess.Popen(cmd)
    started = time.time()
    try:
        while proc.poll() is None:
            if background and _streams["active"]:
                return False
            if time.time() - started > (3600 if background else 900):
                return False
            time.sleep(1)
        if proc.returncode != 0:
            return False
        for _, cached in pairs:
            os.replace(cached + ".part", cached)
        return True
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for _, cached in pairs:
            if os.path.exists(cached + ".part"):
                os.remove(cached + ".part")


def read_text(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def subtitle_list(folder):
    """{tracks: [{id, label}], default: id}: every subtitle the movie has, your languages first.
    Ids: "x" (added by you in EXTRA_SUBS), "f:<file name>" (an .srt next to the video), "e:<stream index>"."""
    video = video_file(folder)
    if not video:
        return None
    first, rest = [], []
    extra = os.path.join(EXTRA_SUBS, os.path.basename(folder) + ".srt")
    if os.path.exists(extra):
        first.append({"id": "x", "label": "Added subtitle"})
    base = os.path.splitext(os.path.basename(video))[0]
    for f in sorted(os.listdir(folder)):
        if f.lower().endswith(".srt"):
            tag = f[len(base):-4].strip(".") if f.startswith(base) else f[:-4]
            lang = tag.split(".")[0].lower() if tag else ""
            item = {"id": "f:" + f, "label": LANG_NAMES.get(lang, tag or "Subtitle file")}
            (first if not lang or lang in LANGS else rest).append(item)
    for idx, lang, title in embedded_tracks(video):
        item = {"id": f"e:{idx}", "label": title or LANG_NAMES.get(lang, lang or f"Track {idx}")}
        (first if lang in LANGS else rest).append(item)
    tracks = first + rest
    srt = own_srt(folder, video)
    if srt:
        default = "x" if srt == extra else "f:" + os.path.basename(srt)
    else:
        idx = embedded_pt(video)
        default = f"e:{idx}" if idx is not None else None
    return {"tracks": tracks, "default": default}


def subtitle_vtt(folder, track=None):
    """The subtitle as WebVTT: the given track id from subtitle_list, or the default one."""
    video = video_file(folder)
    if not video:
        return None
    if not track:
        track = (subtitle_list(folder) or {}).get("default")
    if not track:
        return None
    if track == "x":
        path = os.path.join(EXTRA_SUBS, os.path.basename(folder) + ".srt")
        return srt_to_vtt(read_text(path)) if os.path.exists(path) else None
    if track.startswith("f:"):
        name = track[2:]
        if "/" in name or not name.lower().endswith(".srt") or not os.path.exists(os.path.join(folder, name)):
            return None
        return srt_to_vtt(read_text(os.path.join(folder, name)))
    m = re.fullmatch(r"e:(\d+)", track)
    if not m or int(m.group(1)) not in [t[0] for t in embedded_tracks(video)]:
        return None
    idx = int(m.group(1))
    cached = cache_path(folder, idx)
    with _lock:
        if not is_fresh(cached, video) and not extract(video, [(idx, cached)]):
            return None
    return read_text(cached)


def idle():
    return not _streams["active"] and time.time() - _streams["last"] > IDLE_BEFORE_PREFETCH


def prefetch_pass(checked):
    """Extracts the subtitle tracks inside each video ahead of time, one movie at a time, only while nothing
    plays, so picking any of them later is instant."""
    for name in sorted(os.listdir(ROOT)):
        folder = os.path.join(ROOT, name)
        if not os.path.isdir(folder) or name.startswith("."):
            continue
        video = video_file(folder)
        if not video:
            continue
        stamp = (video, os.path.getmtime(video))
        if checked.get(folder) == stamp:
            continue
        missing = [(idx, cache_path(folder, idx)) for idx, _, _ in embedded_tracks(video)]
        missing = [(i, c) for i, c in missing if not is_fresh(c, video)]
        if missing:
            if not idle():
                return
            with _lock:
                missing = [(i, c) for i, c in missing if not is_fresh(c, video)]
                ok = not missing or extract(video, missing, background=True)
            if not ok:
                return
            print(f"subtitles ready: {name} ({len(missing)})", flush=True)
        checked[folder] = stamp


def prefetch_loop():
    checked = {}
    while True:
        try:
            prefetch_pass(checked)
        except Exception as e:
            print(f"prefetch: {e}", flush=True)
        time.sleep(PREFETCH)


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
            m = re.fullmatch(r"/subs/(.+)\.json", path)
            if m:
                folder = folder_path(m.group(1))
                info = subtitle_list(folder) if folder else None
                return self._send(200, json.dumps(info, ensure_ascii=False), "application/json; charset=utf-8") \
                    if info else self._send(404, "movie not found")
            m = re.fullmatch(r"/s/(.+)\.vtt", path)
            if m:
                folder = folder_path(m.group(1))
                track = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("t", [None])[0]
                vtt = subtitle_vtt(folder, track) if folder else None
                return self._send(200, vtt, "text/vtt; charset=utf-8") if vtt else self._send(404, "no subtitle")
            m = re.fullmatch(r"/a/(.+)\.json", path)
            if m:
                folder = folder_path(m.group(1))
                info = audio_info(folder) if folder else None
                return self._send(200, json.dumps(info, ensure_ascii=False), "application/json; charset=utf-8") \
                    if info else self._send(404, "movie not found")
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
        with _streams_lock:
            _streams["active"] += 1
        try:
            with open(video, "rb") as fh:
                fh.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = fh.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        finally:
            with _streams_lock:
                _streams["active"] -= 1
                _streams["last"] = time.time()


if __name__ == "__main__":
    srv = ThreadingHTTPServer(BIND, H)
    srv.daemon_threads = True
    threading.Thread(target=library, daemon=True).start()  # warm the metadata caches before the TV asks
    if PREFETCH > 0:
        threading.Thread(target=prefetch_loop, daemon=True).start()
    print(f"cartucho server on http://{BIND[0]}:{BIND[1]}", flush=True)
    srv.serve_forever()
