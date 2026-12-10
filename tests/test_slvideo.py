"""End-to-end tests against a fake Jellyfin.

Covers the things that matter most: a "Play" pushed from Jellyfin reaches
viewers, the shared timeline behaves, and the media proxy never leaks the
Jellyfin token or serves anything but the current item.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from slvideo.config import Config
from slvideo.player import first_artist, strip_credentials
from slvideo.web import CLIENTS, PLAYER, create_app

SECRET = "SECRETTOKEN123"
SECRET2 = "SECONDTOKEN456"  # a later sign-in
MOVIE = "a" * 32  # an mp4 that plays directly
SHOW = "b" * 32  # an mkv that needs a transcode
OTHER = "c" * 32  # never pushed
REFUSED = "d" * 32  # Jellyfin refuses to play it (403)
PAYLOAD = bytes(range(256)) * 400


def dashed(iid: str) -> str:
    """Jellyfin's other spelling of an id, as used in transcoding URLs."""
    return f"{iid[:8]}-{iid[8:12]}-{iid[12:16]}-{iid[16:20]}-{iid[20:]}"


class FakeJellyfin:
    def __init__(self):
        self.reports: list[tuple[str, dict]] = []
        self.ws: web.WebSocketResponse | None = None
        self.ws_ready = asyncio.Event()
        self.seen_auth: list[str] = []
        self.seen_users: list[str | None] = []
        self.playback_users: list[tuple[str, str | None]] = []  # (item id, userId) per PlaybackInfo
        self.unavailable = 0  # answer this many PlaybackInfo calls with 503
        self.playback_bodies: list[dict] = []  # PlaybackInfo request bodies
        app = web.Application(middlewares=[self.check_auth])
        app.router.add_post("/Sessions/Capabilities/Full", self.ok)
        app.router.add_get("/socket", self.socket)
        app.router.add_get("/Items/{id}", self.item)
        app.router.add_post("/Items/{id}/PlaybackInfo", self.playback_info_checked)
        app.router.add_get("/Users", self.users)
        app.router.add_get("/videos/{id}/master.m3u8", self.master)
        app.router.add_get("/Videos/{id}/stream", self.stream)
        app.router.add_post("/Sessions/Playing", self.report)
        app.router.add_post("/Sessions/Playing/Progress", self.report)
        app.router.add_post("/Sessions/Playing/Stopped", self.report)
        app.router.add_delete("/Videos/ActiveEncodings", self.ok)
        self.app = app

    @web.middleware
    async def check_auth(self, request, handler):
        auth = request.headers.get("Authorization", "")
        # Like newer Jellyfin: the token only counts in the header.
        ok = any(f'Token="{t}"' in auth for t in (SECRET, SECRET2)) and "api_key" not in request.query
        self.seen_users.append(request.query.get("userId"))
        self.seen_auth.append(request.path)
        if not ok:
            raise web.HTTPUnauthorized()
        resp = await handler(request)
        if isinstance(resp, web.Response) and resp.content_type == "application/json":
            resp.enable_compression()  # real Jellyfin gzips its JSON
        return resp

    async def ok(self, request):
        return web.Response(status=204)

    async def socket(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"MessageType": "ForceKeepAlive", "Data": 60})
        self.ws = ws
        self.ws_ready.set()
        async for _ in ws:
            pass
        return ws

    async def push(self, mtype, data):
        await self.ws.send_json({"MessageType": mtype, "Data": data})

    async def users(self, request):
        return web.json_response([
            {"Id": "viewer9", "Policy": {"IsAdministrator": False}},
            {"Id": "admin7", "Policy": {"IsAdministrator": True}},
        ])

    async def playback_info_checked(self, request):
        # Real Jellyfin answers 400 when it doesn't know which user it's for.
        if not request.query.get("userId"):
            return web.Response(status=400, text="Error processing request.")
        self.playback_bodies.append(await request.json())
        if self.unavailable:
            self.unavailable -= 1
            return web.Response(status=503, text="Starting up")
        self.playback_users.append((request.match_info["id"], request.query.get("userId")))
        if request.match_info["id"] == REFUSED:
            return web.Response(status=403, text="Forbidden")
        return await self.playback_info(request)

    async def item(self, request):
        iid = request.match_info["id"]
        return web.json_response(
            {"Id": iid, "Name": f"Item {iid[0]}", "Type": "Movie", "MediaType": "Video", "RunTimeTicks": 600 * 10**7}
        )

    async def playback_info(self, request):
        iid = request.match_info["id"]
        if iid == MOVIE:
            ms = {"Id": iid, "Container": "mp4", "SupportsDirectPlay": True, "SupportsDirectStream": True,
                  "RunTimeTicks": 600 * 10**7, "DefaultAudioStreamIndex": 1, "Bitrate": 2_700_000}
        else:
            ms = {"Id": iid, "Container": "mkv", "SupportsDirectPlay": False, "SupportsDirectStream": False,
                  "SupportsTranscoding": True, "RunTimeTicks": 600 * 10**7,
                  "TranscodingUrl": f"/videos/{dashed(iid)}/master.m3u8?DeviceId=dev&MediaSourceId={iid}&api_key={SECRET}&VideoCodec=h264&VideoBitrate=7616000&AudioBitrate=128000"}
        return web.json_response({"MediaSources": [ms], "PlaySessionId": "ps1"})

    async def master(self, request):
        assert "api_key" not in request.query
        return web.Response(
            text=f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nmain.m3u8?DeviceId=dev&api_key={SECRET}&x=1\n",
            content_type="application/vnd.apple.mpegurl",
        )

    async def stream(self, request):
        rng = request.headers.get("Range")
        if rng:
            start = int(rng.split("=")[1].split("-")[0])
            body = PAYLOAD[start:]
            return web.Response(status=206, body=body, content_type="video/mp4",
                                headers={"Content-Range": f"bytes {start}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}",
                                         "Accept-Ranges": "bytes"})
        return web.Response(body=PAYLOAD, content_type="video/mp4", headers={"Accept-Ranges": "bytes"})

    async def report(self, request):
        self.reports.append((request.path, await request.json()))
        return web.Response(status=204)


