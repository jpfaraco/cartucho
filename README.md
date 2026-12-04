# Cartucho

A tiny video player for LG webOS TVs that Home Assistant can control.

The LG apps for Jellyfin and Plex can't be told "play this movie" from outside, and casting to
a Chromecast needs a format the Chromecast supports. Cartucho fixes that. Home Assistant opens
the app with a video URL and, optionally, a subtitle URL, and the TV plays the original file
full screen. The TV does the decoding, so 4K HEVC, 5.1 audio and big MKV files work without
any transcoding on your server.

It started as the player for a set of 3D-printed movie "cartridges" with NFC tags: put a
cartridge in the reader and the TV turns on and plays that movie with subtitles. Take it out
and the TV stops. Insert it again later and playback resumes. The [NFC example](examples/nfc-cartridges.yaml)
has that automation.

## What it does

- Plays any URL the TV can decode (mkv, mp4, H.264, HEVC, AAC, AC3, E-AC3...).
- Shows SRT or WebVTT subtitles that it draws itself, so it doesn't depend on the TV's own subtitle support.
- Resumes each video where it last stopped, unless you pass `"resume": false`.
- Accepts commands for what's already playing: `stop`, `pause`, `play`, `toggle` and `seek`.
- Plays the audio track in the movie's original language when the server knows it (from Radarr),
  even if the file marks a dubbed track as default.
- Remote: OK pauses or plays, Left and Right skip 10 seconds, Rewind and Fast-forward skip 30
  seconds, Up and Down show the position, the yellow button switches the audio track, the blue button opens
  the subtitle list (any subtitle the server finds for the movie, or Off, remembered per movie), and Back closes the app. Clicking with the Magic Remote
  pointer pauses or plays.
- The movie list can be sorted A to Z, by recently added, by release date or by IMDb rating (button at the
  top right, remembered).
- Has an optional small media server for folder-per-movie libraries. It serves the original
  files and finds the subtitle in your language: a separate `.srt` file, a subtitle track inside
  the video, or one you add yourself.

## Install on the TV

LG doesn't let you install apps from outside its store unless the TV is in Developer Mode,
which is free.

