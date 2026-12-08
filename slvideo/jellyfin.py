"""Talks to Jellyfin as a remote-controllable client (a "Play On" target).

The service signs in as a Jellyfin user once, with Quick Connect, and keeps
that access token in its state directory. Viewers in Second Life never see the
token: media requests go through our own proxy (see web.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiohttp

from . import __version__
from .config import Config

log = logging.getLogger(__name__)

TICKS = 10_000_000  # Jellyfin ticks per second

CLIENT_NAME = "slvideo"


def device_profile(cfg: Config) -> dict[str, Any]:
    """What the Chromium inside Second Life viewers can play.

    Plain MP4/WebM with browser codecs is streamed as is; everything else is
    transcoded by Jellyfin to H.264/AAC HLS, which hls.js plays. Subtitles are
    burned in, so everyone sees the same thing.
    """
    return {
        "Name": "slvideo (Second Life)",
        "MaxStreamingBitrate": cfg.max_bitrate,
        "MaxStaticBitrate": cfg.max_bitrate,
        "MusicStreamingTranscodingBitrate": 192000,
        "DirectPlayProfiles": [
            {"Container": "mp4,m4v", "Type": "Video", "VideoCodec": "h264", "AudioCodec": "aac,mp3"},
            {"Container": "webm", "Type": "Video", "VideoCodec": "vp8,vp9", "AudioCodec": "vorbis,opus"},
        ],
        "TranscodingProfiles": [
            {
                "Container": "ts",
                "Type": "Video",
                "VideoCodec": "h264",
                "AudioCodec": "aac",
                "Context": "Streaming",
                "Protocol": "hls",
                "MaxAudioChannels": "2",
                "MinSegments": 1,
                "BreakOnNonKeyFrames": True,
            }
        ],
        "CodecProfiles": [
            {
                "Type": "Video",
                "Codec": "h264",
                "Conditions": [
                    {"Condition": "LessThanEqual", "Property": "Width", "Value": str(cfg.max_width), "IsRequired": False},
                    {"Condition": "LessThanEqual", "Property": "VideoBitDepth", "Value": "8", "IsRequired": False},
                ],
            },
            {
                "Type": "VideoAudio",
                "Conditions": [
                    {"Condition": "LessThanEqual", "Property": "AudioChannels", "Value": "2", "IsRequired": False},
                ],
            },
        ],
        "SubtitleProfiles": [
            {"Format": f, "Method": "Encode"}
            for f in ("srt", "subrip", "ass", "ssa", "vtt", "webvtt", "pgs", "pgssub", "dvdsub", "dvbsub", "sub", "smi")
        ],
        "ContainerProfiles": [],
        "ResponseProfiles": [],
    }


class AuthError(Exception):
    pass


class HTTPError(RuntimeError):
    """Jellyfin answered with an HTTP error status (other than 401)."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


class State:
    """The service's persistent identity: device id and access token."""

    def __init__(self, state_dir: Path):
        self.dir = state_dir
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.device_file = self.dir / "device_id"
        self.token_file = self.dir / "token.json"
        if not self.device_file.exists():
            self.device_file.write_text(uuid.uuid4().hex)
        self.device_id = self.device_file.read_text().strip()

    def load_token(self) -> dict[str, str] | None:
        try:
            return json.loads(self.token_file.read_text())
        except FileNotFoundError:
            return None

    def save_token(self, data: dict[str, str]) -> None:
        tmp = self.token_file.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        tmp.replace(self.token_file)


