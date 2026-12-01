# SPDX-License-Identifier: GPL-3.0-or-later
"""Pairing, end to end on one machine with the mock BlueZ (see test_le.py):
Android pairs with a proxy, the host pairs with the real device first; an
attribute the real device protects makes Android pair; BlueZ's GATT errors
arrive as the ATT errors they stand for; a bond outlives the proxy.

    python3 tests/test_pairing.py      (exit 0 = pass)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from bumble import att, hci
from bumble.core import UUID, PhysicalTransport, ProtocolError
from bumble.device import Device, DeviceConfiguration, Peer
from bumble.host import Host
from bumble.pairing import PairingConfig
from bumble.transport.common import StreamPacketSink, StreamPacketSource
from dbus_fast.aio import MessageBus

from btproxy import le
from btproxy.bluez import BlueZ
from btproxy.session import Session
from mock_bluez import MockBlueZ

SERVICE = "0000180f-0000-1000-8000-00805f9b34fb"
OPEN = "00002a19-0000-1000-8000-00805f9b34fb"        # anyone reads it
PROTECTED = "00002a1a-0000-1000-8000-00805f9b34fb"   # needs an encrypted link
BROKEN = "00002a1b-0000-1000-8000-00805f9b34fb"      # fails as the test says
WATCH = "D4:11:22:33:44:55"
LOCK = "D4:11:22:33:44:66"                           # refuses to pair
SLOW = "D4:11:22:33:44:77"                           # the user does not answer in time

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


async def att_code(awaitable) -> int | None:
    """The ATT error an operation ends with, None when it succeeds."""
    try:
        await awaitable
    except ProtocolError as error:
        return error.error_code
    return None


async def android_on(sock: socket.socket, irk: bytes | None = None) -> Device:
    """An "Android": a Bumble host on the socket the HAL would get. With an
    identity resolving key it hides behind private addresses, as Android
    does."""
    loop = asyncio.get_running_loop()
    transport, source = await loop.create_connection(StreamPacketSource, sock=sock)
    host = Host(source, StreamPacketSink(transport))
    if irk:
        android = Device(config=DeviceConfiguration(name="android", le_privacy_enabled=True, le_rpa_timeout=0,
                                                    irk=irk), host=host)
    else:
        android = Device(name="android", address=hci.Address("F0:00:00:00:00:01"), host=host)
    android.pairing_config_factory = lambda _connection: PairingConfig(sc=True, mitm=False, bonding=True)
    await android.power_on()
    return android


async def connect(android: Device, address: str, own_address_type=hci.OwnAddressType.PUBLIC):
    seen = {}

    def on_advertisement(adv):
        seen.setdefault(str(adv.address).split("/")[0], adv)

    android.on("advertisement", on_advertisement)
    await android.start_scanning()
    await until(lambda: address in seen)
    await android.stop_scanning()
    android.remove_listener("advertisement", on_advertisement)
    # From its public address, the identity its keys are kept under, or from
    # a private address that resolves to it
    connection = await asyncio.wait_for(
        android.connect(seen[address].address, transport=PhysicalTransport.LE,
                        own_address_type=own_address_type), 15)
    peer = Peer(connection)
    await peer.discover_services()
    service = next(s for s in peer.services if s.uuid == UUID(SERVICE))
    await service.discover_characteristics()
    return connection, peer, {str(c.uuid).lower(): c for c in service.characteristics}


def char(chars: dict, uuid: str):
    return next(c for c in chars.values() if c.uuid == UUID(uuid))


async def main() -> int:
    daemon = subprocess.Popen(["dbus-daemon", "--session", "--nofork", "--print-address=1"],
                              stdout=subprocess.PIPE, text=True)
    address = daemon.stdout.readline().strip()
    state = tempfile.mkdtemp(prefix="btproxy-test-")
    keys_file = os.path.join(state, "keys.json")
    try:
        mock_bus = await MessageBus(bus_address=address).connect()
        mock = MockBlueZ(mock_bus)
        await mock_bus.request_name("org.bluez")
        gatt = [(SERVICE, [
            (OPEN, ["read"], b"\x64", []),
            (PROTECTED, ["read", "write", "encrypt-read", "encrypt-write"], b"\x2a", []),
            (BROKEN, ["read", "write"], b"\x00", []),
        ])]
        watch = mock.add_device(WATCH, "Test Watch", "random", uuids=[SERVICE], gatt=gatt)
        lock = mock.add_device(LOCK, "Test Lock", "random", uuids=[SERVICE], gatt=gatt)
        slow = mock.add_device(SLOW, "Test Slow", "random", uuids=[SERVICE], gatt=gatt)
        mock.pair_errors[lock] = ("org.bluez.Error.AuthenticationFailed", "Authentication Failed")
        mock.pair_delays[slow] = 3.0
        le._PAIR_TIMEOUT = 1.0     # for the slow one; Android would wait 30 s

        bluez = BlueZ()
        await bluez.open(address)
        session = Session(bluez, keys_file=keys_file)
        hal_end, proxy_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        await session.start(proxy_end)
        android = await android_on(hal_end)

        # An attribute the real device protects, before and after pairing
        connection, peer, chars = await connect(android, WATCH)
        check("an open characteristic reads without pairing",
              bytes(await peer.read_value(char(chars, OPEN))) == b"\x64")
        check("a protected one says insufficient authentication",
              await att_code(peer.read_value(char(chars, PROTECTED))) == att.ErrorCode.INSUFFICIENT_AUTHENTICATION)
        check("and so does a write to it",
              await att_code(peer.write_value(char(chars, PROTECTED), b"\x01", with_response=True))
              == att.ErrorCode.INSUFFICIENT_AUTHENTICATION)
        check("the host has not paired yet", not any(c[0] == "Pair" for c in mock.calls))

        await asyncio.wait_for(connection.pair(), 15)
        check("Android pairing makes the host pair with the real device", ("Pair", watch) in mock.calls)
        check("the real device is paired in BlueZ", mock.devices[watch].p["Paired"][1] is True)
        check("Android's link to the proxy is encrypted", bool(connection.is_encrypted))
        check("the protected characteristic now reads",
              bytes(await peer.read_value(char(chars, PROTECTED))) == b"\x2a")
        await peer.write_value(char(chars, PROTECTED), b"\x2b", with_response=True)
        check("and takes a write", any(c[0] == "WriteValue" and c[2] == b"\x2b" for c in mock.calls))
        stored = json.load(open(keys_file)) if os.path.exists(keys_file) else {}
        check("the proxy keeps Android's keys under the real device's address",
              any(WATCH in namespace.upper() and keys for namespace, keys in stored.items()))

        # BlueZ's GATT errors as the ATT errors they stand for
        for (name, text), writing, code in (
                (("org.bluez.Error.NotPermitted", "Read not permitted"), False, att.ErrorCode.READ_NOT_PERMITTED),
                (("org.bluez.Error.NotPermitted", "Write not permitted"), True, att.ErrorCode.WRITE_NOT_PERMITTED),
                (("org.bluez.Error.NotAuthorized", "Operation Not Authorized"), False,
                 att.ErrorCode.INSUFFICIENT_AUTHORIZATION),
                (("org.bluez.Error.NotSupported", "Operation is not supported"), True,
                 att.ErrorCode.REQUEST_NOT_SUPPORTED),
                (("org.bluez.Error.InvalidArguments", "Invalid Length"), True,
                 att.ErrorCode.INVALID_ATTRIBUTE_LENGTH),
                (("org.bluez.Error.Failed", "Operation failed with ATT error: 0x80"), False, 0x80),
                (("org.bluez.Error.Failed", "Operation failed with ATT error: 0xfd"), True,
                 att.ErrorCode.CCCD_IMPROPERLY_CONFIGURED),
                (("org.bluez.Error.Failed", "Operation failed"), False, att.ErrorCode.UNLIKELY_ERROR)):
            mock.errors[BROKEN] = (name, text)
            got = await att_code(peer.write_value(char(chars, BROKEN), b"\x01", with_response=True) if writing
                                 else peer.read_value(char(chars, BROKEN)))
            check(f"{name.rsplit('.', 1)[1]} \"{text}\" is ATT error 0x{int(code):02x}", got == code)
        del mock.errors[BROKEN]
        await connection.disconnect()
        await until(lambda: any(c[0] == "Disconnect" for c in mock.calls))

        # A real device that refuses, and a user who does not answer in time
        connection, peer, chars = await connect(android, LOCK)
        failed = False
        try:
            await asyncio.wait_for(connection.pair(), 15)
        except Exception:
            failed = True
        check("Android's pairing fails when the host's does", failed and ("Pair", lock) in mock.calls)
        check("and the link is not encrypted", not connection.is_encrypted)
        await connection.disconnect()

        connection, peer, chars = await connect(android, SLOW)
        failed = False
        try:
            await asyncio.wait_for(connection.pair(), 15)
        except Exception:
            failed = True
        check("pairing is refused when the host's takes longer than Android waits", failed)
        await until(lambda: mock.devices[slow].p["Paired"][1] is True, 5)
        check("the host's pairing still completes", mock.devices[slow].p["Paired"][1] is True)
        await asyncio.wait_for(connection.pair(), 15)
        check("and Android's next attempt succeeds without another one",
              bool(connection.is_encrypted) and [c for c in mock.calls if c == ("Pair", slow)] == [("Pair", slow)])
        await connection.disconnect()

        # A bond outlives the proxy: a new session on the same key file
        await session.close()
        calls_before = len([c for c in mock.calls if c[0] == "Pair"])
        session = Session(bluez, keys_file=keys_file)
        hal_end2, proxy_end2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        await session.start(proxy_end2)
        keystore = android.keystore
        android2 = await android_on(hal_end2)
        android2.keystore = keystore            # Android kept its bonds as well
        connection, peer, chars = await connect(android2, WATCH)
        await asyncio.wait_for(connection.encrypt(), 15)
        check("after a proxy restart Android encrypts with the keys it has", bool(connection.is_encrypted))
        check("without pairing again", len([c for c in mock.calls if c[0] == "Pair"]) == calls_before)
        check("and reads the protected characteristic",
              bytes(await peer.read_value(char(chars, PROTECTED))) == b"\x2b")
        await connection.disconnect()

        # Android behind private addresses: a bond is found again from another one
        await session.close()
        session = Session(bluez, keys_file=keys_file)
        hal_end3, proxy_end3 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        await session.start(proxy_end3)
        private = await android_on(hal_end3, irk=bytes(range(16, 32)))
        connection, peer, chars = await connect(private, WATCH, hci.OwnAddressType.RANDOM)
        first_address = str(connection.self_address)
        await asyncio.wait_for(connection.pair(), 15)
        check("an Android with private addresses pairs", bool(connection.is_encrypted))
        await connection.disconnect()
        await until(lambda: not session.proxies[watch].connections)
        await private.update_rpa()
        connection, peer, chars = await connect(private, WATCH, hci.OwnAddressType.RANDOM)
        check("it comes back from another private address", str(connection.self_address) != first_address)
        await asyncio.wait_for(connection.encrypt(), 15)
        check("and the proxy knows it by its identity: the link encrypts with the bond's keys",
              bool(connection.is_encrypted))
        check("and the protected characteristic reads",
              bytes(await peer.read_value(char(chars, PROTECTED))) == b"\x2b")
        await connection.disconnect()

        await session.close()
        bluez.close()
        mock_bus.disconnect()
    finally:
        daemon.terminate()
        daemon.wait()
        for name in os.listdir(state):
            os.remove(os.path.join(state, name))
        os.rmdir(state)

    failed = [w for w, ok in results if not ok]
    print(f"{len(results) - len(failed)}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("LOG", "WARNING"))
    sys.exit(asyncio.run(main()))
