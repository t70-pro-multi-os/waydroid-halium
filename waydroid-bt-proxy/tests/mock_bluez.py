# SPDX-License-Identifier: GPL-3.0-or-later
"""A small org.bluez for tests: one adapter and LE devices with a GATT
database, on whatever bus it is given. Enough of BlueZ's D-Bus API for
btproxy: ObjectManager, Adapter1 discovery, Device1 Connect/Disconnect/Pair,
GattService1/GattCharacteristic1/GattDescriptor1 read, write and notify.

Pairing: Pair() pairs at once, or fails with MockBlueZ.pair_errors[path], or
takes MockBlueZ.pair_delays[path] seconds. A characteristic with an
"encrypt-read" or "encrypt-write" flag answers "Not paired" until its device
is paired, the way BlueZ reports the real device's insufficient
authentication. MockBlueZ.errors[uuid] makes ReadValue and WriteValue of
that characteristic fail with the given (name, text)."""
from __future__ import annotations

import asyncio
from typing import Any

from dbus_fast import DBusError, Variant
from dbus_fast.service import PropertyAccess, ServiceInterface, dbus_property, method, signal


def _variants(props: dict[str, tuple[str, Any]]) -> dict[str, Variant]:
    return {k: Variant(sig, v) for k, (sig, v) in props.items()}


class Obj(ServiceInterface):
    """A BlueZ interface whose properties are a plain dict of (signature, value)."""

    def __init__(self, name: str, path: str, props: dict[str, tuple[str, Any]]):
        super().__init__(name)
        self.path = path
        self.p = props

    def set(self, **changes: tuple[str, Any]) -> None:
        self.p.update(changes)
        self.emit_properties_changed({k: v[1] for k, v in changes.items()})


class ObjectManager(ServiceInterface):
    def __init__(self, bluez: MockBlueZ):
        super().__init__("org.freedesktop.DBus.ObjectManager")
        self.bluez = bluez

    @method()
    def GetManagedObjects(self) -> "a{oa{sa{sv}}}":
        out: dict = {}
        for obj in self.bluez.objs:
            out.setdefault(obj.path, {})[obj.name] = _variants(obj.p)
        return out

    @signal()
    def InterfacesAdded(self, path: str, ifaces: dict) -> "oa{sa{sv}}":
        return [path, ifaces]

    @signal()
    def InterfacesRemoved(self, path: str, ifaces: list) -> "oas":
        return [path, ifaces]


def _dynamic(name: str, prop_sigs: dict[str, str], methods: dict) -> type:
    """A ServiceInterface class with the given properties (read from self.p)."""
    ns: dict[str, Any] = {}
    for prop, sig in prop_sigs.items():
        def getter(self, _prop=prop):
            return self.p[_prop][1]
        getter.__name__ = prop
        ns[prop] = dbus_property(access=PropertyAccess.READ, name=prop)(
            _annotate(getter, sig))
    ns.update(methods)
    return type(name, (Obj,), ns)


def _annotate(fn, sig: str):
    fn.__annotations__ = {"return": sig}
    return fn


class Adapter(Obj):
    def __init__(self, bluez: MockBlueZ, path: str, address: str):
        super().__init__("org.bluez.Adapter1", path,
                         {"Address": ("s", address), "Powered": ("b", True), "Discovering": ("b", False)})
        self.bluez = bluez

    @dbus_property(access=PropertyAccess.READ)
    def Address(self) -> "s":
        return self.p["Address"][1]

    @dbus_property(access=PropertyAccess.READ)
    def Powered(self) -> "b":
        return self.p["Powered"][1]

    @dbus_property(access=PropertyAccess.READ)
    def Discovering(self) -> "b":
        return self.p["Discovering"][1]

    @method()
    def SetDiscoveryFilter(self, _filter: "a{sv}"):
        self.bluez.calls.append(("SetDiscoveryFilter",))

    @method()
    def StartDiscovery(self):
        self.bluez.calls.append(("StartDiscovery",))
        self.set(Discovering=("b", True))

    @method()
    def StopDiscovery(self):
        self.bluez.calls.append(("StopDiscovery",))
        self.set(Discovering=("b", False))