@pytest.fixture
def run():
    loop = asyncio.new_event_loop()
    yield loop.run_until_complete
    loop.close()


async def start(app, port=0):
    runner = web.AppRunner(app, shutdown_timeout=1)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}"


async def setup_pair(tmp_path: Path, **cfg_changes):
    fake = FakeJellyfin()
    jf_runner, jf_url = await start(fake.app)
    state = tmp_path / "state"
    state.mkdir()
    # Signed in as a shared device (API key), as the README sets it up.
    (state / "token.json").write_text(json.dumps({"token": SECRET, "user_id": None, "user_name": None, "kind": "api key"}))
    cfg = Config(
        jellyfin_url=jf_url, listen_host="127.0.0.1", listen_port=0, state_dir=state,
        idle_image=tmp_path / "idle.jpg", device_name="Second Life", max_bitrate=8_000_000,
        max_width=1920, start_delay=1.0, seek_delay=0.5,
    )
    if cfg_changes:
        import dataclasses
        cfg = dataclasses.replace(cfg, **cfg_changes)
    (tmp_path / "idle.jpg").write_bytes(b"\xff\xd8fakejpeg")
    app = create_app(cfg)
    sl_runner, sl_url = await start(app)
    await asyncio.wait_for(fake.ws_ready.wait(), 5)
    return fake, app, sl_url, [jf_runner, sl_runner]


def test_strip_credentials():
    assert strip_credentials("a?api_key=X&b=1") == "a?b=1"
    assert strip_credentials("a?b=1&api_key=X") == "a?b=1"
    assert strip_credentials("a?b=1&ApiKey=X&c=2") == "a?b=1&c=2"
    assert strip_credentials('URI="x.m3u8?api_key=Y"') == 'URI="x.m3u8"'


