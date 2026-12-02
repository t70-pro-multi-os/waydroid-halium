# waydroid-halium

Each directory is one Debian source package (or packaging) with its own
`debian/` and its own history (`git log -- <directory>`); build one inside
its directory. Upstream changes come in with
`git subtree pull --prefix=<directory> <upstream> <branch>`.

| Directory | What |
|---|---|
| `waydroid-bt-proxy/` | Bluetooth for Android in Waydroid next to the host's |
