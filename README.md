# waydroid-halium

Each directory is one Debian source package (or packaging) with its own
`debian/` and its own history (`git log -- <directory>`); build one inside
its directory. Upstream changes come in with
`git subtree pull --prefix=<directory> <upstream> <branch>`.

| Directory | From |
|---|---|
| `waydroid-bt-proxy/` | t70-pro-multi-os/waydroid-bt-proxy (archived) |
| `waydroid-packaging/` | t70-pro-multi-os/waydroid-packaging (archived) |
| `waydroid-sensors/` | t70-pro-multi-os/waydroid-sensors (archived) |
