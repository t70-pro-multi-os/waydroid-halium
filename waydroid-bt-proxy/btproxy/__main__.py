# SPDX-License-Identifier: GPL-3.0-or-later
"""waydroid-bt-proxy --fd N [--index I] [--state DIR]

Run by waydroid-bt-broker for one Android Bluetooth session: fd N is the
host end of the socket whose other end Android's Bluetooth HAL got; I is the
controller index Android asked for (hciI in BlueZ, which keeps it). DIR
keeps what has to outlive the session: the keys of Android's bonds
(keys.json, readable by the owner only). Exits when Android closes its end.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import socket
import sys

from .bluez import ADAPTER, BlueZ
from .session import Session

log = logging.getLogger("waydroid-bt-proxy")


async def run(fd: int, index: int, bus_address: str | None, keys_file: str | None = None) -> int:
    bluez = BlueZ()
    await bluez.open(bus_address)
    adapter = f"/org/bluez/hci{index}"
    if ADAPTER not in bluez.objects.get(adapter, {}):
        log.error("BlueZ has no %s", adapter)
        return 1
    session = Session(bluez, adapter, keys_file)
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
    parser.add_argument("--state", metavar="DIR", help="directory for the keys of Android's bonds")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(name)s: %(message)s")
    if not args.debug:
        logging.getLogger("bumble").setLevel(logging.WARNING)
    keys_file = None
    if args.state:
        # Link keys: for the owner only, the files Bumble writes included
        os.umask(0o077)
        os.makedirs(args.state, mode=0o700, exist_ok=True)
        keys_file = os.path.join(args.state, "keys.json")
    return asyncio.run(run(args.fd, args.index, args.bus, keys_file))


if __name__ == "__main__":
    sys.exit(main())