def test_first_artist_only_for_music():
    assert first_artist({"Type": "MusicVideo", "Name": "Artist - Song", "Artists": ["Artist", "Guest"]}) == "Artist"
    assert first_artist({"Type": "Audio", "Artists": ["Singer"]}) == "Singer"
    assert first_artist({"Type": "MusicVideo"}) == ""
    assert first_artist({"Type": "Movie", "Artists": ["Someone"]}) == ""


def test_idle_then_play_file(run, tmp_path):
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(url + "/ws") as ws:
                first = await ws.receive_json(timeout=5)
                assert first["mode"] == "idle"
                async with http.get(url + "/" + first["idle"]) as r:
                    assert r.status == 200 and r.content_type == "image/jpeg"

                await fake.push("Play", {"ItemIds": [MOVIE], "PlayCommand": "PlayNow", "StartPositionTicks": 0})
                st = await ws.receive_json(timeout=5)
                assert st["mode"] == "video"
                v = st["video"]
                assert v["kind"] == "file" and v["duration"] == 600
                assert SECRET not in json.dumps(st)
                # start delay: the clock starts a second from now
                assert v["at"] > time.time() * 1000 + 500

                # the stream comes through, with ranges, and without the token
                async with http.get(f"{url}/{v['src']}", headers={"Range": "bytes=100-"}) as r:
                    assert r.status == 206
                    assert await r.read() == PAYLOAD[100:]
                    assert SECRET not in str(r.headers)

                # nothing else in Jellyfin is reachable
                token = v["src"].split("/")[1]
                for bad in (
                    f"/media/{token}/Videos/{OTHER}/stream?static=true",
                    f"/media/{token}/Users/u1/Items",
                    f"/media/wrongtoken/Videos/{MOVIE}/stream?static=true",
                    f"/media/{token}/Videos/{MOVIE}/../../System/Info",
                ):
                    async with http.get(url + bad) as r:
                        assert r.status == 404, bad

                # the cache's token check: yes for the current item, no for anything else
                n_requests = len(fake.seen_auth)
                async with http.get(f"{url}/check/{token}/Videos/{MOVIE}/stream?static=true") as r:
                    assert r.status == 204
                for bad in (
                    f"/check/{token}/Videos/{OTHER}/stream?static=true",
                    f"/check/{token}/Users/u1/Items",
                    f"/check/wrongtoken/Videos/{MOVIE}/stream?static=true",
                    f"/check/{token}/Videos/{MOVIE}/../../System/Info",
                ):
                    async with http.get(url + bad) as r:
                        assert r.status == 403, bad
                assert len(fake.seen_auth) == n_requests  # the check never asks Jellyfin

                await fake.push("Playstate", {"Command": "Pause"})
                st = await ws.receive_json(timeout=5)
                assert st["video"]["paused"] is True
                await fake.push("Playstate", {"Command": "Seek", "SeekPositionTicks": 120 * 10**7})
                st = await ws.receive_json(timeout=5)
                assert st["video"]["pos"] == 120

                await fake.push("Playstate", {"Command": "Stop"})
                st = await ws.receive_json(timeout=5)
                assert st["mode"] == "idle"
                # the old stream URL is dead
                async with http.get(f"{url}/{v['src']}") as r:
                    assert r.status == 404
                async with http.get(f"{url}/check/{token}/Videos/{MOVIE}/stream?static=true") as r:
                    assert r.status == 403

        kinds = [p.rsplit("/", 1)[-1] for p, _ in fake.reports]
        assert kinds[0] == "Playing" and kinds[-1] == "Stopped"
        assert fake.reports[-1][1]["PositionTicks"] == 120 * 10**7
        for r in reversed(runners):
            await r.cleanup()

    run(body())


def test_transcode_playlist_is_scrubbed(run, tmp_path):
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(url + "/ws") as ws:
                await ws.receive_json(timeout=5)
                await fake.push("Play", {"ItemIds": [SHOW], "PlayCommand": "PlayNow"})
                v = (await ws.receive_json(timeout=5))["video"]
                assert v["kind"] == "hls"
                assert SECRET not in v["src"]
                async with http.get(f"{url}/{v['src']}") as r:
                    assert r.status == 200
                    text = await r.text()
                assert "main.m3u8?DeviceId=dev&x=1" in text
                assert SECRET not in text
        for r in reversed(runners):
            await r.cleanup()

    run(body())