class Device(Obj):
    def __init__(self, bluez: MockBlueZ, path: str, props: dict):
        super().__init__("org.bluez.Device1", path, props)
        self.bluez = bluez

    @dbus_property(access=PropertyAccess.READ)
    def Address(self) -> "s":
        return self.p["Address"][1]

    @dbus_property(access=PropertyAccess.READ)
    def AddressType(self) -> "s":
        return self.p["AddressType"][1]

    @dbus_property(access=PropertyAccess.READ)
    def Name(self) -> "s":
        return self.p["Name"][1]

    @dbus_property(access=PropertyAccess.READ)
    def Connected(self) -> "b":
        return self.p["Connected"][1]

    @dbus_property(access=PropertyAccess.READ)
    def ServicesResolved(self) -> "b":
        return self.p["ServicesResolved"][1]

    @dbus_property(access=PropertyAccess.READ)
    def Paired(self) -> "b":
        return self.p["Paired"][1]

    @dbus_property(access=PropertyAccess.READ)
    def UUIDs(self) -> "as":
        return self.p["UUIDs"][1]

    @dbus_property(access=PropertyAccess.READ)
    def ManufacturerData(self) -> "a{qv}":
        return self.p["ManufacturerData"][1]

    @dbus_property(access=PropertyAccess.READ)
    def RSSI(self) -> "n":
        return self.p["RSSI"][1]

    @method()
    async def Connect(self):
        self.bluez.calls.append(("Connect", self.path))
        self.set(Connected=("b", True))
        self.bluez.export_gatt(self.path)
        self.set(ServicesResolved=("b", True))

    @method()
    def Disconnect(self):
        self.bluez.calls.append(("Disconnect", self.path))
        self.set(ServicesResolved=("b", False), Connected=("b", False))

    @method()
    async def Pair(self):
        self.bluez.calls.append(("Pair", self.path))
        if self.p["Paired"][1]:
            raise DBusError("org.bluez.Error.AlreadyExists", "Already Exists")
        if self.path in self.bluez.pair_delays:
            await asyncio.sleep(self.bluez.pair_delays[self.path])
        if self.path in self.bluez.pair_errors:
            raise DBusError(*self.bluez.pair_errors[self.path])
        self.set(Paired=("b", True))


class Service(Obj):
    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> "s":
        return self.p["UUID"][1]

    @dbus_property(access=PropertyAccess.READ)
    def Primary(self) -> "b":
        return self.p["Primary"][1]

    @dbus_property(access=PropertyAccess.READ)
    def Device(self) -> "o":
        return self.p["Device"][1]

    @dbus_property(access=PropertyAccess.READ)
    def Handle(self) -> "q":
        return self.p["Handle"][1]


class Characteristic(Obj):
    def __init__(self, bluez: MockBlueZ, name: str, path: str, props: dict):
        super().__init__(name, path, props)
        self.bluez = bluez

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> "s":
        return self.p["UUID"][1]

    @dbus_property(access=PropertyAccess.READ)
    def Service(self) -> "o":
        return self.p["Service"][1]

    @dbus_property(access=PropertyAccess.READ)
    def Flags(self) -> "as":
        return self.p["Flags"][1]

    @dbus_property(access=PropertyAccess.READ)
    def Value(self) -> "ay":
        return self.p["Value"][1]

    @dbus_property(access=PropertyAccess.READ)
    def Handle(self) -> "q":
        return self.p["Handle"][1]

    def _refuse(self, flag: str) -> None:
        uuid = self.p["UUID"][1]
        if uuid in self.bluez.errors:
            raise DBusError(*self.bluez.errors[uuid])
        if flag in self.p["Flags"][1]:
            device = self.bluez.devices[self.path.rsplit("/", 2)[0]]
            if not device.p["Paired"][1]:
                raise DBusError("org.bluez.Error.NotPermitted", "Not paired")

    @method()
    def ReadValue(self, options: "a{sv}") -> "ay":
        self.bluez.calls.append(("ReadValue", self.path))
        self._refuse("encrypt-read")
        return self.p["Value"][1]

    @method()
    def WriteValue(self, value: "ay", options: "a{sv}"):
        kind = options["type"].value if "type" in options else None
        self.bluez.calls.append(("WriteValue", self.path, bytes(value), kind))
        self._refuse("encrypt-write")
        self.p["Value"] = ("ay", bytes(value))

    @method()
    def StartNotify(self):
        self.bluez.calls.append(("StartNotify", self.path))

    @method()
    def StopNotify(self):
        self.bluez.calls.append(("StopNotify", self.path))


