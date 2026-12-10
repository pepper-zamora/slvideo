"""The shared timeline: what is playing, and where everyone should be in it.

Position is defined by the server clock: while playing, position at wall time
t is ``anchor_pos + (t - anchor_time)``. Every viewer computes the same thing
from its estimate of the server clock, which is what keeps late joiners in
sync. An anchor time in the future means "hold at anchor_pos until then",
giving viewers time to load after a start or seek.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any, Callable

from .config import Config
from .jellyfin import TICKS, HTTPError, Jellyfin

log = logging.getLogger(__name__)

STATIC_CONTAINERS = {"mp4", "m4v", "mov", "webm"}

# Key added to each queued item: the Jellyfin user who queued it. The item is
# played as them, so someone who adds to another person's queue only reaches
# what their own account may see, and the item plays even if the person who
# started the queue couldn't see it.
CASTER = "SlvideoCaster"
# Key added to each queued item: its id in the queue, reported to Jellyfin as
# PlaylistItemId (both for the current item and in NowPlayingQueue, so
# Jellyfin's queue view can tell which entry is playing).
QUEUE_ID = "SlvideoPlaylistItemId"


def queue_id(item: dict[str, Any]) -> str:
    """The item's id in the queue, made on first use (also for older saved state)."""
    return item.setdefault(QUEUE_ID, secrets.token_hex(8))


class Unplayable(Exception):
    """This item can't be played here (refused by Jellyfin, or no stream a
    browser can play); the queue should move past it."""


def is_unplayable(e: BaseException) -> bool:
    """A failure that belongs to the item, not to the connection: skip the
    item. Network trouble and Jellyfin's own 5xx errors are not the item's
    fault, so they don't count (skipping would run through the whole queue)."""
    if isinstance(e, Unplayable):
        return True
    return isinstance(e, HTTPError) and 400 <= e.status < 500


@dataclass
class Current:
    item_id: str
    title: str
    duration: float  # seconds; 0 if unknown
    kind: str  # "file" or "hls"
    jellyfin_path: str  # path + query on the Jellyfin server, without credentials
    token: str  # random path component that unlocks this item in the proxy
    play_session_id: str
    media_source_id: str
    play_method: str
    audio_index: int | None
    subtitle_index: int | None
    bitrate: int = 0  # bits/s of the stream each viewer receives (0 = unknown)
    playlist_item_id: str = ""  # the queue entry's id (QUEUE_ID)
    artist: str = ""  # first artist of a music video or song ("" otherwise), for the music video title

    @property
    def src(self) -> str:
        """URL for viewers, relative to the player page."""
        return f"media/{self.token}{self.jellyfin_path}"


def stream_bitrate(transcoding_url: str) -> int:
    """Video + audio bitrate Jellyfin chose for a transcode, from its URL (0 if absent)."""
    from urllib.parse import parse_qsl, urlsplit
    q = {k.lower(): v for k, v in parse_qsl(urlsplit(transcoding_url).query)}
    total = 0
    for key in ("videobitrate", "audiobitrate"):
        try:
            total += int(q.get(key, 0))
        except ValueError:
            pass
    return total


