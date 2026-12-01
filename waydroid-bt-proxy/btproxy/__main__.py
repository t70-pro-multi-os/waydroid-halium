# SPDX-License-Identifier: GPL-3.0-or-later
"""waydroid-bt-proxy --fd N [--index I]

Run by waydroid-bt-broker for one Android Bluetooth session: fd N is the
host end of the socket whose other end Android's Bluetooth HAL got; I is the
controller index Android asked for (hciI in BlueZ, which keeps it). Exits
when Android closes its end.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import socket
import sys

from .bluez import ADAPTER, BlueZ
from .session import Session

log = logging.getLogger("waydroid-bt-proxy")


async def run(fd: int, index: int, bus_address: str | None) -> int:
    bluez = BlueZ()
    await bluez.open(bus_address)
    adapter = f"/org/bluez/hci{index}"
    if ADAPTER not in bluez.objects.get(adapter, {}):
        log.error("BlueZ has no %s", adapter)
        return 1
    session = Session(bluez, adapter)
    await session.start(socket.socket(fileno=fd))
    await session.closed.wait()
    await session.close()
    bluez.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="waydroid-bt-proxy")
    parser.add_argument("--fd", type=int, required=True)
    parser.add_argument("--index", type=int, default=0)
    parser.add_argument("--bus", help="D-Bus address (default: the system bus)")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(name)s: %(message)s")
    if not args.debug:
        logging.getLogger("bumble").setLevel(logging.WARNING)
    return asyncio.run(run(args.fd, args.index, args.bus))


if __name__ == "__main__":
    sys.exit(main())