class Descriptor(Obj):
    def __init__(self, bluez: MockBlueZ, path: str, props: dict):
        super().__init__("org.bluez.GattDescriptor1", path, props)
        self.bluez = bluez

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> "s":
        return self.p["UUID"][1]

    @dbus_property(access=PropertyAccess.READ)
    def Characteristic(self) -> "o":
        return self.p["Characteristic"][1]

    @dbus_property(access=PropertyAccess.READ)
    def Flags(self) -> "as":
        return self.p["Flags"][1]

    @method()
    def ReadValue(self, options: "a{sv}") -> "ay":
        self.bluez.calls.append(("ReadValue", self.path))
        return self.p["Value"][1]

    @method()
    def WriteValue(self, value: "ay", options: "a{sv}"):
        self.bluez.calls.append(("WriteValue", self.path, bytes(value), None))
        self.p["Value"] = ("ay", bytes(value))


class MockBlueZ:
    """devices: {address: {"name", "address_type", "manufacturer": {id: bytes},
    "gatt": [(service_uuid, [(char_uuid, [flags], value, [(desc_uuid, value)])])]}}"""

    def __init__(self, bus, adapter_address: str = "C0:FF:EE:00:00:01"):
        self.bus = bus
        self.objs: list[Obj] = []
        self.calls: list[tuple] = []
        self.om = ObjectManager(self)
        bus.export("/", self.om)
        self.adapter = Adapter(self, "/org/bluez/hci0", adapter_address)
        self._export(self.adapter)
        self.devices: dict[str, Device] = {}
        self.gatt: dict[str, list] = {}
        self.characteristics: dict[str, Characteristic] = {}
        self.pair_errors: dict[str, tuple[str, str]] = {}    # device path -> D-Bus error of Pair()
        self.pair_delays: dict[str, float] = {}              # device path -> seconds Pair() takes
        self.errors: dict[str, tuple[str, str]] = {}         # characteristic UUID -> D-Bus error

    def _export(self, obj: Obj) -> None:
        self.bus.export(obj.path, obj)
        self.objs.append(obj)

    def add_device(self, address: str, name: str, address_type: str = "random",
                   manufacturer: dict[int, bytes] | None = None, uuids: list[str] | None = None,
                   gatt: list | None = None) -> str:
        path = "/org/bluez/hci0/dev_" + address.replace(":", "_")
        props = {
            "Address": ("s", address), "AddressType": ("s", address_type), "Name": ("s", name),
            "Connected": ("b", False), "ServicesResolved": ("b", False), "Paired": ("b", False),
            "UUIDs": ("as", uuids or []), "RSSI": ("n", -60),
            "ManufacturerData": ("a{qv}", {k: Variant("ay", v) for k, v in (manufacturer or {}).items()}),
        }
        device = Device(self, path, props)
        self._export(device)
        self.devices[path] = device
        self.gatt[path] = gatt or []
        self.om.InterfacesAdded(path, {"org.bluez.Device1": _variants(props)})
        return path

    def export_gatt(self, device_path: str) -> None:
        if any(o.path.startswith(device_path + "/") for o in self.objs):
            return
        handle = 1
        for si, (suuid, chars) in enumerate(self.gatt[device_path]):
            spath = f"{device_path}/service{handle:04x}"
            service = Service("org.bluez.GattService1", spath,
                              {"UUID": ("s", suuid), "Primary": ("b", True), "Device": ("o", device_path),
                               "Handle": ("q", handle)})
            self._export(service)
            self.om.InterfacesAdded(spath, {"org.bluez.GattService1": _variants(service.p)})
            handle += 1
            for cuuid, flags, value, descs in chars:
                cpath = f"{spath}/char{handle:04x}"
                char = Characteristic(self, "org.bluez.GattCharacteristic1", cpath,
                                      {"UUID": ("s", cuuid), "Service": ("o", spath), "Flags": ("as", flags),
                                       "Value": ("ay", bytes(value)), "Handle": ("q", handle + 1)})
                self._export(char)
                self.characteristics[cuuid] = char
                self.om.InterfacesAdded(cpath, {"org.bluez.GattCharacteristic1": _variants(char.p)})
                handle += 2
                for duuid, dvalue in descs:
                    dpath = f"{cpath}/desc{handle:04x}"
                    desc = Descriptor(self, dpath, {"UUID": ("s", duuid), "Characteristic": ("o", cpath),
                                                    "Flags": ("as", ["read"]), "Value": ("ay", bytes(dvalue))})
                    self._export(desc)
                    self.om.InterfacesAdded(dpath, {"org.bluez.GattDescriptor1": _variants(desc.p)})
                    handle += 1

    def notify(self, char_uuid: str, value: bytes) -> None:
        self.characteristics[char_uuid].set(Value=("ay", bytes(value)))