def test_queue_advances_and_late_joiner_position(run, tmp_path):
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        player = app[PLAYER]
        await fake.push("Play", {"ItemIds": [MOVIE, SHOW], "PlayCommand": "PlayNow", "StartPositionTicks": 595 * 10**7})
        for _ in range(50):
            await asyncio.sleep(0.1)
            if player.current:
                break
        assert player.current.item_id == MOVIE
        # A late joiner asking now gets a snapshot that puts it at the same spot.
        async with aiohttp.ClientSession() as http:
            async with http.get(url + "/state") as r:
                snap = await r.json()
        v = snap["video"]
        expected = v["pos"] + max(0, time.time() * 1000 - v["at"]) / 1000
        assert abs(expected - player.position()) < 0.2
        # 5 s left plus 1 s start delay: it moves on to the next item.
        for _ in range(100):
            await asyncio.sleep(0.1)
            if player.current and player.current.item_id == SHOW:
                break
        assert player.current.item_id == SHOW
        for r in reversed(runners):
            await r.cleanup()

    run(body())


def test_new_sign_in_is_picked_up(run, tmp_path):
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        jf = app[PLAYER].jf
        fake.ws_ready.clear()
        (jf.state.token_file).write_text(json.dumps({"token": SECRET2, "user_id": None, "user_name": None}))
        await asyncio.wait_for(fake.ws_ready.wait(), 15)  # reconnected
        assert jf.token == SECRET2 and jf.user_id is None
        for r in reversed(runners):
            await r.cleanup()

    run(body())


def test_items_are_fetched_as_the_caster(run, tmp_path):
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        fake.seen_users.clear()
        await fake.push("Play", {"ItemIds": [MOVIE], "PlayCommand": "PlayNow", "ControllingUserId": "caster1"})
        for _ in range(50):
            await asyncio.sleep(0.1)
            if app[PLAYER].current:
                break
        assert "caster1" in fake.seen_users and "u1" not in fake.seen_users
        for r in reversed(runners):
            await r.cleanup()

    run(body())


def test_queued_items_play_as_whoever_queued_them(run, tmp_path):
    """One person casts, another adds to the queue: the added item is played as
    the second person (the first may not be allowed to see it)."""
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        player = app[PLAYER]
        await fake.push("Play", {"ItemIds": [MOVIE], "PlayCommand": "PlayNow", "ControllingUserId": "caster1"})
        for _ in range(50):
            await asyncio.sleep(0.1)
            if player.current:
                break
        await fake.push("Play", {"ItemIds": [SHOW], "PlayCommand": "PlayNext", "ControllingUserId": "caster2"})
        for _ in range(50):
            await asyncio.sleep(0.1)
            if len(player.queue) == 2:
                break
        assert player.current.item_id == MOVIE and player.controller == "caster1"
        saved = json.loads((tmp_path / "state" / "playback.json").read_text())
        assert [i["Id"] for i in saved["queue"]] == [MOVIE, SHOW], "additions are saved right away"
        await fake.push("Playstate", {"Command": "NextTrack"})
        for _ in range(50):
            await asyncio.sleep(0.1)
            if player.current and player.current.item_id == SHOW:
                break
        assert player.current.item_id == SHOW
        assert (MOVIE, "caster1") in fake.playback_users
        assert (SHOW, "caster2") in fake.playback_users and (SHOW, "caster1") not in fake.playback_users
        # Added without a caster: played as the queue's starter, not as nobody.
        await fake.push("Play", {"ItemIds": [OTHER], "PlayCommand": "PlayLast",
                                 "ControllingUserId": "00000000000000000000000000000000"})
        for _ in range(50):
            await asyncio.sleep(0.1)
            if len(player.queue) == 3:
                break
        await fake.push("Playstate", {"Command": "NextTrack"})
        for _ in range(50):
            await asyncio.sleep(0.1)
            if player.current and player.current.item_id == OTHER:
                break
        assert (OTHER, "caster1") in fake.playback_users
        # The queue's owners survive a restart.
        saved = json.loads((tmp_path / "state" / "playback.json").read_text())
        assert [i.get("SlvideoCaster") for i in saved["queue"]] == ["caster1", "caster2", None]
        for r in reversed(runners):
            await r.cleanup()

    run(body())


