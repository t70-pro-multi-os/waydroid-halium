# SPDX-License-Identifier: GPL-3.0-or-later
"""waydroid-bt-broker's shared mode with the real proxy process: a client
speaking the HAL's protocol ("open 0", answer "ok" with a socket over
SCM_RIGHTS) gets a working controller, the proxy gets its state directory
(a bond's keys land there), and closing the connection ends the proxy. The
mock BlueZ stands in for the host's.

    python3 tests/test_broker.py <path to waydroid-bt-broker>
"""
from __future__ import annotations

import array
import asyncio
import importlib.machinery
import importlib.util
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from bumble import hci
from bumble.core import PhysicalTransport
from bumble.device import Device, Peer
from bumble.host import Host
from bumble.pairing import PairingConfig
from bumble.transport.common import StreamPacketSink, StreamPacketSource
from dbus_fast.aio import MessageBus

from mock_bluez import MockBlueZ
from test_le import BODY_LOCATION, HR_SERVICE, WATCH, check, results, until


class StubHost:
    def denied(self):
        return False

    def android_ready(self):
        return True

    def notify(self, what):
        raise AssertionError("shared mode must not notify")


def hal_open(path: str) -> tuple[socket.socket, int]:
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.connect(path)
    conn.sendall(b"open 0\n")
    fds = array.array("i")
    msg, ancdata, _, _ = conn.recvmsg(128, socket.CMSG_LEN(fds.itemsize))
    for level, kind, data in ancdata:
        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
            fds.frombytes(data[:fds.itemsize])
    assert msg.strip() == b"ok", msg
    return conn, fds[0]


async def main(broker_path: str) -> int:
    daemon = subprocess.Popen(["dbus-daemon", "--session", "--nofork", "--print-address=1"],
                              stdout=subprocess.PIPE, text=True)
    address = daemon.stdout.readline().strip()
    tmp = tempfile.mkdtemp()
    try:
        mock_bus = await MessageBus(bus_address=address).connect()
        mock = MockBlueZ(mock_bus)
        await mock_bus.request_name("org.bluez")
        mock.add_device(WATCH, "Test Watch", "random", uuids=[HR_SERVICE],
                        gatt=[(HR_SERVICE, [(BODY_LOCATION, ["read"], b"\x02", [])])])

        wrapper = os.path.join(tmp, "waydroid-bt-proxy")
        with open(wrapper, "w") as f:
            f.write(f"#!/bin/sh\ncd {os.path.join(HERE, '..')}\n"
                    f"exec {sys.executable} -m btproxy \"$@\" --bus '{address}'\n")
        os.chmod(wrapper, stat.S_IRWXU)
        os.environ["WAYDROID_BT_PROXY"] = wrapper

        loader = importlib.machinery.SourceFileLoader("broker", broker_path)
        spec = importlib.util.spec_from_loader("broker", loader)
        broker = importlib.util.module_from_spec(spec)
        loader.exec_module(broker)
        broker.MODE_FILE = os.path.join(tmp, "mode")      # absent: shared
        broker.STATE_DIR = os.path.join(tmp, "state")
        check("shared is the default with the proxy installed", broker.Broker.shared())

        path = os.path.join(tmp, "broker.sock")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(path)
        listener.listen(4)
        b = broker.Broker(StubHost())
        threading.Thread(target=b.serve, args=(listener,), daemon=True).start()

        conn, fd = await asyncio.get_running_loop().run_in_executor(None, hal_open, path)
        check("the HAL gets ok and a socket", fd >= 0)

        loop = asyncio.get_running_loop()
        transport, source = await loop.create_connection(StreamPacketSource, sock=socket.socket(fileno=fd))
        android = Device(name="android", address=hci.Address("F0:00:00:00:00:01"),
                         host=Host(source, StreamPacketSink(transport)))
        android.pairing_config_factory = lambda _connection: PairingConfig(sc=True, mitm=False, bonding=True)
        await asyncio.wait_for(android.power_on(), 20)
        check("the proxy has its state directory, for it alone",
              os.path.isdir(broker.STATE_DIR) and stat.S_IMODE(os.stat(broker.STATE_DIR).st_mode) == 0o700)
        seen = {}
        android.on("advertisement", lambda adv: seen.setdefault(str(adv.address).split("/")[0], adv))
        await android.start_scanning()
        await until(lambda: WATCH in seen, 10)
        check("through the broker, Android sees the host's device", WATCH in seen)
        await android.stop_scanning()
        connection = await asyncio.wait_for(
            android.connect(seen[WATCH].address, transport=PhysicalTransport.LE,
                            own_address_type=hci.OwnAddressType.PUBLIC), 15)
        peer = Peer(connection)
        await peer.discover_services()
        service = next(s for s in peer.services if str(s.uuid).lower().startswith("180d") or "180d" in str(s.uuid).lower())
        await service.discover_characteristics()
        value = await peer.read_value(service.characteristics[0])
        check("and reads from it", bytes(value) == b"\x02")
        await asyncio.wait_for(connection.pair(), 15)
        keys = os.path.join(broker.STATE_DIR, "keys.json")
        await until(lambda: os.path.exists(keys), 5)
        check("pairing leaves the bond's keys in the state directory, readable by the owner only",
              os.path.exists(keys) and stat.S_IMODE(os.stat(keys).st_mode) == 0o600)
        check("the adapter stayed with the host (never powered off)",
              not any(c[0] in ("power_off",) for c in mock.calls))

        transport.close()
        conn.close()
        await until(lambda: b.owner is None, 10)
        check("closing the HAL's connection ends the session", b.owner is None)
        mock_bus.disconnect()
    finally:
        daemon.terminate()
        daemon.wait()

    failed = [w for w, ok in results if not ok]
    print(f"{len(results) - len(failed)}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1])))
