# SPDX-License-Identifier: GPL-3.0-or-later
"""End to end on one machine, no radio: a private D-Bus with the mock
BlueZ (one LE device, a heart-rate-like GATT database), btproxy's session,
and an "Android" Bumble host on the other end of the socket the HAL would
get. Android scans, connects, discovers, reads, writes and subscribes; each
must reach BlueZ, and a BlueZ notification must reach Android.

    python3 tests/test_le.py      (exit 0 = pass)
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "mock"))

from bumble import hci
from bumble.core import UUID, PhysicalTransport
from bumble.device import Device, Peer
from bumble.host import Host
from bumble.transport.common import StreamPacketSink, StreamPacketSource
from dbus_fast.aio import MessageBus

from btproxy.bluez import BlueZ
from btproxy.session import Session
from mock_bluez import MockBlueZ

HR_SERVICE = "0000180d-0000-1000-8000-00805f9b34fb"
HR_MEASUREMENT = "00002a37-0000-1000-8000-00805f9b34fb"
BODY_LOCATION = "00002a38-0000-1000-8000-00805f9b34fb"
CONTROL_POINT = "00002a39-0000-1000-8000-00805f9b34fb"
USER_DESCRIPTION = "00002901-0000-1000-8000-00805f9b34fb"
WATCH = "D4:11:22:33:44:55"

results: list[tuple[str, bool]] = []


def check(what: str, ok: bool) -> None:
    results.append((what, ok))
    print(("PASS " if ok else "FAIL ") + what, flush=True)


async def until(predicate, timeout: float = 5.0) -> bool:
    end = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < end:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return predicate()


async def main() -> int:
    daemon = subprocess.Popen(["dbus-daemon", "--session", "--nofork", "--print-address=1"],
                              stdout=subprocess.PIPE, text=True)
    address = daemon.stdout.readline().strip()
    try:
        mock_bus = await MessageBus(bus_address=address).connect()
        mock = MockBlueZ(mock_bus)
        await mock_bus.request_name("org.bluez")
        mock.add_device(WATCH, "Test Watch", "random", manufacturer={0x0075: b"\x01\x02"},
                        uuids=[HR_SERVICE],
                        gatt=[(HR_SERVICE, [
                            (HR_MEASUREMENT, ["notify"], b"\x00\x48", []),
                            (BODY_LOCATION, ["read"], b"\x02", [(USER_DESCRIPTION, b"wrist")]),
                            (CONTROL_POINT, ["write"], b"", []),
                        ])])

        bluez = BlueZ()
        await bluez.open(address)
        session = Session(bluez)
        hal_end, proxy_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        await session.start(proxy_end)
        check("session mirrors the LE device", len(session.proxies) == 1)

        loop = asyncio.get_running_loop()
        _, source = await loop.create_connection(StreamPacketSource, sock=hal_end)
        sink = StreamPacketSink(_)
        android = Device(name="android", address=hci.Address("F0:00:00:00:00:01"), host=Host(source, sink))
        await android.power_on()
        check("Android's controller reports the host adapter's address",
              str(android.public_address).startswith("C0:FF:EE:00:00:01"))

        seen = {}
        android.on("advertisement", lambda adv: seen.setdefault(str(adv.address).split("/")[0], adv))
        await android.start_scanning()
        await until(lambda: WATCH in seen)
        check("scanning starts BlueZ discovery", ("StartDiscovery",) in mock.calls)
        adv = seen.get(WATCH)
        check("Android sees the watch advertising", adv is not None)
        if adv is not None:
            data = adv.data
            name = data.get(data.COMPLETE_LOCAL_NAME) if hasattr(data, "get") else None
            check("its name and manufacturer data are mirrored",
                  b"\x75\x00\x01\x02" in bytes(adv.data) and (name in (None, "Test Watch")))
        await android.stop_scanning()
        await until(lambda: ("StopDiscovery",) in mock.calls, 2)
        check("stopping the scan stops BlueZ discovery", ("StopDiscovery",) in mock.calls)

        connection = await asyncio.wait_for(
            android.connect(adv.address, transport=PhysicalTransport.LE), 15)
        check("Android connects", connection is not None)
        check("the real device was connected in BlueZ first",
              any(c[0] == "Connect" for c in mock.calls))

        peer = Peer(connection)
        await peer.discover_services()
        services = [s for s in peer.services if s.uuid == UUID(HR_SERVICE)]
        check("the GATT service is mirrored", len(services) == 1)
        await services[0].discover_characteristics()
        chars = {str(c.uuid).lower(): c for c in services[0].characteristics}

        def char(uuid: str):
            return next((c for c in services[0].characteristics if c.uuid == UUID(uuid)), None)

        location = char(BODY_LOCATION)
        value = await peer.read_value(location)
        check("a read reaches BlueZ and returns its value", bytes(value) == b"\x02")
        await location.discover_descriptors()
        desc = next((d for d in location.descriptors if d.type == UUID(USER_DESCRIPTION)), None)
        dvalue = await peer.read_value(desc) if desc else b""
        check("descriptors are mirrored and read through", bytes(dvalue) == b"wrist")

        await peer.write_value(char(CONTROL_POINT), b"\x01", with_response=True)
        check("a write reaches BlueZ as a request",
              any(c[0] == "WriteValue" and c[2] == b"\x01" and c[3] == "request" for c in mock.calls))

        got = []
        await peer.subscribe(char(HR_MEASUREMENT), lambda v: got.append(bytes(v)))
        await until(lambda: any(c[0] == "StartNotify" for c in mock.calls))
        check("subscribing starts BlueZ notifications", any(c[0] == "StartNotify" for c in mock.calls))
        mock.notify(HR_MEASUREMENT, b"\x00\x50")
        await until(lambda: got)
        check("a BlueZ notification reaches Android", got == [b"\x00\x50"])

        await connection.disconnect()
        await until(lambda: any(c[0] == "Disconnect" for c in mock.calls))
        check("Android disconnecting releases notifications and the BlueZ connection it made",
              any(c[0] == "StopNotify" for c in mock.calls) and any(c[0] == "Disconnect" for c in mock.calls))

        await session.close()
        bluez.close()
        mock_bus.disconnect()
    finally:
        daemon.terminate()
        daemon.wait()

    failed = [w for w, ok in results if not ok]
    print(f"{len(results) - len(failed)}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("LOG", "WARNING"))
    sys.exit(asyncio.run(main()))