def test_unplayable_items_are_skipped(run, tmp_path):
    """An item Jellyfin refuses is skipped; a queue with nothing playable left
    stops and screens go idle, instead of hanging with nothing on screen."""
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        player = app[PLAYER]
        await fake.push("Play", {"ItemIds": [MOVIE, REFUSED, SHOW], "PlayCommand": "PlayNow"})
        for _ in range(50):
            await asyncio.sleep(0.1)
            if player.current:
                break
        await fake.push("Playstate", {"Command": "NextTrack"})
        for _ in range(50):
            await asyncio.sleep(0.1)
            if player.current and player.current.item_id == SHOW:
                break
        assert player.current.item_id == SHOW and player.index == 2
        # Only refused items: nothing plays, the queue is cleared, screens are idle.
        await fake.push("Play", {"ItemIds": [REFUSED], "PlayCommand": "PlayNow"})
        for _ in range(50):
            await asyncio.sleep(0.1)
            if player.current is None:
                break
        assert player.current is None and player.queue == []
        async with aiohttp.ClientSession() as http:
            async with http.get(url + "/state") as r:
                assert (await r.json())["mode"] == "idle"
        for r in reversed(runners):
            await r.cleanup()

    run(body())


def test_restore_waits_for_jellyfin_and_keeps_the_saved_state(run, tmp_path, monkeypatch):
    """After a reboot Jellyfin may answer 503 (or not at all) for a while:
    resuming retries, and the saved playback isn't deleted meanwhile."""
    from slvideo.player import Player
    monkeypatch.setattr(Player, "RESTORE_DELAYS", (0.3, 0.3, 0.3))

    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        await fake.push("Play", {"ItemIds": [MOVIE], "PlayCommand": "PlayNow", "StartPositionTicks": 100 * 10**7})
        for _ in range(50):
            await asyncio.sleep(0.1)
            if app[PLAYER].current:
                break
        await runners[1].cleanup()  # stop slvideo, keep the fake Jellyfin
        saved = tmp_path / "state" / "playback.json"
        assert saved.exists()

        fake.unavailable = 2  # the next two PlaybackInfo calls get a 503
        app2 = create_app(app[PLAYER].cfg)
        sl2, url2 = await start(app2)
        await asyncio.sleep(0.2)
        assert saved.exists(), "a failed attempt must not delete the saved state"
        for _ in range(50):
            await asyncio.sleep(0.1)
            if app2[PLAYER].current:
                break
        assert app2[PLAYER].current and app2[PLAYER].current.item_id == MOVIE
        assert fake.unavailable == 0

        # Jellyfin never comes back: give up, but keep the file for next time.
        await sl2.cleanup()
        fake.unavailable = 100
        app3 = create_app(app[PLAYER].cfg)
        sl3, url3 = await start(app3)
        await asyncio.sleep(2)
        assert app3[PLAYER].current is None and saved.exists()
        for r in (sl3, runners[0]):
            await r.cleanup()

    run(body())


def test_malformed_jellyfin_messages_are_ignored(run, tmp_path):
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        await fake.ws.send_str("this is not json")
        await fake.ws.send_str("[1, 2, 3]")
        await fake.push("ForceKeepAlive", "soon")
        await fake.push("Play", {"ItemIds": [MOVIE], "PlayCommand": "PlayNow"})
        for _ in range(50):
            await asyncio.sleep(0.1)
            if app[PLAYER].current:
                break
        assert app[PLAYER].current, "the same connection still takes commands"
        for r in reversed(runners):
            await r.cleanup()

    run(body())


