# SPDX-License-Identifier: GPL-3.0-or-later
"""LE devices the host's BlueZ sees, mirrored onto Android's virtual link.

Each one is a Bumble device with the real device's address on the same
LocalLink as the controller Android talks to. It advertises what BlueZ last
saw from the real device, and serves the real device's GATT database, every
read, write and notification going to BlueZ (org.bluez GATT API). The radio
stays with the host: BlueZ keeps the one link to the real device, and other
host users of it (an earbud's audio) are not disturbed.

When Android asks to connect to one, its controller holds the connection
until the real device is connected in BlueZ and its services are resolved
(the proxy's database is then built), and lets it complete on the proxy's
next advertisement.

Pairing has two halves. Android pairs with the proxy, without input or
output (just works); before the proxy accepts, the host pairs with the real
device (org.bluez.Device1.Pair), and whatever that asks of the user (a
passkey, a confirmation) the host's own Bluetooth agent asks. The keys
Android gets are the proxy's, kept in the session's key file so that a bond
outlives the proxy. A real device that wants an encrypted link for an
attribute makes BlueZ say "Not paired"; Android gets the ATT error that
makes it pair, and the read or write then goes through.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING

from bumble import att, gatt, hci
from bumble.controller import Controller
from bumble.core import AdvertisingData, UUID
from bumble.device import Connection, Device
from bumble.host import Host
from bumble.keys import JsonKeyStore
from bumble.pairing import PairingConfig, PairingDelegate
from bumble.transport.common import AsyncPipeSink

from .bluez import DEVICE, GATT_CHARACTERISTIC, GATT_DESCRIPTOR, BlueZ, BlueZError

if TYPE_CHECKING:
    from .session import Session

log = logging.getLogger(__name__)

# BlueZ GATT flags -> ATT characteristic properties
_PROPERTY_FLAGS = {
    "broadcast": gatt.Characteristic.Properties.BROADCAST,
    "read": gatt.Characteristic.Properties.READ,
    "write-without-response": gatt.Characteristic.Properties.WRITE_WITHOUT_RESPONSE,
    "write": gatt.Characteristic.Properties.WRITE,
    "notify": gatt.Characteristic.Properties.NOTIFY,
    "indicate": gatt.Characteristic.Properties.INDICATE,
    "authenticated-signed-writes": gatt.Characteristic.Properties.AUTHENTICATED_SIGNED_WRITES,
    "extended-properties": gatt.Characteristic.Properties.EXTENDED_PROPERTIES,
}
_CCCD = UUID.from_16_bits(0x2902)
_CONNECT_TIMEOUT = 20.0
# Android's SMP gives up 30 s after its pairing request
_PAIR_TIMEOUT = 25.0


def att_error(error: BlueZError, writing: bool) -> att.ATT_Error:
    """BlueZ's D-Bus error for a GATT operation as the ATT error it stands
    for (the reverse of create_gatt_dbus_error in BlueZ's gatt-client.c)."""
    text = error.text.lower()
    code = att.ErrorCode.UNLIKELY_ERROR
    if error.name == "org.bluez.Error.NotPermitted":
        if "not paired" in text:
            code = att.ErrorCode.INSUFFICIENT_AUTHENTICATION
        elif writing:
            code = att.ErrorCode.WRITE_NOT_PERMITTED
        else:
            code = att.ErrorCode.READ_NOT_PERMITTED
    elif error.name == "org.bluez.Error.NotAuthorized":
        code = att.ErrorCode.INSUFFICIENT_AUTHORIZATION
    elif error.name == "org.bluez.Error.NotSupported":
        code = att.ErrorCode.REQUEST_NOT_SUPPORTED
    elif error.name == "org.bluez.Error.InvalidArguments":
        code = att.ErrorCode.INVALID_OFFSET if "offset" in text else att.ErrorCode.INVALID_ATTRIBUTE_LENGTH
    elif error.name == "org.bluez.Error.Failed":
        number = re.search(r"att error: 0x([0-9a-f]{2})", text)
        if number:
            code = att.ErrorCode(int(number.group(1), 16))
    return att.ATT_Error(code, message=str(error))


class JustWorks(PairingDelegate):
    """Android's pairing with a proxy: no input, no output, and accepted
    once the host has paired with the real device."""

    def __init__(self, proxy: Proxy) -> None:
        super().__init__(PairingDelegate.NO_OUTPUT_NO_INPUT)
        self.proxy = proxy

    async def accept(self) -> bool:
        return await self.proxy.pair_real_device()


_BASE = "-0000-1000-8000-00805f9b34fb"


def norm_uuid(uuid: str) -> UUID:
    """A BlueZ UUID string as Bumble's UUID, 16 bits when it is on the Bluetooth base."""
    u = uuid.lower()
    if u.startswith("0000") and u.endswith(_BASE) and len(u) == 36:
        return UUID.from_16_bits(int(u[4:8], 16))
    return UUID(u)


def is_16(uuid: UUID) -> bool:
    return len(uuid.to_bytes()) == 2


def is_le(props: dict) -> bool:
    """A device BlueZ knows over LE: an LE address type, or LE advertising seen."""
    return (props.get("AddressType") == "random"
            or "AdvertisingFlags" in props
            or "ManufacturerData" in props
            or "ServiceData" in props
            or ("Class" not in props and "RSSI" in props))


def advertising_data(props: dict) -> tuple[bytes, bytes]:
    """Legacy advertising and scan response data from what BlueZ last saw."""
    adv: list[tuple[int, bytes]] = []
    flags = props.get("AdvertisingFlags")
    adv.append((AdvertisingData.FLAGS, bytes(flags) if flags else bytes([0x06])))
    for company, data in sorted((props.get("ManufacturerData") or {}).items()):
        adv.append((AdvertisingData.MANUFACTURER_SPECIFIC_DATA, int(company).to_bytes(2, "little") + bytes(data)))
    for uuid, data in sorted((props.get("ServiceData") or {}).items()):
        u = norm_uuid(uuid)
        if is_16(u):
            adv.append((AdvertisingData.SERVICE_DATA_16_BIT_UUID, u.to_bytes() + bytes(data)))
        else:
            adv.append((AdvertisingData.SERVICE_DATA_128_BIT_UUID, u.to_bytes(force_128=True) + bytes(data)))
    uuids = [norm_uuid(u) for u in props.get("UUIDs", [])]
    uuids16 = b"".join(u.to_bytes() for u in uuids if is_16(u))
    uuids128 = b"".join(u.to_bytes(force_128=True) for u in uuids if not is_16(u))
    if uuids16:
        adv.append((AdvertisingData.COMPLETE_LIST_OF_16_BIT_SERVICE_CLASS_UUIDS, uuids16))
    if uuids128:
        adv.append((AdvertisingData.COMPLETE_LIST_OF_128_BIT_SERVICE_CLASS_UUIDS, uuids128))
    if "Appearance" in props:
        adv.append((AdvertisingData.APPEARANCE, int(props["Appearance"]).to_bytes(2, "little")))
    if "TxPower" in props:
        adv.append((AdvertisingData.TX_POWER_LEVEL, int(props["TxPower"]).to_bytes(1, "little", signed=True)))
    name = props.get("Name")

    # Up to 31 bytes each; what does not fit goes to the scan response.
    first, second, size = [], [], 0
    for ad_type, data in adv:
        entry = 2 + len(data)
        if size + entry <= 31:
            first.append((ad_type, data))
            size += entry
        else:
            second.append((ad_type, data))
    scan = []
    if name:
        scan.append((AdvertisingData.COMPLETE_LOCAL_NAME, name.encode()[:29]))
    scan_size = sum(2 + len(d) for _, d in scan)
    for ad_type, data in second:
        if scan_size + 2 + len(data) <= 31:
            scan.append((ad_type, data))
            scan_size += 2 + len(data)
        else:
            log.debug("advertising entry 0x%02x does not fit; left out", ad_type)
    return bytes(AdvertisingData(first)), bytes(AdvertisingData(scan))


def bumble_address(props: dict) -> hci.Address:
    address_type = (hci.Address.RANDOM_DEVICE_ADDRESS if props.get("AddressType") == "random"
                    else hci.Address.PUBLIC_DEVICE_ADDRESS)
    return hci.Address(props["Address"], address_type)


class Proxy:
    """One real LE device on the virtual link."""

    def __init__(self, session: Session, path: str, props: dict) -> None:
        self.session = session
        self.bluez: BlueZ = session.bluez
        self.path = path
        self.address = bumble_address(props)
        public = self.address.address_type == hci.Address.PUBLIC_DEVICE_ADDRESS
        self.controller = Controller(f"proxy {props['Address']}", link=session.link,
                                     public_address=self.address if public else None)
        self.device = Device(name=props.get("Name") or props["Address"],
                             address=self.address if not public else hci.Address.ANY_RANDOM,
                             host=Host(self.controller, AsyncPipeSink(self.controller)))
        self.own_address_type = hci.OwnAddressType.PUBLIC if public else hci.OwnAddressType.RANDOM
        self.ready = False
        self.preparing: asyncio.Task | None = None
        self.connected_by_us = False
        self.characteristics: dict[str, gatt.Characteristic] = {}   # BlueZ path -> proxy characteristic
        self.notifying: set[str] = set()
        self.connections: list[Connection] = []
        if session.keys_file:
            # Android's keys for this proxy, under the real device's address
            self.device.keystore = JsonKeyStore(str(self.address), session.keys_file)
        self.device.pairing_config_factory = lambda _connection: PairingConfig(
            sc=True, mitm=False, bonding=True, delegate=JustWorks(self))
        self.device.on("connection", self._on_connection)
        self.device.on("characteristic_subscription", self._on_subscription)
        self.advertised: tuple[bytes, bytes] | None = None

    async def start(self, props: dict) -> None:
        await self.device.power_on()
        await self.update(props)

    async def update(self, props: dict) -> None:
        """Advertise what BlueZ last saw from the real device."""
        data = advertising_data(props)
        if data == self.advertised:
            return
        if self.device.is_advertising:
            await self.device.stop_advertising()
        await self.device.start_advertising(advertising_data=data[0], scan_response_data=data[1],
                                            own_address_type=self.own_address_type, auto_restart=True)
        self.advertised = data

    async def close(self) -> None:
        for connection in list(self.connections):
            try:
                await connection.disconnect()
            except Exception:
                pass
        await self._release()
        if self.device.is_advertising:
            await self.device.stop_advertising()
        self.session.link.remove_controller(self.controller)

    # Connecting: the real device first --------------------------------------

    def prepare(self) -> None:
        if self.ready or (self.preparing and not self.preparing.done()):
            return
        self.preparing = asyncio.create_task(self._prepare())

    async def _prepare(self) -> None:
        try:
            dprops = self.bluez.props(self.path, DEVICE)
            if not dprops.get("Connected"):
                log.info("%s: connecting in BlueZ for Android", self.address)
                await self.bluez.connect_device(self.path)
                self.connected_by_us = True
            if not await self.bluez.wait_for(self.path, DEVICE, "ServicesResolved", True, _CONNECT_TIMEOUT):
                raise BlueZError("timeout", "services not resolved")
            self._build_database()
            self.ready = True
            log.info("%s: ready (%d services)", self.address, len(self.device.gatt_server.attributes))
        except Exception as error:
            log.warning("%s: cannot connect the real device: %s", self.address, error)
            self.session.connection_failed(self.address)

    def _build_database(self) -> None:
        services = []
        for s in self.bluez.gatt_tree(self.path):
            characteristics = []
            for c in s["characteristics"]:
                properties = gatt.Characteristic.Properties(0)
                for flag in c["flags"]:
                    properties |= _PROPERTY_FLAGS.get(flag, 0)
                permissions = gatt.Characteristic.Permissions(0)
                if properties & gatt.Characteristic.Properties.READ:
                    permissions |= gatt.Characteristic.Permissions.READABLE
                if properties & (gatt.Characteristic.Properties.WRITE |
                                 gatt.Characteristic.Properties.WRITE_WITHOUT_RESPONSE):
                    permissions |= gatt.Characteristic.Permissions.WRITEABLE
                path = c["path"]
                write_type = "request" if "write" in c["flags"] else "command"
                descriptors = [
                    gatt.Descriptor(norm_uuid(d["uuid"]),
                                    gatt.Descriptor.Permissions.READABLE | gatt.Descriptor.Permissions.WRITEABLE,
                                    gatt.CharacteristicValue(read=self._reader(d["path"], GATT_DESCRIPTOR),
                                                             write=self._writer(d["path"], GATT_DESCRIPTOR, None)))
                    for d in c["descriptors"] if norm_uuid(d["uuid"]) != _CCCD]
                characteristic = gatt.Characteristic(
                    norm_uuid(c["uuid"]), properties, permissions,
                    gatt.CharacteristicValue(read=self._reader(path, GATT_CHARACTERISTIC),
                                             write=self._writer(path, GATT_CHARACTERISTIC, write_type)),
                    descriptors)
                self.characteristics[path] = characteristic
                characteristics.append(characteristic)
            services.append(gatt.Service(norm_uuid(s["uuid"]), characteristics, primary=s["primary"]))
        self.device.gatt_server.attributes.clear()
        self.device.gatt_server.attributes_by_handle.clear()
        self.device.gatt_server.services.clear()
        self.device.gatt_server.add_services(services)

    def _reader(self, path: str, iface: str):
        async def read(_connection: Connection) -> bytes:
            try:
                return await self.bluez.read_value(path, iface)
            except BlueZError as error:
                raise att_error(error, False) from error
        return read

    def _writer(self, path: str, iface: str, write_type: str | None):
        async def write(_connection: Connection, value: bytes) -> None:
            try:
                await self.bluez.write_value(path, iface, value, write_type)
            except BlueZError as error:
                raise att_error(error, True) from error
        return write

    # Pairing: the real device with the host first -----------------------------

    async def pair_real_device(self) -> bool:
        """Android asks to pair with the proxy. True once the real device is
        paired with the host (it was already, or BlueZ did it now)."""
        if self.bluez.props(self.path, DEVICE).get("Paired"):
            return True
        log.info("%s: pairing in BlueZ for Android", self.address)
        try:
            await asyncio.wait_for(self.bluez.pair(self.path), _PAIR_TIMEOUT)
        except asyncio.TimeoutError:
            # BlueZ goes on (the user may still be answering the host's
            # question); Android's next attempt finds the device paired.
            log.warning("%s: the host's pairing takes longer than Android waits", self.address)
            return False
        except BlueZError as error:
            if error.name == "org.bluez.Error.AlreadyExists":
                return True
            log.warning("%s: the host could not pair: %s", self.address, error)
            return False
        return True

    # Android's side of the link ------------------------------------------------

    def _on_connection(self, connection: Connection) -> None:
        self.connections.append(connection)
        connection.on("disconnection", lambda _reason: asyncio.create_task(self._on_disconnection(connection)))
        connection.on("pairing_failure", lambda _reason: self._forget_pairing(connection))

    def _forget_pairing(self, connection: Connection) -> None:
        """Bumble keeps a failed pairing session for the connection, and gives
        it Android's next pairing request, which then goes unanswered. Android
        does try again on the same link (once the host has paired, for one)."""
        self.device.smp_manager.sessions.pop(connection.handle, None)

    async def _on_disconnection(self, connection: Connection) -> None:
        if connection in self.connections:
            self.connections.remove(connection)
        if not self.connections:
            await self._release()

    async def _release(self) -> None:
        for path in list(self.notifying):
            try:
                await self.bluez.stop_notify(path)
            except BlueZError:
                pass
        self.notifying.clear()
        if self.connected_by_us:
            self.connected_by_us = False
            try:
                await self.bluez.disconnect_device(self.path)
            except BlueZError:
                pass
        self.ready = False

    def _on_subscription(self, _connection: Connection, characteristic: gatt.Characteristic,
                         notify: bool, indicate: bool) -> None:
        path = next((p for p, c in self.characteristics.items() if c is characteristic), None)
        if path is None:
            return
        if (notify or indicate) and path not in self.notifying:
            self.notifying.add(path)
            asyncio.create_task(self._call(self.bluez.start_notify(path), "StartNotify", path))
        elif not (notify or indicate) and path in self.notifying:
            self.notifying.discard(path)
            asyncio.create_task(self._call(self.bluez.stop_notify(path), "StopNotify", path))

    async def _call(self, coroutine, what: str, path: str) -> None:
        try:
            await coroutine
        except BlueZError as error:
            log.warning("%s %s: %s", what, path, error)

    # BlueZ's side -------------------------------------------------------------

    def on_bluez_change(self, path: str, iface: str, changed: dict) -> None:
        if iface == GATT_CHARACTERISTIC and "Value" in changed and path in self.notifying:
            characteristic = self.characteristics.get(path)
            if characteristic is not None:
                asyncio.create_task(self.device.notify_subscribers(characteristic, bytes(changed["Value"])))
        elif path == self.path and iface == DEVICE:
            if changed.get("Connected") is False and self.connections:
                log.info("%s: the real device disconnected", self.address)
                self.connected_by_us = False
                for connection in list(self.connections):
                    asyncio.create_task(connection.disconnect())
            elif not self.connections and any(k in changed for k in
                                              ("ManufacturerData", "ServiceData", "UUIDs", "Name", "AdvertisingFlags")):
                asyncio.create_task(self.update(self.bluez.props(self.path, DEVICE)))
