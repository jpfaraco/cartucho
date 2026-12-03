#!/usr/bin/env python3
"""Optional media server for the Cartucho webOS app, for libraries laid out as one folder
per movie (Jellyfin/Plex/Radarr style). Serves original files, no transcoding. LAN only,
read only, no authentication: bind it to your LAN address, never expose it to the internet.

GET /movies             -> JSON list of movie folders
GET /v/<folder>         -> the folder's largest video file (HTTP Range supported)
GET /s/<folder>.vtt     -> subtitle as WebVTT, in the first language of CARTUCHO_LANGS found:
                           <EXTRA_SUBS>/<folder>.srt, then a sidecar .srt, then an embedded text track

Settings (environment): CARTUCHO_MEDIA (default /media/movies), CARTUCHO_BIND (0.0.0.0),
CARTUCHO_PORT (8099), CARTUCHO_LANGS (comma list, default "pt-br,pob,pt,por"),
CARTUCHO_EXTRA_SUBS (~/.local/share/cartucho/subtitles), CARTUCHO_CACHE (~/.cache/cartucho).
"""
import json, mimetypes, os, re, subprocess, sys, threading, urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

ROOT = os.environ.get("CARTUCHO_MEDIA", "/media/movies")
BIND = (os.environ.get("CARTUCHO_BIND", "0.0.0.0"), int(os.environ.get("CARTUCHO_PORT", "8099")))
CACHE = os.path.expanduser(os.environ.get("CARTUCHO_CACHE", "~/.cache/cartucho"))
# Subtitles you add yourself, named <folder name>.srt. Checked first, useful when the media folders are read only.
EXTRA_SUBS = os.path.expanduser(os.environ.get("CARTUCHO_EXTRA_SUBS", "~/.local/share/cartucho/subtitles"))
VIDEO_EXT = (".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts")
LANGS = [l.strip().lower() for l in os.environ.get("CARTUCHO_LANGS", "pt-br,pob,pt,por").split(",") if l.strip()]
_lock = threading.Lock()


def folder_path(name):
    name = urllib.parse.unquote(name)
    if "/" in name or name.startswith("."):
        return None
    p = os.path.join(ROOT, name)
    return p if os.path.isdir(p) else None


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
