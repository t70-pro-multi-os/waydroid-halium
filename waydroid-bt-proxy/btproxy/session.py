# SPDX-License-Identifier: GPL-3.0-or-later
"""One Android Bluetooth session: Android's HAL on one end of a socket,
an emulated controller on the other, and the host's devices mirrored next
to it on a virtual link (le.Proxy)."""
from __future__ import annotations

import asyncio
import logging
import socket

from bumble import hci
from bumble.controller import Controller
from bumble.link import LocalLink
from bumble.transport.common import StreamPacketSink, StreamPacketSource

from .bluez import ADAPTER, DEVICE, BlueZ, BlueZError
from .le import Proxy, bumble_address, is_le

log = logging.getLogger(__name__)


class AndroidController(Controller):
    """The controller Android's stack drives. Scanning starts BlueZ
    discovery; a connection to a proxy waits until the real device is
    ready."""

    def __init__(self, session: Session, **kwargs) -> None:
        super().__init__(**kwargs)
        self.session = session

    def on_hci_le_set_scan_enable_command(self, command):
        result = super().on_hci_le_set_scan_enable_command(command)
        self.session.android_scanning(bool(command.le_scan_enable))
        return result

    def on_hci_le_set_extended_scan_enable_command(self, command):
        result = super().on_hci_le_set_extended_scan_enable_command(command)
        self.session.android_scanning(bool(command.enable))
        return result

    def on_advertising_pdu(self, pdu) -> None:
        pending = self.pending_le_connection
        if pending is not None and pending.peer_address == pdu.advertiser_address:
            proxy = self.session.proxy_for(pdu.advertiser_address)
            if proxy is not None and not proxy.ready:
                proxy.prepare()
                # report it if scanning, but do not connect yet
                self.pending_le_connection = None
                try:
                    super().on_advertising_pdu(pdu)
                finally:
                    self.pending_le_connection = pending
                return
        super().on_advertising_pdu(pdu)

    def fail_pending_connection(self, address: hci.Address) -> None:
        pending = self.pending_le_connection
        if pending is None or pending.peer_address != address:
            return
        self.pending_le_connection = None
        self.send_hci_packet(hci.HCI_LE_Connection_Complete_Event(
            status=hci.HCI_ErrorCode.CONNECTION_FAILED_TO_BE_ESTABLISHED_ERROR,
            connection_handle=0, role=hci.Role.CENTRAL,
            peer_address_type=address.address_type, peer_address=address,
            connection_interval=0, peripheral_latency=0, supervision_timeout=0,
            central_clock_accuracy=0))


class Session:
    def __init__(self, bluez: BlueZ, adapter: str | None = None, keys_file: str | None = None) -> None:
        self.bluez = bluez
        self.adapter = adapter
        # Where the proxies keep the keys of Android's bonds with them; none: until the session ends
        self.keys_file = keys_file
        self.link = LocalLink()
        self.proxies: dict[str, Proxy] = {}          # BlueZ device path -> proxy
        self.controller: AndroidController | None = None
        self.transport = None
        self.discovering = False
        self.closed = asyncio.Event()

    async def start(self, sock: socket.socket) -> None:
        adapter = self.adapter or self.bluez.adapter_path()
        self.adapter = adapter
        if adapter is None:
            raise BlueZError("org.bluez.Error.NotReady", "no adapter")
        address = self.bluez.props(adapter, ADAPTER).get("Address", "00:00:00:00:00:00")

        loop = asyncio.get_running_loop()
        session = self

        class Source(StreamPacketSource):
            def connection_lost(self, exc):
                log.info("Android closed its side")
                session.closed.set()

        self.transport, source = await loop.create_connection(Source, sock=sock)
        sink = StreamPacketSink(self.transport)
        self.controller = AndroidController(self, name="android", host_source=source, host_sink=sink,
                                            link=self.link,
                                            public_address=hci.Address(address, hci.Address.PUBLIC_DEVICE_ADDRESS))
        self.bluez.listeners.append(self._on_bluez)
        self.bluez.removed_listeners.append(self._on_bluez_removed)
        for path, props in self.bluez.devices().items():
            if props.get("Adapter", adapter) == adapter and is_le(props):
                await self._add(path, props)
        log.info("session for Android on %s: %d LE devices mirrored", address, len(self.proxies))

    async def close(self) -> None:
        if self._on_bluez in self.bluez.listeners:
            self.bluez.listeners.remove(self._on_bluez)
        if self._on_bluez_removed in self.bluez.removed_listeners:
            self.bluez.removed_listeners.remove(self._on_bluez_removed)
        for proxy in list(self.proxies.values()):
            await proxy.close()
        self.proxies.clear()
        if self.discovering:
            self.discovering = False
            try:
                await self.bluez.stop_discovery()
            except BlueZError:
                pass
        if self.transport:
            self.transport.close()

    def proxy_for(self, address: hci.Address) -> Proxy | None:
        for proxy in self.proxies.values():
            if proxy.address == address:
                return proxy
        return None

    def connection_failed(self, address: hci.Address) -> None:
        if self.controller:
            self.controller.fail_pending_connection(address)

    def android_scanning(self, enabled: bool) -> None:
        if enabled == self.discovering:
            return
        self.discovering = enabled
        asyncio.create_task(self._discovery(enabled))

    async def _discovery(self, enabled: bool) -> None:
        try:
            if enabled:
                await self.bluez.start_discovery("le")
            else:
                await self.bluez.stop_discovery()
        except BlueZError as error:
            log.warning("discovery %s: %s", "start" if enabled else "stop", error)

    async def _add(self, path: str, props: dict) -> None:
        if path in self.proxies or "Address" not in props:
            return
        proxy = Proxy(self, path, props)
        self.proxies[path] = proxy
        await proxy.start(props)

    def _on_bluez(self, path: str, iface: str, changed: dict, _invalidated: list) -> None:
        if iface == DEVICE and path not in self.proxies:
            props = self.bluez.props(path, DEVICE)
            if props.get("Adapter", self.adapter) == self.adapter and is_le(props) and "Address" in props:
                asyncio.create_task(self._add(path, props))
            return
        for proxy in self.proxies.values():
            if path == proxy.path or path.startswith(proxy.path + "/"):
                proxy.on_bluez_change(path, iface, changed)
                return

    def _on_bluez_removed(self, path: str, ifaces: list) -> None:
        proxy = self.proxies.get(path)
        if proxy is not None and DEVICE in ifaces:
            del self.proxies[path]
            asyncio.create_task(proxy.close())
