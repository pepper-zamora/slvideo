# slvideo

Synchronized video on a Second Life (or OpenSim) screen, fed by Jellyfin.

slvideo shows up in Jellyfin as a cast target called **Second Life**. Pick
something in Jellyfin, choose **Play On → Second Life**, and it plays on an
in-world screen for everyone near it, in step. Someone who arrives late joins
at the current position. Pause, seek, skip and stop in Jellyfin's remote
control drive the screen. When nothing is cast, the screen shows a still
image.

Only the item that was cast can be reached from Second Life. Viewers never
see Jellyfin's interface, library, or credentials.

There are three parts:

| Part | What it does |
|---|---|
| `slvideo/` | A small Python server that runs next to Jellyfin. It is the cast target, serves the player web page, and relays the current video. |
| `lsl/slvideo_screen.lsl` | In-world script that puts the player page on one face of a prim. |
| `lsl/slvideo_stats.lsl` | Optional in-world script that shows the stream's bitrate, the number of connected viewers, and the total bandwidth as floating text. |

## How it works

```
Jellyfin web UI ──"Play On"──▶ Jellyfin ──websocket──▶ slvideo ◀──https── SL viewers
                                   ▲                      │            (media on a prim)
                                   └──── /Videos/<id> ◀───┘ media relay
```

- **Cast target.** slvideo signs in to Jellyfin once and keeps its own access
  token. It stays connected over Jellyfin's websocket, receives Play and
  Playstate commands, and reports progress back.
- **Shared timeline.** The server owns the clock: while playing, the position
  at time *t* is `pos + (t − at)`. Every viewer estimates the server's clock
  and computes the same position. Small drift is fixed by nudging the playback
  speed (±5 %), large drift by seeking. A new item or seek starts a few
  seconds in the future so every viewer has loaded by then.
