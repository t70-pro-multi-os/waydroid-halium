# SPDX-License-Identifier: GPL-3.0-or-later
"""The host's BlueZ over D-Bus (org.bluez), as much as the proxy needs.

One object cache, kept current from ObjectManager and PropertiesChanged,
and plain method calls. Values arrive unwrapped (no dbus_fast Variants).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from dbus_fast import BusType, Message, MessageType, Variant
from dbus_fast.aio import MessageBus

log = logging.getLogger(__name__)

BLUEZ = "org.bluez"
ADAPTER = "org.bluez.Adapter1"
DEVICE = "org.bluez.Device1"
GATT_SERVICE = "org.bluez.GattService1"
GATT_CHARACTERISTIC = "org.bluez.GattCharacteristic1"
GATT_DESCRIPTOR = "org.bluez.GattDescriptor1"
PROPERTIES = "org.freedesktop.DBus.Properties"
OBJECT_MANAGER = "org.freedesktop.DBus.ObjectManager"


class BlueZError(Exception):
    def __init__(self, name: str, text: str = ""):
        super().__init__(f"{name}: {text}" if text else name)
        self.name = name
        self.text = text


def unwrap(value: Any) -> Any:
    if isinstance(value, Variant):
        return unwrap(value.value)
    if isinstance(value, dict):
        return {k: unwrap(v) for k, v in value.items()}
    if isinstance(value, list):
        return [unwrap(v) for v in value]
    return value


class BlueZ:
    """objects: path -> {interface: {property: value}}"""

    def __init__(self) -> None:
        self.bus: MessageBus | None = None
        self.objects: dict[str, dict[str, dict[str, Any]]] = {}
        self.listeners: list[Callable[[str, str, dict[str, Any], list[str]], None]] = []
        self.removed_listeners: list[Callable[[str, list[str]], None]] = []

    async def open(self, bus_address: str | None = None) -> None:
        if bus_address:
            self.bus = await MessageBus(bus_address=bus_address).connect()
        else:
            self.bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        self.bus.add_message_handler(self._on_message)
        for rule in (
            f"type='signal',sender='{BLUEZ}',interface='{OBJECT_MANAGER}'",
            f"type='signal',sender='{BLUEZ}',interface='{PROPERTIES}',member='PropertiesChanged'",
        ):
            await self._call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                             "AddMatch", "s", [rule])
        (managed,) = await self.call("/", OBJECT_MANAGER, "GetManagedObjects")
        self.objects = {path: unwrap(ifaces) for path, ifaces in managed.items()}

    def close(self) -> None:
        if self.bus:
            self.bus.disconnect()
            self.bus = None

    async def _call(self, dest: str, path: str, iface: str, member: str, sig: str = "",
                    body: list | None = None) -> list:
        assert self.bus
        reply = await self.bus.call(Message(destination=dest, path=path, interface=iface,
                                            member=member, signature=sig, body=body or []))
        if reply.message_type == MessageType.ERROR:
            raise BlueZError(reply.error_name or "error", str(reply.body[0]) if reply.body else "")
        return reply.body

    async def call(self, path: str, iface: str, member: str, sig: str = "",
                   body: list | None = None) -> list:
        return await self._call(BLUEZ, path, iface, member, sig, body)

    def _on_message(self, msg: Message) -> None:
        if msg.message_type != MessageType.SIGNAL:
            return
        if msg.interface == PROPERTIES and msg.member == "PropertiesChanged":
            iface, changed, invalidated = msg.body
            changed = unwrap(changed)
            self.objects.setdefault(msg.path, {}).setdefault(iface, {}).update(changed)
            for name in invalidated:
                self.objects[msg.path][iface].pop(name, None)
            for listener in list(self.listeners):
                listener(msg.path, iface, changed, invalidated)
        elif msg.interface == OBJECT_MANAGER and msg.member == "InterfacesAdded":
            path, ifaces = msg.body
            ifaces = unwrap(ifaces)
            self.objects.setdefault(path, {}).update(ifaces)
            for iface, props in ifaces.items():
                for listener in list(self.listeners):
                    listener(path, iface, props, [])
        elif msg.interface == OBJECT_MANAGER and msg.member == "InterfacesRemoved":
            path, ifaces = msg.body
            obj = self.objects.get(path, {})
            for iface in ifaces:
                obj.pop(iface, None)
            if not obj:
                self.objects.pop(path, None)
            for listener in list(self.removed_listeners):
                listener(path, ifaces)

    # Objects ------------------------------------------------------------

    def adapter_path(self) -> str | None:
        paths = sorted(p for p, i in self.objects.items() if ADAPTER in i)
        return paths[0] if paths else None

    def props(self, path: str, iface: str) -> dict[str, Any]:
        return self.objects.get(path, {}).get(iface, {})

    def devices(self) -> dict[str, dict[str, Any]]:
        return {p: i[DEVICE] for p, i in self.objects.items() if DEVICE in i}

    def device_path(self, address: str) -> str | None:
        for path, props in self.devices().items():
            if props.get("Address", "").upper() == address.upper():
                return path
        return None

    def gatt_tree(self, device_path: str) -> list[dict]:
        """[{path, uuid, primary, characteristics: [{path, uuid, flags, handle, descriptors: [...]}]}],
        in handle order where BlueZ gives handles, else in path order."""
        def children(parent: str, iface: str, link: str) -> list[tuple[str, dict]]:
            found = [(p, i[iface]) for p, i in self.objects.items()
                     if iface in i and i[iface].get(link) == parent]
            return sorted(found, key=lambda item: (item[1].get("Handle", 0), item[0]))

        services = []
        for spath, sprops in children(device_path, GATT_SERVICE, "Device"):
            chars = []
            for cpath, cprops in children(spath, GATT_CHARACTERISTIC, "Service"):
                descs = [{"path": dpath, "uuid": dprops["UUID"], "flags": dprops.get("Flags", [])}
                         for dpath, dprops in children(cpath, GATT_DESCRIPTOR, "Characteristic")]
                chars.append({"path": cpath, "uuid": cprops["UUID"], "flags": cprops.get("Flags", []),
                              "mtu": cprops.get("MTU"), "descriptors": descs})
            services.append({"path": spath, "uuid": sprops["UUID"],
                             "primary": sprops.get("Primary", True), "characteristics": chars})
        return services

    # Calls --------------------------------------------------------------

    async def start_discovery(self, transport: str = "le") -> None:
        adapter = self.adapter_path()
        if not adapter:
            raise BlueZError("org.bluez.Error.NotReady", "no adapter")
        await self.call(adapter, ADAPTER, "SetDiscoveryFilter", "a{sv}",
                        [{"Transport": Variant("s", transport), "DuplicateData": Variant("b", True)}])
        await self.call(adapter, ADAPTER, "StartDiscovery")

    async def stop_discovery(self) -> None:
        adapter = self.adapter_path()
        if adapter:
            await self.call(adapter, ADAPTER, "StopDiscovery")

    async def connect_device(self, path: str) -> None:
        await self.call(path, DEVICE, "Connect")

    async def disconnect_device(self, path: str) -> None:
        await self.call(path, DEVICE, "Disconnect")

    async def pair(self, path: str) -> None:
        await self.call(path, DEVICE, "Pair")

    async def wait_for(self, path: str, iface: str, prop: str, value: Any, timeout: float) -> bool:
        if self.props(path, iface).get(prop) == value:
            return True
        loop = asyncio.get_running_loop()
        done = loop.create_future()

        def listener(p: str, i: str, changed: dict, _inv: list) -> None:
            if p == path and i == iface and changed.get(prop) == value and not done.done():
                done.set_result(True)

        self.listeners.append(listener)
        try:
            return await asyncio.wait_for(done, timeout)
        except asyncio.TimeoutError:
            return False
        finally:
            self.listeners.remove(listener)

    async def read_value(self, path: str, iface: str, offset: int = 0) -> bytes:
        (value,) = await self.call(path, iface, "ReadValue", "a{sv}",
                                   [{"offset": Variant("q", offset)} if offset else {}])
        return bytes(value)

    async def write_value(self, path: str, iface: str, value: bytes, write_type: str | None = None) -> None:
        options = {"type": Variant("s", write_type)} if write_type else {}
        await self.call(path, iface, "WriteValue", "aya{sv}", [bytes(value), options])

    async def start_notify(self, path: str) -> None:
        await self.call(path, GATT_CHARACTERISTIC, "StartNotify")

    async def stop_notify(self, path: str) -> None:
        await self.call(path, GATT_CHARACTERISTIC, "StopNotify")
