"""HTTP side: the player page, the viewer websocket, and the media proxy.

Every URL here is relative, so the app works behind any path prefix (the
reverse proxy maps https://.../sl/ to this server's /).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import time
from typing import Any

import aiohttp
from aiohttp import web

from .config import STATIC_DIR, Config
from .jellyfin import Jellyfin, State
from .player import Player, strip_credentials

log = logging.getLogger(__name__)

FORWARD_REQUEST_HEADERS = ("Range", "If-Range", "If-None-Match", "If-Modified-Since")
FORWARD_RESPONSE_HEADERS = (
    "Content-Type",
    "Content-Length",
    "Content-Range",
    "Accept-Ranges",
    "Last-Modified",
    "ETag",
)
STATIC_FILES = {"player.js": "text/javascript", "hls.min.js": "text/javascript"}

CFG = web.AppKey("cfg", Config)
PLAYER = web.AppKey("player", Player)
HTTP = web.AppKey("http", aiohttp.ClientSession)
CLIENTS = web.AppKey("clients", set)
SOCKETS = web.AppKey("sockets", set)


def create_app(cfg: Config) -> web.Application:
    app = web.Application()
    app[CFG] = cfg
    app[CLIENTS] = set()
    app[SOCKETS] = set()
    app.cleanup_ctx.append(_lifecycle)
    app.on_shutdown.append(_close_viewers)
    app.router.add_get("/", index)
    app.router.add_get("/idle", idle_image)
    app.router.add_get("/state", state)
    app.router.add_get("/time", clock)
    app.router.add_get("/ws", websocket)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/stats", stats)
    app.router.add_route("*", "/media/{token}/{path:.*}", media)
    app.router.add_get("/check/{token}/{path:.*}", check)
    app.router.add_get("/{name}", static_file)
    return app


async def _lifecycle(app: web.Application):
    cfg = app[CFG]
    # The media proxy relays bytes untouched; the API client wants decoded JSON.
    http = aiohttp.ClientSession(
        auto_decompress=False,
        timeout=aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=120),
    )
    api = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=60))
    jf = Jellyfin(cfg, State(cfg.state_dir), api)
    player = Player(cfg, jf)
    app[HTTP] = http
    app[PLAYER] = player
    player.listeners.append(lambda msg: _broadcast(app, msg))
    player.viewer_count = lambda: len(app[CLIENTS])
    tasks = [
        asyncio.create_task(player.tick_forever()),
        asyncio.create_task(_connect_when_signed_in(jf, player)),
    ]
    yield
    for t in tasks:
        t.cancel()
    await http.close()
    await api.close()


async def _close_viewers(app: web.Application) -> None:
    """On shutdown, close viewer websockets: the server waits for every open
    handler to finish, and these never would (players reconnect by themselves)."""
    for ws in list(app[SOCKETS]):
        await ws.close(code=aiohttp.WSCloseCode.GOING_AWAY, message=b"restarting")


async def _connect_when_signed_in(jf: Jellyfin, player: Player) -> None:
    """Connect to Jellyfin; if `slvideo login` hasn't been run yet, wait for it."""
    if not jf.token:
        log.error("not signed in to Jellyfin: run `slvideo login`; showing the idle image until then")
    while not jf.token:
        await asyncio.sleep(5)
        tok = jf.state.load_token()
        if tok:
            jf.reload_token()
    # Resuming may wait for Jellyfin; meanwhile, be a cast target already.
    restore = asyncio.create_task(player.restore())
    try:
        await jf.run(player.handle)
    finally:
        restore.cancel()


def _page_version() -> str:
    """Changes whenever the player page or its scripts do, so open players
    know to reload after a deploy."""
    h = hashlib.sha256()
    for name in ("index.html", *STATIC_FILES):
        h.update((STATIC_DIR / name).read_bytes())
    return h.hexdigest()[:12]


PAGE_VERSION = _page_version()


def _with_idle(app: web.Application, msg: dict[str, Any]) -> dict[str, Any]:
    if msg.get("type") == "state":
        try:
            v = int(app[CFG].idle_image.stat().st_mtime)
        except OSError:
            v = 0
        msg = {**msg, "idle": f"idle?v={v}", "page": PAGE_VERSION}
    return msg


def _broadcast(app: web.Application, msg: dict[str, Any]) -> None:
    data = json.dumps(_with_idle(app, msg))
    for q in list(app[CLIENTS]):
        q.put_nowait(data)


# -- pages ------------------------------------------------------------------


NO_CACHE = {"Cache-Control": "no-cache"}

# Seconds a viewer may send nothing before it is dropped (pages ping every 15 s).
VIEWER_SILENCE = 40


