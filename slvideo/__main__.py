"""Command line: `python -m slvideo serve` or `python -m slvideo login`."""

from __future__ import annotations

import argparse
import asyncio
import logging

import aiohttp
from aiohttp import web

from .config import Config
from .jellyfin import Jellyfin, State
from .web import create_app


async def login(cfg: Config) -> None:
    async with aiohttp.ClientSession() as http:
        jf = Jellyfin(cfg, State(cfg.state_dir), http)

        first = True

        def show(code: str) -> None:
            nonlocal first
            if first:
                print(
                    "\nIn Jellyfin, signed in as the account that should own the "
                    f'"{cfg.device_name}" cast target, open your profile → Quick Connect '
                    "and enter the code below. A new code appears whenever the old one expires.\n"
                )
                first = False
            print(f"Quick Connect code: {code}", flush=True)

        await jf.quick_connect_login(show)
        print(f"Signed in as {jf.user_name}. The running service switches to it within a few seconds.")


async def shared(cfg: Config) -> None:
    async with aiohttp.ClientSession() as http:
        jf = Jellyfin(cfg, State(cfg.state_dir), http)
        if not jf.token:
            raise SystemExit("Sign in first with `slvideo login` as an administrator.")
        await jf.become_shared()
        print(
            f'"{cfg.device_name}" is now a shared device: every Jellyfin account allowed to '
            "control shared devices can cast to it. The previous sign-in was revoked; "
            "the running service switches within a few seconds."
        )


def main() -> None:
    ap = argparse.ArgumentParser(prog="slvideo")
    ap.add_argument("command", nargs="?", default="serve", choices=["serve", "login", "shared"])
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    cfg = Config.from_env()
    if args.command == "login":
        asyncio.run(login(cfg))
    elif args.command == "shared":
        asyncio.run(shared(cfg))
    else:
        hosts = [h.strip() for h in cfg.listen_host.split(",") if h.strip()]
        web.run_app(create_app(cfg), host=hosts, port=cfg.listen_port, print=None)


if __name__ == "__main__":
    main()