1. Create an account at [webostv.developer.lge.com](https://webostv.developer.lge.com/)
   ("Sign in" at the top).
2. On the TV, install **Developer Mode** from the LG app store and sign in with that account.
3. Turn on **Dev Mode Status** (the TV restarts), then turn on **Key Server**. The app shows the TV's IP address and a passphrase.
4. On a computer on the same network, install the webOS CLI and install the app:

```sh
npm install -g @webos-tools/cli
ares-setup-device --add tv -i "{'host':'TV_IP','port':'9922','username':'prisoner'}"
ares-novacom --device tv --getkey          # type the passphrase shown on the TV
ares-setup-device --modify tv -i "{'privatekey':'tv_webos','passphrase':'PASSPHRASE'}"
ares-package app -o dist
ares-install -d tv dist/com.jpfaraco.cartucho_1.1.0_all.ipk
```

If you'd rather not use the command line, [webOS Dev Manager](https://github.com/webosbrew/dev-manager-desktop)
does the same in a window: add the TV, then install the `.ipk` from [Releases](https://github.com/jpfaraco/cartucho/releases).

### Keep Developer Mode alive

The Developer Mode session expires (the app shows the time left, up to 1000 hours). When it
runs out, the TV removes apps you installed this way. `scripts/renew-devmode.sh` renews the
session. Run it daily from cron at a time the TV is usually on:

```
30 20 * * * /path/to/cartucho/scripts/renew-devmode.sh tv >> ~/.local/state/renew-devmode.log 2>&1
```

## Movie list

Open the app from the TV's launcher, without a cartridge, and it shows a poster grid of your
movies when it knows a Cartucho server: arrows to move, OK to play, Back to leave. Back from a
movie picked there returns to the grid. The app learns the server from the first video Home
Assistant plays (`<server>/v/<folder>`), from a `server` launch parameter, or from an
`app/config.json` with `{"server": "http://SERVER_IP:8099"}` added before packaging.
Titles and posters come from Jellyfin when the server has `CARTUCHO_JELLYFIN` (Jellyfin's data
folder, read only) and, for movies Jellyfin has no poster for, from Radarr (`CARTUCHO_RADARR`, its radarr.db) with posters from TMDB's public image server. Otherwise the folder names are used.

## Home Assistant

You need the [LG webOS TV](https://www.home-assistant.io/integrations/webostv/) integration.
The app is opened with the `webostv.command` action:

```yaml
action: webostv.command
target:
  entity_id: media_player.living_room_tv
data:
  command: system.launcher/launch
  payload:
    id: com.jpfaraco.cartucho
    params:
      url: http://192.168.1.10:8099/v/Perfect%20Days%20(2023)
      subtitle: http://192.168.1.10:8099/s/Perfect%20Days%20(2023).vtt
      title: Perfect Days
```

Easier still, import the script blueprint. It also turns the TV on with Wake-on-LAN:

[cartucho_play.yaml](homeassistant/blueprints/script/cartucho_play.yaml), then call
`script.cartucho_play` with `url`, `subtitle` and `title`.

### Launch parameters

| Param | Meaning |
|---|---|
| `url` | Video to play |
| `subtitle` | SRT or WebVTT URL (optional) |
| `title` | Shown while loading and on the on-screen display |
| `start` | Start at this many seconds (overrides resume) |
| `resume` | `true` by default, `false` starts from the beginning |
| `action` | `stop`, `pause`, `play`, `toggle`, or `seek` together with `position` (seconds), for whatever is already playing |

When the app is open, `media_player.<tv>` has `source: Cartucho`, which is handy in conditions.

### Video sources

- **Jellyfin**: point `url` at the item's original stream. See [examples/jellyfin.md](examples/jellyfin.md).
- **Any web server** that supports HTTP Range requests (nginx, Caddy, a NAS share over HTTP).
- **The Cartucho media server**, below.

## Optional media server

`server/cartucho_server.py` uses only the Python standard library, plus `ffmpeg`/`ffprobe` to
read subtitle tracks inside the video. Your library should have one folder per movie, the way Jellyfin, Plex and Radarr arrange it.

```sh
CARTUCHO_MEDIA=/media/movies CARTUCHO_BIND=192.168.1.10 CARTUCHO_LANGS=pt-br,pt,por \
  python3 server/cartucho_server.py
```

- `GET /movies` returns the list of folders.
- `GET /p/<folder>.jpg` returns the poster: a `poster.jpg` (or `folder.jpg`, `cover.jpg`) in the movie's folder wins over Jellyfin's and Radarr's.
- `GET /library` returns the movies with title, year, when each was added, release date and IMDb rating. Dates
  come from Jellyfin or Radarr, and ratings from IMDb's public ratings file (downloaded once a day, `CARTUCHO_IMDB=0` turns it off).
- `GET /v/<folder>` returns the biggest video file in that folder.
- `GET /s/<folder>.vtt` returns the subtitle in the first language from `CARTUCHO_LANGS` that it finds. It looks first in `CARTUCHO_EXTRA_SUBS/<folder>.srt`, then for a `.srt` file next to the video, then for a subtitle track inside the video.
- `GET /subs/<folder>.json` lists every subtitle the movie has, your languages first, and `GET /s/<folder>.vtt?t=<id>` returns one of them.
- `GET /a/<folder>.json` lists the audio tracks and says which one is in the movie's original language (needs `CARTUCHO_RADARR`).

Taking a subtitle track out of a video means reading the whole file, which for a 4K movie takes
minutes and competes with whatever is playing from the same disk. So the server does it ahead of
time in the background: every `CARTUCHO_PREFETCH` seconds (600 by default, 0 turns it off) it looks
for movies whose subtitle tracks aren't cached yet and extracts all of a movie's tracks in one read, at idle priority, only
after two minutes with nothing playing. If a movie starts playing it stops and tries again later.

It has no authentication. Bind it to your LAN address and never expose it to the internet.

## Limits

- The TV must be able to decode the file. Most LG TVs from 2018 on handle HEVC 10-bit and E-AC3.
  DTS support depends on the model.
- Image-based subtitles (PGS, VobSub) aren't supported. Use an SRT file instead.
- Tested on an LG OLED65B9 (webOS 4.5). The code is plain ES5, so it should also run on older webOS versions.

## License

MIT