def test_user_sign_in_plays_everything_as_that_user(run, tmp_path):
    """Signed in as a user, the relay fetches with that user's token, so items
    are looked up as that user even when another account cast them."""
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        app[PLAYER].jf.user_id = "u1"
        fake.seen_users.clear()
        await fake.push("Play", {"ItemIds": [MOVIE], "PlayCommand": "PlayNow", "ControllingUserId": "caster1"})
        assert await _wait(lambda: app[PLAYER].current is not None)
        assert "u1" in fake.seen_users and "caster1" not in fake.seen_users
        for r in reversed(runners):
            await r.cleanup()

    run(body())


def test_stops_when_nobody_watches(run, tmp_path):
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path, idle_stop=1.5)
        player = app[PLAYER]
        await fake.push("GeneralCommand", {"Name": "SetRepeatMode", "Arguments": {"RepeatMode": "RepeatOne"}})
        async with aiohttp.ClientSession() as http:
            # Someone is watching: it keeps playing past the idle time.
            async with http.ws_connect(url + "/ws"):
                await fake.push("Play", {"ItemIds": [MOVIE], "PlayCommand": "PlayNow"})
                assert await _wait(lambda: player.current is not None)
                await asyncio.sleep(2.5)
                assert player.current is not None
            # They leave: stopped about 1.5 s later, Jellyfin told, screens idle.
            assert await _wait(lambda: player.current is None)
            assert any(path.endswith("/Stopped") for path, _ in fake.reports)
            async with http.get(url + "/state") as r:
                assert (await r.json())["mode"] == "idle"
        for r in reversed(runners):
            await r.cleanup()

    run(body())


def test_api_key_sign_in_without_caster_uses_an_admin(run, tmp_path):
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        fake.seen_users.clear()
        await fake.push("Play", {"ItemIds": [MOVIE], "PlayCommand": "PlayNow"})  # no ControllingUserId
        for _ in range(50):
            await asyncio.sleep(0.1)
            if app[PLAYER].current:
                break
        assert app[PLAYER].current, "playback should start"
        assert "admin7" in fake.seen_users
        for r in reversed(runners):
            await r.cleanup()

    run(body())


def test_playback_survives_restart(run, tmp_path):
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        await fake.push("Play", {"ItemIds": [MOVIE], "PlayCommand": "PlayNow", "StartPositionTicks": 100 * 10**7})
        for _ in range(50):
            await asyncio.sleep(0.1)
            if app[PLAYER].current:
                break
        await runners[1].cleanup()  # stop slvideo, keep the fake Jellyfin

        app2 = create_app(app[PLAYER].cfg)
        sl2, url2 = await start(app2)
        for _ in range(50):
            await asyncio.sleep(0.1)
            if app2[PLAYER].current:
                break
        p = app2[PLAYER]
        assert p.current and p.current.item_id == MOVIE
        assert 99 <= p.anchor_pos <= 103
        for r in (sl2, runners[0]):
            await r.cleanup()

    run(body())


async def _wait(cond, tries=150):
    for _ in range(tries):
        await asyncio.sleep(0.1)
        if cond():
            return True
    return False


def test_play_on_the_playing_item_clears_the_queue(run, tmp_path):
    """Jellyfin has no clear-queue command for remote players: Play (Resume) for
    the playing item at its current spot drops the rest of the queue and keeps
    playing without a restart. Play from the start still restarts it."""
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        player = app[PLAYER]
        await fake.push("Play", {"ItemIds": [MOVIE, SHOW, OTHER], "PlayCommand": "PlayNow",
                                 "StartPositionTicks": 100 * 10**7})
        assert await _wait(lambda: player.current is not None)
        token, entry = player.current.token, player.current.playlist_item_id
        await fake.push("Play", {"ItemIds": [MOVIE], "PlayCommand": "PlayNow",
                                 "StartPositionTicks": int(player.position() * 10**7) - 5 * 10**7})
        assert await _wait(lambda: len(player.queue) == 1)
        assert player.index == 0 and player.current.token == token, "kept playing, no restart"
        assert player.current.playlist_item_id == entry
        assert abs(player.position() - 100) < 5
        saved = json.loads((tmp_path / "state" / "playback.json").read_text())
        assert [i["Id"] for i in saved["queue"]] == [MOVIE]
        # Play from the start on the same item: a real restart.
        await fake.push("Play", {"ItemIds": [MOVIE], "PlayCommand": "PlayNow", "StartPositionTicks": 0})
        assert await _wait(lambda: player.current and player.current.token != token)
        assert player.position() < 5
        for r in reversed(runners):
            await r.cleanup()

    run(body())


