# Playing from Jellyfin

Cartucho plays any URL, so a Jellyfin item works without the Cartucho media server.
Create an API key in Jellyfin (Dashboard > API Keys) and use:

- Video: `http://JELLYFIN:8096/Videos/<itemId>/stream?static=true&api_key=<key>`
- Subtitle: `http://JELLYFIN:8096/Videos/<itemId>/<itemId>/Subtitles/<streamIndex>/Stream.vtt?api_key=<key>`

`static=true` sends the original file, so the TV decodes it directly (no transcoding on the server).
The item id is in the Jellyfin web URL (`...details?id=<itemId>`). `streamIndex` is the subtitle
stream number shown in the item's media info.

The API key ends up in the TV's launch parameters and in your Home Assistant config, so use a
key you can revoke, and keep it on your LAN.
