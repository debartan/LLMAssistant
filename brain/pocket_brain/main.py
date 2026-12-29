"""Entry point: ``pocket-brain serve`` (and ``pocket-brain version``)."""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import logging
import sys

from . import __version__
from . import apps  # noqa: F401  registers the built-in apps
from .config import Settings, load_dotenv
from .services import build_services
from .session import SessionRegistry
from .transport.websocket import WebSocketServer

log = logging.getLogger("pocket_brain")


def is_loopback(host: str) -> bool:
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def serve(settings: Settings) -> None:
    services = build_services(settings)
    registry = SessionRegistry(services, keep_s=settings.session_keep_s)
    log.info("listening on ws://%s:%d  (llm=%s stt=%s tts=%s apps=%s)", settings.host, settings.port,
             services.llm.name, services.stt.name, services.tts.name,
             ",".join(cls.id for cls in apps.registered_apps()))
    if not settings.auth_token and not is_loopback(settings.host):
        log.warning("AUTH_TOKEN is empty and HOST=%s is reachable from the network: any client can drive this "
                    "brain, use its model login and read NOTES_DIR; set AUTH_TOKEN (and the matching hello.auth "
                    "on the device) or use --host 127.0.0.1 for simulator-only use", settings.host)
    try:
        async with WebSocketServer(registry.handle, settings.host, settings.port):
            await asyncio.Future()
    finally:
        await registry.shutdown()
        await services.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pocket voice-app brain")
    parser.add_argument("command", nargs="?", default="serve", choices=["serve", "version"])
    parser.add_argument("--env", default=".env", help="path to a .env file (default: .env)")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging for the brain's own loggers")
    parser.add_argument("--trace-frames", action="store_true",
                        help="also log every WebSocket frame (prints message excerpts, including hello.auth)")
    args = parser.parse_args(argv)
    if args.command == "version":
        print(f"pocket-brain {__version__}")
        return 0
    # The root stays at INFO: websockets' DEBUG logging prints frame excerpts
    # (the end of the hello carries the auth token, text frames carry
    # transcripts), so -v raises only the brain's own loggers.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    if args.verbose:
        for name in ("pocket_brain", "app"):
            logging.getLogger(name).setLevel(logging.DEBUG)
    logging.getLogger("websockets").setLevel(logging.DEBUG if args.trace_frames else logging.INFO)
    load_dotenv(args.env)
    settings = Settings()
    if args.host:
        settings.host = args.host
    if args.port:
        settings.port = args.port
    try:
        asyncio.run(serve(settings))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