def test_repeat_one_loops_the_item(run, tmp_path):
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        player = app[PLAYER]
        await fake.push("Play", {"ItemIds": [MOVIE, SHOW], "PlayCommand": "PlayNow", "StartPositionTicks": 595 * 10**7})
        assert await _wait(lambda: player.current is not None)
        first_token = player.current.token
        await fake.push("GeneralCommand", {"Name": "SetRepeatMode", "Arguments": {"RepeatMode": "RepeatOne"}})
        assert await _wait(lambda: player.repeat == "RepeatOne")
        # 5 s left plus the start delay: it starts the same item again instead of the next one.
        assert await _wait(lambda: player.current and player.current.token != first_token)
        assert player.current.item_id == MOVIE and player.index == 0
        assert player.position() < 5
        assert any(b.get("RepeatMode") == "RepeatOne" for _, b in fake.reports)
        for r in reversed(runners):
            await r.cleanup()

    run(body())


def test_repeat_keeps_audio_and_subtitles(run, tmp_path):
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        player = app[PLAYER]
        await fake.push("GeneralCommand", {"Name": "SetRepeatMode", "Arguments": {"RepeatMode": "RepeatOne"}})
        assert await _wait(lambda: player.repeat == "RepeatOne")
        await fake.push("Play", {"ItemIds": [SHOW], "PlayCommand": "PlayNow", "StartPositionTicks": 598 * 10**7,
                                 "AudioStreamIndex": 2, "SubtitleStreamIndex": 3})
        assert await _wait(lambda: player.current is not None)
        first_token = player.current.token
        fake.playback_bodies.clear()
        assert await _wait(lambda: player.current and player.current.token != first_token)
        assert fake.playback_bodies, "the item was started again"
        assert all(b.get("AudioStreamIndex") == 2 and b.get("SubtitleStreamIndex") == 3 for b in fake.playback_bodies)
        assert player.current.audio_index == 2 and player.current.subtitle_index == 3
        for r in reversed(runners):
            await r.cleanup()

    run(body())


def test_current_item_matches_its_queue_entry(run, tmp_path):
    """Jellyfin finds the playing entry in NowPlayingQueue by PlaylistItemId."""
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        player = app[PLAYER]
        await fake.push("Play", {"ItemIds": [MOVIE, SHOW], "PlayCommand": "PlayNow"})
        assert await _wait(lambda: player.current is not None)
        await fake.push("Playstate", {"Command": "NextTrack"})
        assert await _wait(lambda: player.current and player.current.item_id == SHOW)
        await fake.push("Playstate", {"Command": "Pause"})
        assert await _wait(lambda: any(b.get("IsPaused") for _, b in fake.reports))
        b = [b for _, b in fake.reports if b.get("IsPaused")][-1]
        ids = [e["PlaylistItemId"] for e in b["NowPlayingQueue"]]
        assert len(set(ids)) == 2 and b["PlaylistItemId"] == ids[1]
        for r in reversed(runners):
            await r.cleanup()

    run(body())


