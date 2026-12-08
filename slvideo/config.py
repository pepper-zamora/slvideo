"""Settings, read from environment variables (see deploy/slvideo.env.example)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

STATIC_DIR = Path(__file__).parent / "static"


def _env(name: str, default: str) -> str:
    return os.environ.get(f"SLVIDEO_{name}", default)


@dataclass(frozen=True)
class Config:
    jellyfin_url: str
    listen_host: str
    listen_port: int
    state_dir: Path
    idle_image: Path
    device_name: str
    max_bitrate: int
    max_width: int
    start_delay: float
    seek_delay: float
    idle_stop: float = 300.0

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            jellyfin_url=_env("JELLYFIN_URL", "http://127.0.0.1:8096").rstrip("/"),
            listen_host=_env("LISTEN_HOST", "127.0.0.1"),
            listen_port=int(_env("LISTEN_PORT", "8099")),
            state_dir=Path(_env("STATE_DIR", str(Path.home() / "slvideo" / "state"))),
            idle_image=Path(_env("IDLE_IMAGE", str(STATIC_DIR / "idle.svg"))),
            device_name=_env("DEVICE_NAME", "Second Life"),
            max_bitrate=int(_env("MAX_BITRATE", "8000000")),
            max_width=int(_env("MAX_WIDTH", "1920")),
            # Seconds of lead time before a new item starts, and after a seek,
            # so every viewer has loaded the video by the time the clock runs.
            start_delay=float(_env("START_DELAY", "3")),
            seek_delay=float(_env("SEEK_DELAY", "2")),
            # Stop by itself after this long with nobody watching (0 = never).
            idle_stop=float(_env("IDLE_STOP_MINUTES", "5")) * 60,
        )
