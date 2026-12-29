"""Serve the Python brain to a device over Bluetooth Low Energy from this
computer, using bleak as the GATT client (no WebSocket involved).

    python tools/ble_bridge.py                 # scan for the device's service UUID
    python tools/ble_bridge.py --address AA:BB:CC:DD:EE:FF
    python tools/ble_bridge.py --name pocket --mtu 247 -v

Needs the ``ble`` extra (``pip install -e ".[ble]"``). Reads the same .env
as ``pocket-brain serve`` for the model and speech providers.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pocket_brain.apps  # noqa: E402,F401  registers the apps
from pocket_brain.config import Settings, load_dotenv  # noqa: E402
from pocket_brain.protocol import ble as B  # noqa: E402
from pocket_brain.services import build_services  # noqa: E402
from pocket_brain.session import SessionRegistry  # noqa: E402
from pocket_brain.transport.ble_bridge import BleBridge  # noqa: E402

log = logging.getLogger("ble_bridge")


def make_connector(address: str | None, name: str | None, scan_s: float):
    from bleak import BleakClient, BleakScanner

    async def connect(on_disconnected):
        device = None
        if address:
            device = await BleakScanner.find_device_by_address(address, timeout=scan_s)
        else:
            def match(d, ad) -> bool:
                uuids = [u.lower() for u in (ad.service_uuids or [])]
                if B.SERVICE_UUID in uuids:
                    return not name or (d.name or "").lower().startswith(name.lower())
                return bool(name) and (d.name or "").lower().startswith(name.lower())

            device = await BleakScanner.find_device_by_filter(match, timeout=scan_s)
        if device is None:
            raise RuntimeError("no device found (is it advertising and unpaired/bonded with this computer?)")
        # The drop callback goes in at construction: bleak >= 1.0 has no
        # set_disconnected_callback, and without it the bridge would only
        # notice a lost device at the keepalive timeout (30 s).
        client = BleakClient(device, disconnected_callback=on_disconnected)
        await client.connect()
        log.info("connected to %s (%s), mtu %s", device.name, device.address, getattr(client, "mtu_size", "?"))
        return client, device.address

    return connect


async def main_async(args: argparse.Namespace) -> int:
    load_dotenv(args.env)
    settings = Settings()
    services = build_services(settings)
    registry = SessionRegistry(services)
    bridge = BleBridge(registry, make_connector(args.address, args.name, args.scan), mtu=args.mtu)
    log.info("bridge ready (llm=%s stt=%s tts=%s); scanning for service %s",
             services.llm.name, services.stt.name, services.tts.name, B.SERVICE_UUID)
    try:
        await bridge.run()
    finally:
        await registry.shutdown()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve the brain over BLE with bleak")
    parser.add_argument("--address", help="connect to this BLE address instead of scanning by service UUID")
    parser.add_argument("--name", help="only accept devices whose name starts with this")
    parser.add_argument("--mtu", type=int, help="override the negotiated MTU (bleak may not report it)")
    parser.add_argument("--scan", type=float, default=10.0, help="scan timeout in seconds")
    parser.add_argument("--env", default=".env")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    if args.verbose:                       # the brain's loggers only; bleak stays at INFO
        for name in ("pocket_brain", "app", "ble_bridge"):
            logging.getLogger(name).setLevel(logging.DEBUG)
    try:
        return asyncio.run(main_async(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