- **Streams.** MP4 (H.264/AAC) and WebM files are relayed as they are.
  Everything else is transcoded by Jellyfin to H.264/AAC HLS and played with
  [hls.js](https://github.com/video-dev/hls.js), or on iPhone and iPad with
  Safari's own HLS player (hls.js stutters there). Subtitles chosen in Jellyfin
  are burned in, so everyone sees the same thing.
- **Locked-down relay.** Each cast item gets a fresh random URL. Only GET and
  HEAD requests for the current item with the current random token are
  relayed. Everything else gets a 404, and the URL stops working when the
  item ends.

## Requirements

- A Linux server already running **Jellyfin**, installed from a
  distribution package so there is a `jellyfin` system user. Tested with
  Jellyfin 12.4. slvideo runs on the same machine. Installing and setting up
  Jellyfin itself is out of scope here: see
  [jellyfin.org](https://jellyfin.org/docs/).
- **Python 3.10 or newer** with `venv` (on Debian or Ubuntu:
  `sudo apt install python3-venv`).
- A way for Second Life viewers to reach the server from the internet,
  ideally over **HTTPS**. If Jellyfin is already published through a reverse
  proxy (Caddy, nginx, …), adding a path for slvideo is the easiest option
  (step 5).
- **Quick Connect** turned on in Jellyfin (*Dashboard → General → Quick
  Connect*). It's used once, to sign slvideo in.
- A Second Life account that can rez a prim and add scripts on some land.

## Install

All commands run on the Jellyfin server. The examples install slvideo to
`/var/lib/jellyfin/slvideo` and run it as the `jellyfin` user.

### 1. Get the code

```
sudo -u jellyfin git clone https://github.com/pepper-zamora/slvideo.git /var/lib/jellyfin/slvideo/app
```

(Or download the ZIP from GitHub and unpack it into
`/var/lib/jellyfin/slvideo/app`, owned by `jellyfin`.)

### 2. Create the Python environment

```
sudo -u jellyfin python3 -m venv /var/lib/jellyfin/slvideo/venv
sudo -u jellyfin /var/lib/jellyfin/slvideo/venv/bin/pip install -r /var/lib/jellyfin/slvideo/app/requirements.txt
sudo -u jellyfin mkdir -m 700 /var/lib/jellyfin/slvideo/state
```

The commands use full paths because Jellyfin's home folder is usually
closed to other users (mode 750), so `cd` into it fails unless you are
`jellyfin` or root.

### 3. Settings

```
sudo -u jellyfin cp /var/lib/jellyfin/slvideo/app/deploy/slvideo.env.example /var/lib/jellyfin/slvideo/slvideo.env
sudo -u jellyfin install -m 755 /var/lib/jellyfin/slvideo/app/deploy/slvideo.sh /var/lib/jellyfin/slvideo/slvideo
```

Open `/var/lib/jellyfin/slvideo/slvideo.env` in an editor. The defaults suit
most setups:

| Setting | Default | Meaning |
|---|---|---|
| `SLVIDEO_JELLYFIN_URL` | `http://127.0.0.1:8096` | Where slvideo reaches Jellyfin. On the same machine, the default works. If Jellyfin runs in Docker, use the port it publishes. |
| `SLVIDEO_LISTEN_HOST` | `127.0.0.1` | Addresses slvideo listens on, comma separated. Keep `127.0.0.1` behind a reverse proxy on the same machine. Use `0.0.0.0` to accept connections from other machines (step 5, option B). |
| `SLVIDEO_LISTEN_PORT` | `8099` | Port slvideo listens on. |
| `SLVIDEO_STATE_DIR` | `/var/lib/jellyfin/slvideo/state` | Holds the device id, the access token, and what is playing (so a restart resumes). |
| `SLVIDEO_IDLE_IMAGE` | built-in "Place your still image here" placeholder | Image shown when nothing is cast. Any format a browser shows, for example a 1280×720 JPEG. |
| `SLVIDEO_DEVICE_NAME` | `Second Life` | The name in Jellyfin's *Play On* list. |
| `SLVIDEO_MAX_BITRATE` | `8000000` | Anything above this many bits per second is transcoded down. Every avatar watching makes its own connection and pulls its own copy of the stream, so your upload is about bitrate × viewers (three avatars at one screen count three times). |
| `SLVIDEO_MAX_WIDTH` | `1920` | Anything wider is transcoded down. |
| `SLVIDEO_START_DELAY`, `SLVIDEO_SEEK_DELAY` | `3`, `2` | Seconds of lead time after starting or seeking, so every viewer has loaded before the clock runs. |
| `SLVIDEO_IDLE_STOP_MINUTES` | `5` | Stop by itself after this many minutes with nobody watching, so a forgotten cast (on repeat, or paused) doesn't run forever. `0` turns it off. |

**Your still image.** Out of the box the screen shows a placeholder that
says "Place your still image here" whenever nothing is cast. To use your own
picture, copy it to the server (for example
`/var/lib/jellyfin/slvideo/idle.jpg`, readable by `jellyfin`), uncomment the
`SLVIDEO_IDLE_IMAGE` line and point it at the file. Any format a browser
shows works; 1280×720 (16:9) fits the screen. Viewers pick up a replaced
image the next time they go idle.

The `slvideo` wrapper you just installed runs commands with these settings.

### 4. Start the service

```
sudo install -m 644 /var/lib/jellyfin/slvideo/app/deploy/slvideo.service /etc/systemd/system/slvideo.service
sudo systemctl daemon-reload
sudo systemctl enable --now slvideo
curl http://127.0.0.1:8099/healthz        # prints "ok"
```

If you installed somewhere other than `/var/lib/jellyfin/slvideo`, edit the
paths in `slvideo.service` and `slvideo.sh` first.

### 5. Make it reachable from Second Life

Second Life viewers load the player page like a browser would, so they need
a URL that works from the internet. Pick one option.

**Option A: a path on your existing reverse proxy (recommended).** If
Jellyfin is already at, say, `https://jellyfin.example.com/`, add a `/sl/`
path that goes to slvideo. The player page is at
`https://jellyfin.example.com/sl/`.

Caddy, inside the site block and before the line that proxies to Jellyfin:

```
redir /sl /sl/
handle_path /sl/* {
	reverse_proxy 127.0.0.1:8099
}
```

nginx, inside the `server` block:

```
location /sl/ {
    proxy_pass http://127.0.0.1:8099/;   # the trailing slash strips /sl
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_buffering off;
    proxy_read_timeout 1h;
}
```

Reload the proxy, then open the `/sl/` URL in a normal browser: you should
see the "Place your still image here" placeholder.

**Option B: open the port directly.** Set `SLVIDEO_LISTEN_HOST=0.0.0.0` in
`slvideo.env`, restart (`sudo systemctl restart slvideo`), and allow TCP port
8099 through your firewall and router. The player page is then
`http://your.public.address:8099/`. This is plain HTTP: it works, but the
page and the video travel unencrypted. See
[Ports, firewalls and forwarding](#addendum-ports-firewalls-and-forwarding).

**Option C: a cloud VM with a cache in front of a home server.** If slvideo
runs at home and more than a few people will watch, read
[Traffic, bandwidth and a cloud cache](#addendum-traffic-bandwidth-and-a-cloud-cache)
first. The player URL is then on the VM.

Whichever you choose, call this address the **player URL** from here on. It
must end with `/`.

### 6. Sign slvideo in to Jellyfin

```
sudo -u jellyfin /var/lib/jellyfin/slvideo/slvideo login
```

It prints a Quick Connect code. In Jellyfin, signed in as an
**administrator**, open your profile, choose *Quick Connect*, and enter the
code. (A new code is printed whenever the old one expires.)

Then make slvideo a **shared device**, so every Jellyfin account can cast to
it:

```
sudo -u jellyfin /var/lib/jellyfin/slvideo/slvideo shared
```

This creates a Jellyfin API key named `slvideo`, switches slvideo to it, and
signs out the administrator session that `login` created. Each cast is
played as the person who cast it, so accounts only reach their own
libraries. To let an account cast, turn on *Dashboard → Users → (the
account) → Allow remote control of shared devices*.

(If you stop after `login`, slvideo belongs to that one account instead: only
it, and accounts allowed to control other users' sessions, see it. Everything
then plays as that account, whoever casts, because slvideo fetches the video
with that account's sign-in.)

The running service picks up the sign-in by itself within a few seconds. In
Jellyfin's web UI, the cast button should now list **Second Life**.

### 7. Build the screen in Second Life

1. Rez a prim. A flattened box works well: for example 4 × 0.05 × 2.25
   meters, which is 16:9.
2. Open `lsl/slvideo_screen.lsl` from this repository. Near the top, change:
   - `DEFAULT_URL`: set it to your **player URL**, for example
     `"https://jellyfin.example.com/sl/"`.
   - `SCREEN_FACE`: the face that shows the video. For a default box, face
     `3` is one of the large sides when flattened along Y. If it's the wrong
     face, finish these steps first, touch the face you want as the owner
     (the menu says *You touched face: N*), then change `SCREEN_FACE` to N
     and save again.
   - `WIDTH` and `HEIGHT` (optional): the size of the page drawn on the
     face. Keep them 16:9 for most video.
3. In the prim's *Content* tab, create a new script, replace its text with
   the edited file, and save.

The face should show the "Place your still image here" placeholder. Clicks on the screen go
to the player. Touch any **other** face (as the owner) for a menu:

- **Reload**: reload the player page for everyone.
- **Reset**: clear the face's media and set it again. This revives viewers
  whose media got stuck and show nothing at all.
- **Info**: list which faces carry media.
- **Mode**: how titles show. **General** (the default) puts the title in a box
  near the bottom centre for 6 seconds. **Music Video** shows the title over the
  artist at the bottom right, inside the title-safe area, with a drop shadow,
  from 0:02 to 0:14 and again for 12 seconds ending 2 seconds before the end.
  An "Artist - Title" name is split at the artist Jellyfin lists (or at the
  first " - "). The screen goes back to General after 5 minutes with nobody
  watching. The mode is part of the page address (`?mode=music`).

Instead of editing `DEFAULT_URL`, you can put the player URL in the prim's
*Description* and reset the script. The description wins when it starts with
`http://` or `https://`.

**Each person watching** needs media turned on in their viewer
(*Preferences → Sound & Media*: enable media and allow media to auto-play).
If their browser blocks sound until a click, the screen plays muted and
shows "Click for sound".

### 8. Statistics display (optional)

1. Rez another prim near the screen (any shape; the text floats above it).
2. Open `lsl/slvideo_stats.lsl`. Near the top, change:
   - `DEFAULT_URL`: your **player URL** followed by `stats`, for example
     `"https://jellyfin.example.com/sl/stats"`.
   - `INTERVAL` (optional): seconds between updates (default 10).
   - `COLOR`, `COLOR_IDLE`, `COLOR_ERROR` (optional): text colors while
     playing, idle, and when the server doesn't answer.
3. Put it in the prim as a new script and save.

It shows three lines: **Video** (bitrate of the stream each viewer receives),
**Viewers** (connections to slvideo right now: one per avatar
watching, even when several watch the same screen), and **Total** (the two
multiplied: roughly what your server uploads). Touch it for its source URL
and an immediate update. As with the screen, a URL in the prim's description
overrides `DEFAULT_URL`.

### 9. Try it

Cast something, as described in the next section. If the screen starts
playing a few seconds later, you're done.

## Casting from Jellyfin

Anyone with a Jellyfin account that may cast (step 6) can put video on the
screen from Jellyfin's web interface or a Jellyfin app on a phone or tablet.
The Second Life viewer itself isn't involved: you can cast from a phone while
your avatar sits in front of the screen.

### Start something

1. In Jellyfin, click the **cast icon** at the top of the page (a screen with
   radio waves) and choose **Second Life** from the list. The icon lights up
   while a cast target is selected. On a phone app it's in the same place.
2. Open a movie, an episode, a season, a series, a playlist or a collection,
   and press **Play**. Instead of playing in your browser, it starts on the
   in-world screen a few seconds later, for everyone there at the same
   moment.
3. Before pressing Play you can pick the **version**, **audio track** and
   **subtitles** on the item's page. Subtitles are burned into the picture,
   so everyone sees them.

A season, series, playlist or collection plays through in order: when one
item ends, the next starts by itself.

### Control it

While something plays, Jellyfin shows a now-playing bar at the bottom of the
page. Click it for the full remote control:

- **Play/Pause**, **Stop**, and **Seek** (drag the progress bar) act on the
  screen for everyone.
- **Next** and **Previous** move through the queue. Previous restarts the
  current item if it's more than 5 seconds in.
- **Repeat**: repeat one item, or the whole queue. A repeated item keeps
  the audio track and subtitles chosen for it. The setting is kept for
  later casts until you change it.
- **Audio** and **Subtitles** can be changed during playback. The screen
  reloads the stream at the same position.
- **Play next** and **Add to queue** (in an item's ⋮ menu) add items after
  the current one or at the end of the queue, without interrupting it.
- **Clearing the queue:** Jellyfin's web client has no working "Clear queue"
  for a cast device (and Jellyfin has no command for it). Instead, open the
  item that's playing and press **Resume**: the rest of the queue is dropped
  and the item keeps playing without a restart. (Play from the start on it
  still restarts it.)
- **Volume** does nothing: each avatar sets their own media volume in their
  viewer.

When the queue ends or someone presses Stop, the screen goes back to the
idle picture.

**Nobody watching for 5 minutes stops it too.** If no avatar has the player
loaded for 5 minutes in a row (everyone left, logged off, or turned media
off), slvideo stops the cast by itself, exactly as if someone had pressed
Stop. This catches a cast left on repeat or paused. It counts while paused
as well. Someone arriving within the 5 minutes resets the clock; after
that, cast again to start over. Change the time, or turn it off with `0`,
with `SLVIDEO_IDLE_STOP_MINUTES` in `slvideo.env`.

### Who's in charge

There is one queue, shown on every screen that uses your player URL.
Whoever presses Play last replaces what was playing, and anyone who can cast
can pause, seek or stop it. *Play next* and *Add to queue* add to the
current queue instead of replacing it.

Each item plays as the person who queued it, so nobody can put something
on the screen that their own account can't see. An item someone else added
plays as them, even if the person who started the queue couldn't see it.
An item Jellyfin refuses to play is skipped. (This needs the shared-device
sign-in from step 6; signed in as a single account, everything plays as
that account.)

To play things in your own browser again, click the cast icon and choose
your browser (or *Disconnect*). Press **Stop** first if you want the screen
to go back to the idle picture.

## Running it

- Logs: `journalctl -u slvideo -f`. Each viewer reports what its browser can
  play and how playback is going, as `viewer <id> hello|playing|periodic|error`
  lines. These are the first place to look when someone sees nothing. No
  report from a viewer means it never loaded the page (its media settings).
- Restart: `sudo systemctl restart slvideo`. What was playing resumes at
  the right position (paused if it was paused), and open players reload
  themselves when the player page changes. After a reboot, slvideo keeps
  trying to resume for about 5 minutes while Jellyfin starts up.
- Status: `curl http://127.0.0.1:8099/state` and `curl http://127.0.0.1:8099/stats`.
- Update: `sudo -u jellyfin git -C /var/lib/jellyfin/slvideo/app pull`, then
  `sudo -u jellyfin /var/lib/jellyfin/slvideo/venv/bin/pip install -r /var/lib/jellyfin/slvideo/app/requirements.txt`
  and restart. If `slvideo.service` changed, copy it to `/etc/systemd/system/`
  again and run `sudo systemctl daemon-reload` first.
- Uninstall: `sudo systemctl disable --now slvideo`,
  `sudo rm /etc/systemd/system/slvideo.service`,
  `sudo rm -r /var/lib/jellyfin/slvideo`, remove the reverse proxy path, and
  in Jellyfin delete the `slvideo` API key (*Dashboard → API Keys*) and the
  "Second Life" device (*Dashboard → Devices*).

## Notes and limits

- As a shared device, slvideo has no user of its own, so Jellyfin records no
  resume points or watched status for what plays in Second Life.
- Every avatar watching downloads its own copy of the stream: upload ≈
  bitrate × viewers, not × screens. `SLVIDEO_MAX_BITRATE` caps the bitrate. See the
  [traffic addendum](#addendum-traffic-bandwidth-and-a-cloud-cache).
- When a transcoded item repeats (Jellyfin's repeat button), it is transcoded
  again on every pass. The 5-minute idle stop ends it once nobody watches.
- After casting, Jellyfin's web player doesn't follow the progress in its
  remote-control view, though Jellyfin itself has the right position and the
  buttons work.
- Jellyfin's volume commands are ignored. Each avatar sets their own media
  volume in their viewer.
- A viewer can occasionally get stuck with no media on the face. The
  screen's **Reset** menu item fixes it.

## Addendum: traffic, bandwidth and a cloud cache

### What to expect

A screen in Second Life is not one shared video. Every avatar near it with
media turned on runs its own small web browser inside their viewer, and that
browser makes its **own connection** to your server and downloads its **own
copy** of the video. Three avatars watching one screen are three
connections and three streams; what counts is viewers, not screens:

> upload ≈ stream bitrate × number of avatars watching

The stream bitrate is at most `SLVIDEO_MAX_BITRATE` (default 8 Mb/s). Files
under that limit in MP4 or WebM are sent as they are, often at 2–6 Mb/s;
anything else is transcoded to about the limit.

| Viewers | Upload at 4 Mb/s | Upload at 8 Mb/s | Data for a 2-hour film at 8 Mb/s |
|---:|---:|---:|---:|
| 1 | 4 Mb/s | 8 Mb/s | 7 GB |
| 5 | 20 Mb/s | 40 Mb/s | 36 GB |
| 10 | 40 Mb/s | 80 Mb/s | 72 GB |
| 25 | 100 Mb/s | 200 Mb/s | 180 GB |

Some things to know:

- **CPU doesn't grow with viewers.** Jellyfin transcodes each item once, no
  matter how many avatars watch it. Only the upload multiplies.
- **When the upload runs out, everyone suffers.** Viewers fall behind, stall
  and seek to catch up. Many home connections upload only 10–40 Mb/s, which
  is a handful of viewers. Fiber is often symmetrical and copes much better.
- **Avatars count even when they aren't watching closely.** Anyone nearby
  with media auto-play on loads the stream.
- **Repeat costs the same every pass.** A transcoded item on repeat is
  transcoded and sent again each time, until nobody has watched for
  `SLVIDEO_IDLE_STOP_MINUTES` (5).
- **Data caps.** Check whether your ISP limits monthly traffic.
- The [statistics display](#8-statistics-display-optional) shows the live
  numbers: **Total** is the upload slvideo is causing right now.

Lowering `SLVIDEO_MAX_BITRATE` (for example to `4000000`) halves the load,
at some cost in picture quality.

### A cache on a cloud VM

If your server is at home, a small cloud virtual machine (VPS) with a cache
can take the load off your connection. The VM is the public address that
Second Life viewers use. It fetches each piece of video from home **once**
and hands it to every viewer from its own, much faster connection:

```
                 once per chunk                 once per viewer
home: slvideo  ───────────────▶  cloud VM: Caddy + nginx cache  ───────────▶  SL viewers
     + Jellyfin   (≤ 12 Mb/s)      (stores recent video on disk)               (N × bitrate)
```

With everyone watching together, home uploads about one stream (capped at
12 Mb/s in the example config) however many avatars are watching. The VM's
own bandwidth then becomes the limit. In one test, a VM with 2 vCPUs and
4 GB of RAM served about 320 Mb/s over HTTPS, roughly 40 viewers at 8 Mb/s.
Check your provider's traffic allowance and the price per extra GB: the
table above is now the VM's traffic.

How it fits together:

- The VM runs **Caddy** for HTTPS and **nginx** for the cache (Debian's
  `nginx-light` package includes the needed `slice` module).
- Caddy sends `/sl/media/*` (the video itself) to the nginx cache and
  everything else under `/sl/` (player page, websocket, still image,
  `/stats`) straight to slvideo at home.
- nginx keeps recent video on the VM's disk (15 GB, kept 24 hours after last
  use, in the example). A file played as it is (MP4/WebM) is reused when the
  same item is cast again; transcoded video is new for every cast, so it's
  shared only among the viewers of that cast. Before serving anything,
  cached or not, it asks
  slvideo (`/check/...`) whether the request belongs to the current cast,
  so video stays private to whatever is on the screen right now.
- At home, slvideo listens on `0.0.0.0`, and the router forwards TCP port
  8099 to it, **only from the VM's address** if your router can restrict a
  forward by source. Otherwise allow only the VM's address in the server's
  firewall (see below).

Choosing a provider, creating and securing the VM, and building a home lab
around it are outside the scope of this guide. The steps below assume you
already have a Debian or Ubuntu VM with SSH access.

Setting it up (assumes a fresh Debian or Ubuntu VM with a DNS name, here
`video.example.com`, pointing at it, and ports 80 and 443 open):

1. At home: set `SLVIDEO_LISTEN_HOST=0.0.0.0` in `slvideo.env`, restart
   slvideo, and forward TCP port 8099 from your router to the server,
   limited to the VM's address. If your home address changes, give it a
   dynamic DNS name (here `home.example.net`).
2. On the VM, install Caddy (see caddyserver.com for its package
   repository) and `nginx-light`. Remove nginx's default site
   (`/etc/nginx/sites-enabled/default`), since it would clash with Caddy on
   port 80.
3. Copy `deploy/nginx-cache.conf.example` to
   `/etc/nginx/conf.d/slvideo-cache.conf` and change `home.example.net` to
   your home address. Then:
   ```
   sudo install -d -m 700 -o www-data -g www-data /var/cache/nginx/slvideo
   sudo nginx -t && sudo systemctl enable --now nginx
   ```
4. Put this in `/etc/caddy/Caddyfile` and `sudo systemctl reload caddy`:
   ```
   video.example.com {
       redir /sl /sl/
       handle_path /sl/* {
           # Video through the cache.
           handle /media/* {
               reverse_proxy 127.0.0.1:8100
           }
           # Player page, websocket, still image, stats: straight home.
           handle {
               reverse_proxy home.example.net:8099
           }
       }
   }
   ```
5. The player URL is now `https://video.example.com/sl/`. Use it in the
   screen and statistics scripts.
6. Cast something and watch `/var/log/nginx/slvideo-cache.log` on the VM:
   the first screen's requests show `MISS`, the others `HIT`.

The link between the VM and home is plain HTTP. The video's URLs carry only
a random per-cast token that stops working when the cast ends, never your
Jellyfin credentials, but if you'd rather encrypt that leg, connect the two
over a VPN such as WireGuard and use the VPN address instead of
`home.example.net`.

## Addendum: ports, firewalls and forwarding

A short orientation only: router menus differ, and anything beyond the
basics (VLANs, VPNs, a home lab) is outside the scope of this guide.

For a server at home, three things stand between the internet and slvideo:

1. **The router.** Your home network shares one public address. To let
   outsiders reach the server, add a **port forward** in the router's
   settings (often under *NAT*, *Port forwarding* or *Virtual servers*):
   external TCP port → the server's local address and port. Which port
   depends on your setup:
   - behind your own reverse proxy (option A): 443, and 80 for getting
     certificates, to the reverse proxy;
   - direct (option B): 8099 to slvideo;
   - cloud cache (option C): 8099 to slvideo, limited to the VM's address
     if the router allows it.

   Give the server a fixed local address (a DHCP reservation in the router)
   so the forward keeps pointing at it.
2. **The server's firewall.** If the server runs one, allow the same port.
   With `ufw`, for example:
   ```
   sudo ufw allow 8099/tcp                            # anyone
   sudo ufw allow from 203.0.113.10 to any port 8099 proto tcp   # only the VM
   ```
   (203.0.113.10 stands for your VM's address.)
3. **slvideo's listen address.** `SLVIDEO_LISTEN_HOST=127.0.0.1` accepts
   only connections from the same machine, which is right when a reverse
   proxy on that machine sits in front. For a forward from the router, use
   `0.0.0.0`.

Things that commonly get in the way:

- **Changing home address.** Most home connections get a new public address
  now and then. A dynamic DNS service gives it a stable name.
- **CGNAT.** Some providers (many mobile and fiber ISPs) share one public
  address among many customers, and port forwards can't work. If your
  router's WAN address doesn't match what "what is my IP" sites show, you're
  probably behind CGNAT: ask the ISP for a public address, or use a cloud VM
  that your server connects out to over a VPN.
- **Blocked ports.** Some ISPs block incoming ports 80 and 443 on home
  plans. A different external port, or a cloud VM, gets around it.
- Forward only what you need. slvideo itself exposes nothing but the player
  and the current cast; don't forward Jellyfin's own port unless you mean to
  publish Jellyfin as well.

Testing from inside your own network can be misleading, because many routers
don't loop a connection to their own public address back in. Test the
player URL from a phone on mobile data instead.

## Tests

For working on slvideo itself; a server install doesn't need them. From a
clone of this repository, on any machine (no Jellyfin needed):

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt pytest playwright
.venv/bin/playwright install chromium
.venv/bin/python -m pytest -q
```

- `tests/test_slvideo.py` runs the server against a fake Jellyfin: casting,
  queues and repeat, sign-in modes, skipping unplayable items, resuming after
  a restart, the idle stop, `/stats`, and the media relay's lockdown (wrong
  tokens, other items and other Jellyfin paths are refused).
- `tests/test_browser_sync.py` opens two headless Chromium players, the second
  joining late, and checks that they stay in step. It makes its own 90-second
  test clip with ffmpeg on the first run (kept in `tests/media/`) and is
  skipped if Playwright or ffmpeg is missing.

## Credits and license

slvideo was written by [Claude Code](https://claude.com/claude-code)
(Anthropic's Claude Opus 5.5 model).

Released under [CC0 1.0](LICENSE): public domain, do what you like.
The bundled `slvideo/static/hls.min.js` is [hls.js](https://github.com/video-dev/hls.js)
1.7.4, which is under the Apache License 2.0 (`slvideo/static/hls.LICENSE`),
not CC0.