def test_repeat_all_wraps_the_queue(run, tmp_path):
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        player = app[PLAYER]
        await fake.push("GeneralCommand", {"Name": "SetRepeatMode", "Arguments": {"RepeatMode": "RepeatAll"}})
        assert await _wait(lambda: player.repeat == "RepeatAll")
        # last item of the queue, 5 s from its end
        await fake.push("Play", {"ItemIds": [MOVIE, SHOW], "PlayCommand": "PlayNow", "StartIndex": 1,
                                 "StartPositionTicks": 595 * 10**7})
        assert await _wait(lambda: player.current is not None and player.current.item_id == SHOW)
        assert await _wait(lambda: player.current and player.current.item_id == MOVIE)
        assert player.index == 0
        # and with repeat off, the end of the queue stops as before
        await fake.push("GeneralCommand", {"Name": "SetRepeatMode", "Arguments": {"RepeatMode": "RepeatNone"}})
        assert await _wait(lambda: player.repeat == "RepeatNone")
        for r in reversed(runners):
            await r.cleanup()

    run(body())


def test_repeat_mode_survives_restart_and_viewers_count(run, tmp_path):
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        async with aiohttp.ClientSession() as http:
            async with http.get(url + "/stats") as r:
                assert (await r.json())["viewers"] == 0
            async with http.ws_connect(url + "/ws") as ws:
                await ws.receive_json(timeout=5)
                async with http.get(url + "/stats") as r:
                    assert (await r.json())["viewers"] == 1
            assert await _wait(lambda: len(app[CLIENTS]) == 0)

        await fake.push("Play", {"ItemIds": [MOVIE], "PlayCommand": "PlayNow", "StartPositionTicks": 100 * 10**7})
        assert await _wait(lambda: app[PLAYER].current is not None)
        await fake.push("GeneralCommand", {"Name": "SetRepeatMode", "Arguments": {"RepeatMode": "RepeatOne"}})
        assert await _wait(lambda: app[PLAYER].repeat == "RepeatOne")
        await runners[1].cleanup()
        app2 = create_app(app[PLAYER].cfg)
        sl2, url2 = await start(app2)
        assert await _wait(lambda: app2[PLAYER].current is not None)
        assert app2[PLAYER].repeat == "RepeatOne"
        for r in (sl2, runners[0]):
            await r.cleanup()

    run(body())


def test_stats_for_the_in_world_display(run, tmp_path):
    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        player = app[PLAYER]
        async with aiohttp.ClientSession() as http:
            async with http.get(url + "/stats") as r:
                assert await r.json() == {"mode": "idle", "bitrate": 0, "viewers": 0, "total": 0}
            async with http.ws_connect(url + "/ws") as ws1, http.ws_connect(url + "/ws") as ws2:
                await ws1.receive_json(timeout=5); await ws2.receive_json(timeout=5)
                # a direct-play file: its own bitrate
                await fake.push("Play", {"ItemIds": [MOVIE], "PlayCommand": "PlayNow"})
                assert await _wait(lambda: player.current is not None and player.current.item_id == MOVIE)
                async with http.get(url + "/stats") as r:
                    assert await r.json() == {"mode": "video", "bitrate": 2_700_000, "viewers": 2, "total": 5_400_000}
                # a transcode: video + audio bitrate from Jellyfin's transcode URL
                await fake.push("Play", {"ItemIds": [SHOW], "PlayCommand": "PlayNow"})
                assert await _wait(lambda: player.current is not None and player.current.item_id == SHOW)
                async with http.get(url + "/stats") as r:
                    s = await r.json()
                assert s["bitrate"] == 7_744_000 and s["total"] == 2 * 7_744_000
        for r in reversed(runners):
            await r.cleanup()

    run(body())


def test_silent_viewers_are_dropped(run, tmp_path, monkeypatch):
    """A page that stops pinging (closed, or frozen by its browser) stops counting as a viewer."""
    import slvideo.web as webmod
    monkeypatch.setattr(webmod, "VIEWER_SILENCE", 1)

    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(url + "/ws", autoping=True) as quiet, http.ws_connect(url + "/ws") as live:
                await quiet.receive_json(timeout=5); await live.receive_json(timeout=5)
                assert len(app[CLIENTS]) == 2
                for _ in range(6):  # the live one keeps pinging; the quiet one says nothing
                    await live.send_json({"type": "ping", "t": 0})
                    await asyncio.sleep(0.4)
                assert len(app[CLIENTS]) == 1
        for r in reversed(runners):
            await r.cleanup()

    run(body())