class Player:
    def __init__(self, cfg: Config, jf: Jellyfin):
        self.cfg = cfg
        self.jf = jf
        self.queue: list[dict[str, Any]] = []
        self.index = -1
        self.current: Current | None = None
        self.paused = False
        self.anchor_pos = 0.0
        self.anchor_time = 0.0
        self.gen = 0
        # The Jellyfin user who started the current queue. Each queued item
        # also remembers who queued it (CASTER) and is played as them.
        self.controller: str | None = None
        # Jellyfin's repeat mode for this device: RepeatNone, RepeatOne (loop the current
        # item forever) or RepeatAll (loop the queue). Kept across casts and restarts.
        self.repeat = "RepeatNone"
        self.listeners: list[Callable[[dict[str, Any]], None]] = []
        self.lock = asyncio.Lock()
        self._last_report = 0.0
        # How many viewers are connected (set by the web side); and since when
        # nobody has been, while something is cast.
        self.viewer_count: Callable[[], int] = lambda: 1
        self._unwatched_since: float | None = None

    # -- clock ------------------------------------------------------------

    def position(self, now: float | None = None) -> float:
        now = time.time() if now is None else now
        if self.paused or now < self.anchor_time:
            pos = self.anchor_pos
        else:
            pos = self.anchor_pos + (now - self.anchor_time)
        if self.current and self.current.duration:
            pos = min(pos, self.current.duration)
        return max(pos, 0.0)

    def _set_anchor(self, pos: float, delay: float = 0.0) -> None:
        self.anchor_pos = max(pos, 0.0)
        self.anchor_time = time.time() + delay

    # -- state for viewers -------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        snap: dict[str, Any] = {"type": "state", "gen": self.gen, "now": time.time() * 1000}
        c = self.current
        if c is None:
            snap["mode"] = "idle"
        else:
            snap["mode"] = "video"
            snap["video"] = {
                "src": c.src,
                "kind": c.kind,
                "title": c.title,
                "artist": c.artist,
                "duration": c.duration,
                "paused": self.paused,
                "pos": self.anchor_pos,
                "at": self.anchor_time * 1000,
            }
        return snap

    def _changed(self) -> None:
        self.gen += 1
        self._save()
        snap = self.snapshot()
        for fn in list(self.listeners):
            fn(snap)

    # -- surviving restarts --------------------------------------------------

    @property
    def _saved_file(self):
        return self.jf.state.dir / "playback.json"

    def _save(self) -> None:
        """Remember what's playing, so a restart (say, a deploy) carries on."""
        c = self.current
        try:
            if c is None:
                self._saved_file.unlink(missing_ok=True)
                return
            keep = ("Id", "Name", "Type", "MediaType", "Artists", "SeriesName", "ParentIndexNumber", "IndexNumber", "RunTimeTicks", CASTER, QUEUE_ID)
            data = {
                "queue": [{k: i[k] for k in keep if k in i} for i in self.queue],
                "index": self.index,
                "paused": self.paused,
                "anchor_pos": self.anchor_pos,
                "anchor_time": self.anchor_time,
                "media_source_id": c.media_source_id,
                "audio_index": c.audio_index,
                "subtitle_index": c.subtitle_index,
                "controller": self.controller,
                "repeat": self.repeat,
            }
            tmp = self._saved_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(self._saved_file)
        except OSError as e:
            log.warning("could not save playback state: %s", e)

    # Seconds between attempts to resume after a restart, while Jellyfin
    # isn't answering yet (it may still be starting after a reboot).
    RESTORE_DELAYS = (2, 5, 10, 20, 30, 60, 60, 60, 60)

    async def restore(self) -> None:
        """Pick up where we were before a restart, if anything was playing.

        Retries for a few minutes while Jellyfin is unreachable. The saved
        state is only replaced once something plays (or a new cast or Stop
        comes in), so a failed resume never throws it away.
        """
        try:
            data = json.loads(self._saved_file.read_text())
        except (OSError, ValueError):
            return
        gen = self.gen
        for attempt, wait in enumerate((*self.RESTORE_DELAYS, None), 1):
            async with self.lock:
                if self.current is not None or self.gen != gen:
                    return  # someone cast or stopped meanwhile: that wins
                now = time.time()
                pos = data["anchor_pos"]
                if not data["paused"] and now > data["anchor_time"]:
                    pos += now - data["anchor_time"]
                self.queue = data["queue"]
                self.controller = data.get("controller")
                self.repeat = data.get("repeat", "RepeatNone")
                try:
                    await self._start(
                        data["index"],
                        start_pos=pos,
                        media_source_id=data.get("media_source_id"),
                        audio_index=data.get("audio_index"),
                        subtitle_index=data.get("subtitle_index"),
                    )
                    if data["paused"] and self.current:
                        self.paused = True
                        self._set_anchor(pos)
                        self._changed()
                        await self._report("progress", "pause")
                    log.info("resumed after restart at %.1f s", pos)
                    return
                except Exception as e:
                    self.current = None
                    self.queue = []
                    self.index = -1
                    if wait is None:
                        log.error("could not resume after restart (%d attempts): %s", attempt, e)
                        return
                    log.warning("could not resume yet (%s); retrying in %d s", type(e).__name__, wait)
            await asyncio.sleep(wait)

    def broadcast(self, message: dict[str, Any]) -> None:
        for fn in list(self.listeners):
            fn(message)

    def allows(self, token: str, path: str) -> bool:
        """Whether a viewer request for this Jellyfin path is allowed: only
        the current item's own stream, with the current token."""
        c = self.current
        if c is None or not secrets.compare_digest(token, c.token):
            return False
        parts = path.split("/")  # "", "videos", item id, ...
        if len(parts) < 4 or parts[1].lower() != "videos":
            return False
        # Jellyfin writes ids both with and without dashes.
        return parts[2].replace("-", "").lower() == c.item_id.replace("-", "").lower()

    # -- commands from Jellyfin --------------------------------------------

    async def handle(self, mtype: str, data: Any) -> None:
        if mtype not in ("Play", "Playstate", "GeneralCommand"):
            return
        log.info("jellyfin command %s %s", mtype, summarize(data))
        async with self.lock:
            try:
                if mtype == "Play":
                    await self._play(data)
                elif mtype == "Playstate":
                    await self._playstate(data)
                elif mtype == "GeneralCommand":
                    await self._general(data)
            except Exception:
                log.exception("%s failed", mtype)
                self._changed()  # make sure viewers match whatever state we ended in

    async def _play(self, d: dict[str, Any]) -> None:
        controller = d.get("ControllingUserId")
        if not controller or set(controller.replace("-", "")) == {"0"}:
            controller = None
        items = await self.jf.expand_items(d.get("ItemIds") or [], controller)
        if not items:
            return
        if controller:
            for i in items:
                i[CASTER] = controller
        cmd = d.get("PlayCommand", "PlayNow")
        if cmd == "PlayNow" and self._is_current_at_its_spot(items, d):
            # Play for what's already playing, where it is now: Jellyfin has no
            # "clear queue" command for remote players, so this is how to ask
            # for one (Resume on the playing item does it). Keep playing without
            # a restart and drop the rest of the queue.
            self.queue = [self.queue[self.index]]
            self.index = 0
            self._save()
            await self._report("progress")
            return
        if cmd in ("PlayNext", "PlayLast") and self.current:
            if cmd == "PlayNext":
                self.queue[self.index + 1 : self.index + 1] = items
            else:
                self.queue += items
            self._save()  # so a restart keeps the additions
            await self._report("progress")
            return
        self.controller = controller
        if cmd == "PlayShuffle":
            random.shuffle(items)
        start = int(d.get("StartIndex") or 0)
        start = min(max(start, 0), len(items) - 1)
        self.queue = items
        await self._start(
            start,
            start_pos=(d.get("StartPositionTicks") or 0) / TICKS,
            media_source_id=d.get("MediaSourceId"),
            audio_index=d.get("AudioStreamIndex"),
            subtitle_index=d.get("SubtitleStreamIndex"),
        )

    def _is_current_at_its_spot(self, items: list[dict[str, Any]], d: dict[str, Any]) -> bool:
        """True if a Play asks for just the playing item, at about its current
        position (Resume on it), with the same stream and tracks. Play from the
        start, or with other audio or subtitles, still restarts it."""
        c = self.current
        if c is None or len(items) != 1 or not 0 <= self.index < len(self.queue):
            return False
        if items[0].get("Id", "").replace("-", "").lower() != c.item_id.replace("-", "").lower():
            return False
        for key, now in (("MediaSourceId", c.media_source_id), ("AudioStreamIndex", c.audio_index),
                         ("SubtitleStreamIndex", c.subtitle_index)):
            if d.get(key) is not None and d[key] != now:
                return False
        start = (d.get("StartPositionTicks") or 0) / TICKS
        return abs(start - self.position()) <= 30

    async def _playstate(self, d: dict[str, Any]) -> None:
        cmd = d.get("Command")
        if self.current is None:
            return
        if cmd == "Stop":
            await self._stop()
        elif cmd == "Pause" or (cmd == "PlayPause" and not self.paused):
            if not self.paused:
                self._set_anchor(self.position())
                self.paused = True
                self._changed()
                await self._report("progress", "pause")
        elif cmd == "Unpause" or (cmd == "PlayPause" and self.paused):
            if self.paused:
                self.paused = False
                self._set_anchor(self.anchor_pos, 0.5)
                self._changed()
                await self._report("progress", "unpause")
        elif cmd == "Seek":
            await self._seek((d.get("SeekPositionTicks") or 0) / TICKS)
        elif cmd == "Rewind":
            await self._seek(self.position() - 10)
        elif cmd == "FastForward":
            await self._seek(self.position() + 30)
        elif cmd == "NextTrack":
            await self._advance(1)
        elif cmd == "PreviousTrack":
            if self.position() > 5:
                await self._seek(0)
            else:
                await self._advance(-1)

    async def _general(self, d: dict[str, Any]) -> None:
        name = d.get("Name")
        args = d.get("Arguments") or {}
        if name == "DisplayMessage":
            self.broadcast(
                {
                    "type": "message",
                    "header": args.get("Header", ""),
                    "text": args.get("Text", ""),
                    "timeout": int(args.get("TimeoutMs") or 5000),
                }
            )
        elif name == "SetRepeatMode":
            mode = args.get("RepeatMode", "RepeatNone")
            if mode in ("RepeatNone", "RepeatOne", "RepeatAll"):
                self.repeat = mode
                log.info("repeat mode: %s", mode)
                self._save()
                await self._report("progress", "repeatmodechange")
        elif name in ("SetAudioStreamIndex", "SetSubtitleStreamIndex") and self.current:
            c = self.current
            idx = int(args.get("Index", -1))
            audio = idx if name == "SetAudioStreamIndex" else c.audio_index
            sub = idx if name == "SetSubtitleStreamIndex" else c.subtitle_index
            await self._start(
                self.index,
                start_pos=self.position(),
                media_source_id=c.media_source_id,
                audio_index=audio,
                subtitle_index=sub,
                delay=self.cfg.seek_delay,
            )

    # -- transitions -------------------------------------------------------

    async def _start(
        self,
        index: int,
        *,
        start_pos: float = 0.0,
        media_source_id: str | None = None,
        audio_index: int | None = None,
        subtitle_index: int | None = None,
        delay: float | None = None,
    ) -> None:
        """Play queue item `index`. An item that can't be played is skipped
        (with a warning) for the next one; if none is left, stop. Other
        failures (Jellyfin unreachable) are raised, with nothing playing."""
        await self._end_current()
        while 0 <= index < len(self.queue):
            try:
                await self._open(
                    index,
                    start_pos=start_pos,
                    media_source_id=media_source_id,
                    audio_index=audio_index,
                    subtitle_index=subtitle_index,
                    delay=delay,
                )
                return
            except Exception as e:
                if not is_unplayable(e):
                    raise
                log.warning("skipping %r: %s", display_title(self.queue[index]), e)
            index += 1
            start_pos, media_source_id, audio_index, subtitle_index, delay = 0.0, None, None, None, None
        log.info("nothing playable left in the queue")
        await self._stop()

    async def _open(
        self,
        index: int,
        *,
        start_pos: float = 0.0,
        media_source_id: str | None = None,
        audio_index: int | None = None,
        subtitle_index: int | None = None,
        delay: float | None = None,
    ) -> None:
        item = self.queue[index]
        iid = item["Id"]
        # Whoever queued this item; if unknown (no caster sent, or older saved
        # state), the person who started the queue.
        caster = item.get(CASTER) or self.controller
        info = await self.jf.playback_info(
            iid,
            media_source_id=media_source_id,
            audio_index=audio_index,
            subtitle_index=subtitle_index,
            user_id=caster,
        )
        ms = self._pick_source(info, media_source_id)
        direct = self._direct_ok(ms, audio_index)
        if not direct and not ms.get("TranscodingUrl"):
            # Ask again with direct play off, so Jellyfin offers a transcode.
            info = await self.jf.playback_info(
                iid,
                media_source_id=ms["Id"],
                audio_index=audio_index,
                subtitle_index=subtitle_index,
                allow_direct=False,
                user_id=caster,
            )
            ms = self._pick_source(info, ms["Id"])
        psid = info.get("PlaySessionId") or secrets.token_hex(16)
        if direct:
            kind, method = "file", "DirectPlay"
            path = (
                f"/Videos/{iid}/stream?static=true&MediaSourceId={ms['Id']}"
                f"&PlaySessionId={psid}&DeviceId={self.jf.state.device_id}"
            )
        elif ms.get("TranscodingUrl"):
            kind, method = "hls", "Transcode"
            path = strip_credentials(ms["TranscodingUrl"])
        else:
            raise Unplayable("no stream a browser can play")
        ticks = ms.get("RunTimeTicks") or item.get("RunTimeTicks") or 0
        self.index = index
        bitrate = int(ms.get("Bitrate") or 0) if kind == "file" else stream_bitrate(ms.get("TranscodingUrl", ""))
        self.current = Current(
            item_id=iid,
            title=display_title(item),
            duration=ticks / TICKS,
            kind=kind,
            jellyfin_path=path,
            token=secrets.token_urlsafe(18),
            play_session_id=psid,
            media_source_id=ms["Id"],
            play_method=method,
            audio_index=audio_index if audio_index is not None else ms.get("DefaultAudioStreamIndex"),
            subtitle_index=subtitle_index,
            bitrate=bitrate or (0 if kind == "file" else self.cfg.max_bitrate),
            playlist_item_id=queue_id(item),
            artist=first_artist(item),
        )
        self.paused = False
        self._set_anchor(start_pos, self.cfg.start_delay if delay is None else delay)
        log.info("now playing %r via %s", self.current.title, kind)
        self._changed()
        await self._report("start")

    @staticmethod
    def _pick_source(info: dict[str, Any], media_source_id: str | None) -> dict[str, Any]:
        sources = info.get("MediaSources") or []
        if not sources:
            raise Unplayable(f"no media sources: {info.get('ErrorCode')}")
        for s in sources:
            if media_source_id and s.get("Id") == media_source_id:
                return s
        return sources[0]

    @staticmethod
    def _direct_ok(ms: dict[str, Any], audio_index: int | None) -> bool:
        if not (ms.get("SupportsDirectPlay") or ms.get("SupportsDirectStream")):
            return False
        if ms.get("TranscodingUrl"):
            return False  # Jellyfin decided it needs a transcode (e.g. burned-in subtitles)
        container = (ms.get("Container") or "").lower()
        if not STATIC_CONTAINERS & set(container.split(",")):
            return False
        # A browser can't switch audio tracks inside one file, so any
        # non-default audio track means a transcode.
        if audio_index is not None and audio_index != ms.get("DefaultAudioStreamIndex"):
            return False
        return True

    async def _seek(self, pos: float) -> None:
        if self.current and self.current.duration:
            pos = min(pos, max(self.current.duration - 1, 0))
        self._set_anchor(pos, 0 if self.paused else self.cfg.seek_delay)
        self._changed()
        await self._report("progress", "timeupdate")

    async def _item_ended(self) -> None:
        """The current item played to its end: repeat it, wrap the queue, or move on."""
        c = self.current
        # Playing the same item again keeps its version, audio track and subtitles.
        same = (
            {"media_source_id": c.media_source_id, "audio_index": c.audio_index, "subtitle_index": c.subtitle_index}
            if c else {}
        )
        if self.repeat == "RepeatOne":
            await self._start(self.index, **same)
        elif self.repeat == "RepeatAll" and self.index + 1 >= len(self.queue) and self.queue:
            await self._start(0, **(same if self.index == 0 else {}))
        else:
            await self._advance(1)

    async def _advance(self, step: int) -> None:
        nxt = self.index + step
        if 0 <= nxt < len(self.queue):
            await self._start(nxt)
        elif step > 0:
            await self._stop()

    async def _end_current(self) -> None:
        c = self.current
        if c is None:
            return
        await self._report("stop")
        if c.kind == "hls":
            await self.jf.stop_encoding(c.play_session_id)
        self.current = None

    async def _stop(self) -> None:
        await self._end_current()
        self.queue = []
        self.index = -1
        self.paused = False
        self._changed()

    # -- background work ---------------------------------------------------

    async def tick_forever(self) -> None:
        """Advance at the end of each item, send progress to Jellyfin, and
        stop when nobody has watched for a while."""
        while True:
            await asyncio.sleep(0.5)
            try:
                async with self.lock:
                    c = self.current
                    if c is None:
                        self._unwatched_since = None
                        continue
                    if await self._stopped_unwatched():
                        continue
                    if c.duration and not self.paused and self.position() >= c.duration:
                        await self._item_ended()
                    elif time.time() - self._last_report >= 10:
                        await self._report("progress", "timeupdate")
            except Exception:
                log.exception("tick failed")
                self._changed()  # make sure viewers match whatever state we ended in

    async def _stopped_unwatched(self) -> bool:
        """Stop if nobody has been connected for cfg.idle_stop seconds, so a
        forgotten cast (on repeat, paused, or with no known length) doesn't
        keep Jellyfin busy forever. True if it stopped."""
        if self.cfg.idle_stop <= 0 or self.viewer_count() > 0:
            self._unwatched_since = None
            return False
        now = time.time()
        if self._unwatched_since is None:
            self._unwatched_since = now
            return False
        if now - self._unwatched_since < self.cfg.idle_stop:
            return False
        log.info("nobody has watched for %d min: stopping", round(self.cfg.idle_stop / 60))
        self._unwatched_since = None
        await self._stop()
        return True

    async def _report(self, event: str, event_name: str | None = None) -> None:
        c = self.current
        if c is None:
            return
        self._last_report = time.time()
        body: dict[str, Any] = {
            "ItemId": c.item_id,
            "MediaSourceId": c.media_source_id,
            "PlaySessionId": c.play_session_id,
            "PositionTicks": int(self.position() * TICKS),
            "IsPaused": self.paused,
            "IsMuted": False,
            "VolumeLevel": 100,
            "CanSeek": True,
            "PlayMethod": c.play_method,
            "AudioStreamIndex": c.audio_index,
            "SubtitleStreamIndex": c.subtitle_index if c.subtitle_index is not None else -1,
            "RepeatMode": self.repeat,
            "PlaylistItemId": c.playlist_item_id,
            "NowPlayingQueue": [{"Id": i["Id"], "PlaylistItemId": queue_id(i)} for i in self.queue],
        }
        if event_name:
            body["EventName"] = event_name
        await self.jf.report(event, body)


