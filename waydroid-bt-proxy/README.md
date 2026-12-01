# waydroid-bt-proxy

Bluetooth for Android in Waydroid **next to** the host's, on one radio.

Without it, Android in Waydroid either has no Bluetooth or takes the host's
controller away (the host's headphones, keyboard and mouse disconnect while
Android has it). With it, the host keeps the controller and Android gets an
emulated one whose devices are the host's:

- Android's Bluetooth HAL gets one end of a socket pair (from
  `waydroid-bt-broker`, shared mode) instead of the real controller.
- `waydroid-bt-proxy` holds the other end: a [Bumble](https://github.com/google/bumble)
  controller on a virtual link. Every device the host's BlueZ knows is on
  that link as a Bumble device with its address, advertising what BlueZ last
  saw from it.
- When Android connects to one, the connection waits until BlueZ has
  connected the real device and resolved its services. The proxy then
  serves that GATT database; reads, writes, descriptors and notifications go
  through BlueZ's D-Bus API (`org.bluez`). Android scanning runs BlueZ
  discovery.
- Audio stays with the host: Waydroid's sound already plays through the
  host's audio server, so a headset connected on the host carries it.

Status: LE (scan, connect, GATT client) works against a mock BlueZ; pairing
pass-through, classic (SDP, RFCOMM, L2CAP) and LE peripheral roles are next.
Not yet tried on a device.

## Run

    waydroid-bt-proxy --fd N [--index I] [--bus ADDRESS] [--debug]

Started by `waydroid-bt-broker` for each Android Bluetooth session. Needs
Python 3.11+, Bumble and its dependencies (`python3-cryptography`,
`python3-pyee`), and `python3-dbus-fast`.

## Tests

No radio needed; a private `dbus-daemon` with a mock BlueZ:

    PYTHONPATH=/path/to/bumble python3 tests/test_le.py
    PYTHONPATH=/path/to/bumble python3 tests/test_broker.py /path/to/waydroid-bt-broker

## License

GPL-3.0-or-later (see COPYING). Bumble is Apache-2.0.
