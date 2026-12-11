"""Real-browser check of the viewer's sync logic (headless Chromium).

Two viewers watch the same item, one joining late; both should track the
server's clock closely, and follow pause and seek. Skipped when Playwright
or ffmpeg isn't available.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path

import pytest
from aiohttp import web

from slvideo.web import PLAYER

from .test_slvideo import MOVIE, FakeJellyfin, setup_pair

playwright = pytest.importorskip("playwright.async_api")

MEDIA = Path(__file__).parent / "media" / "test.webm"


@pytest.fixture(scope="module")
def test_video() -> Path:
    if not MEDIA.exists():
        if not shutil.which("ffmpeg"):
            pytest.skip("ffmpeg not installed")
        MEDIA.parent.mkdir(exist_ok=True)
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
             "-f", "lavfi", "-i", "sine=frequency=440", "-t", "90",
             "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-b:v", "300k", "-g", "25",
             "-c:a", "libopus", "-shortest", str(MEDIA)],
            check=True,
        )
    return MEDIA


class WebmJellyfin(FakeJellyfin):
    async def playback_info(self, request):
        iid = request.match_info["id"]
        ms = {"Id": iid, "Container": "webm", "SupportsDirectPlay": True, "SupportsDirectStream": True,
              "RunTimeTicks": 90 * 10**7, "DefaultAudioStreamIndex": 1}
        return web.json_response({"MediaSources": [ms], "PlaySessionId": "ps1"})

    async def stream(self, request):
        return web.FileResponse(MEDIA, headers={"Content-Type": "video/webm"})


@pytest.mark.timeout(120)
def test_two_viewers_stay_in_sync(tmp_path, test_video, monkeypatch):
    import tests.test_slvideo as base

    monkeypatch.setattr(base, "FakeJellyfin", WebmJellyfin)

    async def body():
        fake, app, url, runners = await setup_pair(tmp_path)
        player = app[PLAYER]
        async with playwright.async_playwright() as pw:
            # Second Life's built-in browser allows autoplay with sound.
            browser = await pw.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
            first = await browser.new_page()
            await first.goto(url + "/")
            await fake.push("Play", {"ItemIds": [MOVIE], "PlayCommand": "PlayNow", "StartPositionTicks": 10 * 10**7})

            await asyncio.sleep(4)
            late = await browser.new_page()  # joins 4 s in
            await late.goto(url + "/")
            await asyncio.sleep(5)

            async def errors():
                out = []
                for page in (first, late):
                    d = await page.evaluate("slvideoDebug()")
                    assert d["mode"] == "video" and not d["paused"], d
                    assert d["visible"], d  # the picture is actually shown
                    out.append(d["currentTime"] - player.position())
                return out

            worst = 0.0
            for _ in range(10):
                worst = max(worst, *map(abs, await errors()))
                await asyncio.sleep(0.5)
            print(f"worst error while playing: {worst:.3f} s")
            assert worst < 0.35  # the page lets up to 0.25 s pass before it corrects

            await fake.push("Playstate", {"Command": "Pause"})
            await asyncio.sleep(1.5)
            for page in (first, late):
                d = await page.evaluate("slvideoDebug()")
                assert d["paused"] and abs(d["currentTime"] - player.position()) < 0.35, d

            await fake.push("Playstate", {"Command": "Seek", "SeekPositionTicks": 50 * 10**7})
            await fake.push("Playstate", {"Command": "Unpause"})
            await asyncio.sleep(5)
            worst = 0.0
            for _ in range(6):
                worst = max(worst, *map(abs, await errors()))
                await asyncio.sleep(0.5)
            print(f"worst error after seek: {worst:.3f} s")
            assert worst < 0.35  # the page lets up to 0.25 s pass before it corrects
            assert player.position() > 50

            await fake.push("Playstate", {"Command": "Stop"})
            await asyncio.sleep(1)
            for page in (first, late):
                assert (await page.evaluate("slvideoDebug()"))["mode"] == "idle"
            await browser.close()
        for r in reversed(runners):
            await r.cleanup()

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(body())
    finally:
        loop.close()