def summarize(data: Any) -> Any:
    """A command's data, short enough for the log."""
    if isinstance(data, dict) and isinstance(data.get("ItemIds"), list) and len(data["ItemIds"]) > 3:
        ids = data["ItemIds"]
        return {**data, "ItemIds": ids[:3] + [f"... {len(ids)} in all"]}
    return data


def first_artist(item: dict[str, Any]) -> str:
    """The first artist of a music video or song, as Jellyfin lists it; "" for anything else."""
    if item.get("Type") not in ("MusicVideo", "Audio"):
        return ""
    artists = item.get("Artists") or []
    return str(artists[0]) if artists else ""


def display_title(item: dict[str, Any]) -> str:
    name = item.get("Name") or ""
    if item.get("Type") == "Episode" and item.get("SeriesName"):
        s, e = item.get("ParentIndexNumber"), item.get("IndexNumber")
        code = f" S{s:02d}E{e:02d}" if isinstance(s, int) and isinstance(e, int) else ""
        return f"{item['SeriesName']}{code} · {name}"
    return name


def strip_credentials(url: str) -> str:
    """Remove api_key/ApiKey parameters from a Jellyfin URL or playlist text."""
    return re.sub(
        r"(?i)([?&])(?:api_key|apikey)=[^&\"\s]*(&)?",
        lambda m: m.group(1) if m.group(2) else "",
        url,
    )