class Jellyfin:
    def __init__(self, cfg: Config, state: State, session: aiohttp.ClientSession):
        self.cfg = cfg
        self.state = state
        self.http = session
        tok = state.load_token() or {}
        self.token: str | None = tok.get("token")
        self.user_id: str | None = tok.get("user_id")
        self.user_name: str | None = tok.get("user_name")

    # -- plumbing ---------------------------------------------------------

    def auth_header(self) -> str:
        parts = [
            f'Client="{CLIENT_NAME}"',
            f'Device="{self.cfg.device_name}"',
            f'DeviceId="{self.state.device_id}"',
            f'Version="{__version__}"',
        ]
        if self.token:
            parts.append(f'Token="{self.token}"')
        return "MediaBrowser " + ", ".join(parts)

    def headers(self) -> dict[str, str]:
        return {"Authorization": self.auth_header()}

    async def request(self, method: str, path: str, *, json_body: Any = None, params: dict | None = None) -> Any:
        url = self.cfg.jellyfin_url + path
        async with self.http.request(method, url, json=json_body, params=params, headers=self.headers()) as r:
            if r.status == 401:
                raise AuthError(f"{method} {path}: 401 Unauthorized")
            if r.status >= 400:
                text = await r.text()
                raise HTTPError(f"{method} {path}: HTTP {r.status}: {text[:300]}", r.status)
            if r.content_type == "application/json":
                return await r.json()
            return None

    # -- sign-in ----------------------------------------------------------

    async def quick_connect_login(self, show_code: Callable[[str], None]) -> None:
        old_token = self.token
        self.token = None
        if not await self.request("GET", "/QuickConnect/Enabled"):
            raise RuntimeError("Quick Connect is turned off on this Jellyfin server")
        secret = None
        for _ in range(1800):  # give up after about an hour
            if secret is None:
                init = await self.request("POST", "/QuickConnect/Initiate")
                show_code(init["Code"])
                secret = init["Secret"]
            await asyncio.sleep(2)
            try:
                st = await self.request("GET", "/QuickConnect/Connect", params={"secret": secret})
            except RuntimeError as e:
                if "HTTP 404" not in str(e):
                    raise
                secret = None  # the code expired: Jellyfin forgets it after a few minutes
                continue
            if st.get("Authenticated"):
                break
        else:
            raise RuntimeError("Quick Connect code was not approved in time")
        res = await self.request("POST", "/Users/AuthenticateWithQuickConnect", json_body={"Secret": secret})
        self.token = res["AccessToken"]
        self.user_id = res["User"]["Id"]
        self.user_name = res["User"]["Name"]
        self.state.save_token({"token": self.token, "user_id": self.user_id, "user_name": self.user_name})
        if old_token and old_token != self.token:
            # Revoke the previous sign-in, so only the new token works.
            new_token, self.token = self.token, old_token
            try:
                await self.request("POST", "/Sessions/Logout")
            except Exception as e:
                log.warning("could not revoke the previous token: %s", type(e).__name__)
            finally:
                self.token = new_token

    async def become_shared(self) -> None:
        """Sign in with an API key instead of a user, so slvideo is a shared
        device: every account allowed to control shared devices can cast to
        it. Needs the current sign-in to be an administrator (to make the
        key); revokes that sign-in afterwards."""
        if not self.user_id:
            raise RuntimeError("already signed in with an API key")
        keys = (await self.request("GET", "/Auth/Keys"))["Items"]
        if not any(k.get("AppName") == CLIENT_NAME for k in keys):
            await self.request("POST", "/Auth/Keys", params={"app": CLIENT_NAME})
            keys = (await self.request("GET", "/Auth/Keys"))["Items"]
        key = next(k["AccessToken"] for k in keys if k.get("AppName") == CLIENT_NAME)
        try:
            await self.request("POST", "/Sessions/Logout")
        except Exception as e:
            log.warning("could not revoke the user sign-in: %s", type(e).__name__)
        self.token, self.user_id, self.user_name = key, None, None
        self.state.save_token({"token": key, "user_id": None, "user_name": None, "kind": "api key"})

    def reload_token(self) -> bool:
        """Pick up a new sign-in saved by `slvideo login`. True if it changed."""
        tok = self.state.load_token()
        if not tok or tok.get("token") == self.token:
            return False
        self.token, self.user_id, self.user_name = tok["token"], tok.get("user_id"), tok.get("user_name")
        return True

    async def _watch_token(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Reconnect with the new token as soon as `slvideo login` saves one."""
        while True:
            await asyncio.sleep(5)
            if self.reload_token():
                log.info("new Jellyfin sign-in (%s); reconnecting", self.user_name or "shared device")
                await ws.close()
                return

    # -- API --------------------------------------------------------------

    async def post_capabilities(self) -> None:
        await self.request(
            "POST",
            "/Sessions/Capabilities/Full",
            json_body={
                "PlayableMediaTypes": ["Video"],
                "SupportedCommands": [
                    "Play",
                    "PlayState",
                    "PlayNext",
                    "PlayMediaSource",
                    "SetAudioStreamIndex",
                    "SetSubtitleStreamIndex",
                    "DisplayMessage",
                    "SetRepeatMode",
                ],
                "SupportsMediaControl": True,
                "SupportsPersistentIdentifier": True,
                "DeviceProfile": device_profile(self.cfg),
            },
        )

    async def _user(self, user_id: str | None) -> dict[str, str]:
        """Query parameters that make Jellyfin answer as the right user.

        Shared device (API key): the person who cast, so they only get what
        their account may see; with no caster known (older saved state, a
        test cast), an administrator, since Jellyfin won't plan playback for
        nobody. Signed in as a user (`slvideo login` without `shared`): always
        that user, because the media relay fetches the stream with that
        user's token, which can't play what only another account may see.
        """
        uid = self.user_id or user_id or await self._admin_id()
        return {"userId": uid} if uid else {}

    async def _admin_id(self) -> str | None:
        if getattr(self, "_admin", None) is None:
            users = await self.request("GET", "/Users")
            self._admin = next((u["Id"] for u in users if (u.get("Policy") or {}).get("IsAdministrator")), "")
        return self._admin or None

    async def get_item(self, item_id: str, user_id: str | None = None) -> dict[str, Any]:
        return await self.request("GET", f"/Items/{item_id}", params=await self._user(user_id))

    async def expand_items(self, item_ids: list[str], user_id: str | None = None) -> list[dict[str, Any]]:
        """Turn whatever was pushed (movies, episodes, seasons, series,
        playlists, folders) into a flat list of playable videos."""
        out: list[dict[str, Any]] = []
        for iid in item_ids:
            item = await self.get_item(iid, user_id)
            if item.get("Type") == "Playlist":
                res = await self.request("GET", f"/Playlists/{iid}/Items", params=await self._user(user_id))
                out += [i for i in res.get("Items", []) if i.get("MediaType") == "Video"]
            elif item.get("IsFolder"):
                res = await self.request(
                    "GET",
                    "/Items",
                    params={
                        **(await self._user(user_id)),
                        "parentId": iid,
                        "recursive": "true",
                        "mediaTypes": "Video",
                        "isMissing": "false",
                        "sortBy": "ParentIndexNumber,IndexNumber,SortName",
                        "sortOrder": "Ascending",
                    },
                )
                out += res.get("Items", [])
            elif item.get("MediaType") == "Video":
                out.append(item)
            else:
                log.info("ignoring non-video item %s (%s)", iid, item.get("Type"))
        return out

    async def playback_info(
        self,
        item_id: str,
        *,
        media_source_id: str | None,
        audio_index: int | None,
        subtitle_index: int | None,
        allow_direct: bool = True,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "DeviceProfile": device_profile(self.cfg),
            "MaxStreamingBitrate": self.cfg.max_bitrate,
            "EnableDirectPlay": allow_direct,
            "EnableDirectStream": allow_direct,
            "EnableTranscoding": True,
            "AllowVideoStreamCopy": True,
            "AllowAudioStreamCopy": True,
            "AutoOpenLiveStream": True,
        }
        if media_source_id:
            body["MediaSourceId"] = media_source_id
        if audio_index is not None:
            body["AudioStreamIndex"] = audio_index
        if subtitle_index is not None:
            body["SubtitleStreamIndex"] = subtitle_index
        user = await self._user(user_id)
        if user:
            body["UserId"] = user["userId"]
        return await self.request("POST", f"/Items/{item_id}/PlaybackInfo", json_body=body, params=user)

    async def report(self, event: str, body: dict[str, Any]) -> None:
        path = {"start": "/Sessions/Playing", "progress": "/Sessions/Playing/Progress", "stop": "/Sessions/Playing/Stopped"}[event]
        try:
            await self.request("POST", path, json_body=body)
        except Exception as e:  # reporting is best effort
            log.warning("playback report %s failed: %s", event, e)

    async def stop_encoding(self, play_session_id: str) -> None:
        try:
            await self.request(
                "DELETE",
                "/Videos/ActiveEncodings",
                params={"deviceId": self.state.device_id, "playSessionId": play_session_id},
            )
        except Exception as e:
            log.debug("stopping encoding failed: %s", e)

    # -- remote control ---------------------------------------------------

    async def run(self, on_message: Callable[[str, Any], Awaitable[None]]) -> None:
        """Stay connected as a cast target forever, reconnecting as needed."""
        delay = 2.0
        while True:
            self.reload_token()
            try:
                await self.post_capabilities()
                ws_url = self.cfg.jellyfin_url.replace("http", "ws", 1) + "/socket"
                # The token goes in a header: newer Jellyfin refuses api_key in
                # the URL, and URLs end up in logs.
                params = {"deviceId": self.state.device_id}
                async with self.http.ws_connect(ws_url, params=params, headers=self.headers(), heartbeat=None) as ws:
                    log.info("connected to Jellyfin as %r (%s)", self.cfg.device_name,
                             f"user {self.user_name}" if self.user_id else "shared device")
                    delay = 2.0
                    keepalive: asyncio.Task | None = None
                    watcher = asyncio.create_task(self._watch_token(ws))
                    try:
                        async for msg in ws:
                            if msg.type != aiohttp.WSMsgType.TEXT:
                                continue
                            try:
                                data = json.loads(msg.data)
                                mtype = data.get("MessageType")
                            except (ValueError, AttributeError):
                                log.warning("ignoring a malformed message from Jellyfin")
                                continue
                            if mtype == "ForceKeepAlive":
                                if keepalive:
                                    keepalive.cancel()
                                try:
                                    interval = float(data.get("Data") or 60)
                                except (TypeError, ValueError):
                                    interval = 60.0
                                keepalive = asyncio.create_task(self._keepalive(ws, interval))
                            elif mtype == "KeepAlive":
                                pass
                            else:
                                try:
                                    await on_message(mtype, data.get("Data"))
                                except Exception:
                                    log.exception("handling %s failed", mtype)
                    finally:
                        watcher.cancel()
                        if keepalive:
                            keepalive.cancel()
                log.warning("Jellyfin websocket closed")
            except AuthError:
                log.error("Jellyfin rejected the access token; run `slvideo login` again")
                delay = 60.0
            except aiohttp.WSServerHandshakeError as e:
                # Not str(e): it contains the request URL.
                log.warning("Jellyfin refused the websocket: HTTP %s", e.status)
            except (aiohttp.ClientError, OSError, RuntimeError) as e:
                log.warning("Jellyfin connection failed: %s", type(e).__name__ if self.token and self.token in str(e) else e)
            except Exception as e:
                # Anything else: still reconnect, never leave the cast target dead.
                # Only the type is logged, in case the message holds the token.
                log.warning("Jellyfin connection broke unexpectedly: %s", type(e).__name__)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)

    async def _keepalive(self, ws: aiohttp.ClientWebSocketResponse, interval: float) -> None:
        while True:
            await asyncio.sleep(max(interval / 2, 5))
            await ws.send_str(json.dumps({"MessageType": "KeepAlive"}))