async def index(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(STATIC_DIR / "index.html", headers=NO_CACHE)


async def static_file(request: web.Request) -> web.StreamResponse:
    name = request.match_info["name"]
    if name not in STATIC_FILES:
        raise web.HTTPNotFound()
    return web.FileResponse(STATIC_DIR / name, headers={**NO_CACHE, "Content-Type": STATIC_FILES[name]})


async def idle_image(request: web.Request) -> web.StreamResponse:
    path = request.app[CFG].idle_image
    if not path.is_file():
        raise web.HTTPNotFound()
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return web.FileResponse(path, headers={"Cache-Control": "max-age=86400", "Content-Type": ctype})


async def state(request: web.Request) -> web.Response:
    return web.json_response(_with_idle(request.app, request.app[PLAYER].snapshot()), headers=NO_CACHE)


async def clock(request: web.Request) -> web.Response:
    return web.json_response({"t": request.query.get("t"), "s": time.time() * 1000}, headers=NO_CACHE)


async def healthz(request: web.Request) -> web.Response:
    return web.Response(text="ok")


async def websocket(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    app = request.app
    q: asyncio.Queue[str] = asyncio.Queue()
    app[CLIENTS].add(q)
    app[SOCKETS].add(ws)
    q.put_nowait(json.dumps(_with_idle(app, app[PLAYER].snapshot())))

    async def sender() -> None:
        while True:
            await ws.send_str(await q.get())

    send_task = asyncio.create_task(sender())
    try:
        while True:
            # A live page pings every 15 s. One that goes quiet is gone (closed, or frozen
            # by its browser after a reload: the browser still answers protocol pings, so
            # the heartbeat alone never notices), so stop counting it as a viewer.
            try:
                msg = await ws.receive(timeout=VIEWER_SILENCE)
            except asyncio.TimeoutError:
                log.info("viewer %x silent for %d s: dropped", id(ws) & 0xFFFF, VIEWER_SILENCE)
                app[CLIENTS].discard(q)  # before closing: a frozen page never answers the close
                await ws.close()
                break
            if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING,
                            aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                break
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except ValueError:
                continue
            if data.get("type") == "ping":
                q.put_nowait(json.dumps({"type": "pong", "t": data.get("t"), "s": time.time() * 1000}))
            elif data.get("type") == "report":
                # What the viewer's browser can play and how it's doing; for troubleshooting.
                log.info("viewer %x %s: %s", id(ws) & 0xFFFF, str(data.get("reason"))[:20],
                         json.dumps({k: data.get(k) for k in ("state", "caps") if data.get(k)})[:1500])
    finally:
        app[CLIENTS].discard(q)
        app[SOCKETS].discard(ws)
        send_task.cancel()
    return ws


async def stats(request: web.Request) -> web.Response:
    """Numbers for the in-world stats display: the stream's bitrate (bits/s), connected
    viewers (one per avatar watching), and their product (what the server sends out). Nothing else about the cast."""
    c = request.app[PLAYER].current
    n = len(request.app[CLIENTS])
    rate = c.bitrate if c else 0
    return web.json_response(
        {"mode": "video" if c else "idle", "bitrate": rate, "viewers": n, "total": rate * n},
        headers=NO_CACHE,
    )


# -- media proxy --------------------------------------------------------------


async def check(request: web.Request) -> web.Response:
    """Token check for an optional media cache in front of slvideo (nginx
    auth_request; see deploy/nginx-cache.conf.example).

    The cache keys media by item, not by token, so a re-cast reuses what it
    already holds; before serving anything, nginx asks here whether the
    request's token may fetch that path right now. Same rule as media(), but
    it never contacts Jellyfin: 204 yes, 403 no.
    """
    token = request.match_info["token"]
    path = "/" + request.match_info["path"]
    if ".." in path or not request.app[PLAYER].allows(token, path):
        raise web.HTTPForbidden()
    return web.Response(status=204, headers=NO_CACHE)


async def media(request: web.Request) -> web.StreamResponse:
    """Relay the current item's stream from Jellyfin, adding our credentials.

    Only GET/HEAD on /Videos/<current item id>/... with the current random
    token is allowed; everything else is a 404, so the rest of Jellyfin stays
    out of reach.
    """
    if request.method not in ("GET", "HEAD"):
        raise web.HTTPMethodNotAllowed(request.method, ["GET", "HEAD"])
    app = request.app
    player = app[PLAYER]
    token = request.match_info["token"]
    path = "/" + request.match_info["path"]
    if ".." in path or not player.allows(token, path):
        raise web.HTTPNotFound()
    query = strip_credentials("?" + request.query_string).lstrip("?") if request.query_string else ""
    url = app[CFG].jellyfin_url + path + (f"?{query}" if query else "")
    headers = {h: request.headers[h] for h in FORWARD_REQUEST_HEADERS if h in request.headers}
    headers["Authorization"] = player.jf.auth_header()
    headers["Accept-Encoding"] = "identity"

    async with app[HTTP].request(request.method, url, headers=headers, allow_redirects=False) as r:
        if r.status >= 300 and r.status not in (304,):
            log.warning("jellyfin answered %s for %s", r.status, path)
            raise web.HTTPBadGateway() if r.status >= 500 else web.HTTPNotFound()
        is_playlist = path.lower().endswith(".m3u8") or "mpegurl" in (r.content_type or "").lower()
        if is_playlist and request.method == "GET":
            text = strip_credentials(await r.text())
            return web.Response(text=text, content_type="application/vnd.apple.mpegurl", headers=NO_CACHE)
        resp = web.StreamResponse(status=r.status)
        for h in FORWARD_RESPONSE_HEADERS:
            if h in r.headers:
                resp.headers[h] = r.headers[h]
        await resp.prepare(request)
        if request.method == "GET":
            async for chunk in r.content.iter_chunked(64 * 1024):
                await resp.write(chunk)
        await resp.write_eof()
        return resp
