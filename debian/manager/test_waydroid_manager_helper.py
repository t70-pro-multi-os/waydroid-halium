#!/usr/bin/python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for waydroid-manager-helper with a fake waydroid, cfg and home.

Run: python3 debian/manager/test_waydroid_manager_helper.py
(no root needed: chown to the caller's own uid)."""
import configparser
import importlib.machinery
import importlib.util
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
HELPER = os.path.join(HERE, "waydroid-manager-helper")

FAKE_WAYDROID = """#!/bin/sh
echo "$@" >> "$FAKE_LOG"
case "$1" in
  status) printf 'Session:\\tRUNNING\\nContainer:\\t%s\\n' "${FAKE_CONTAINER:-RUNNING}" ;;
  shell) shift; [ "$1" = "--" ] && shift; echo "android: $*" ;;
  upgrade) echo "upgraded $*" ;;
  container) echo "container $2"; [ "$2" = stop ] && echo STOPPED > "$FAKE_STATE" ;;
esac
"""


class HelperTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.work = os.path.join(t, "work")
        os.makedirs(os.path.join(self.work, "lxc/waydroid"))
        self.cfg = os.path.join(self.work, "waydroid.cfg")
        with open(self.cfg, "w") as f:
            f.write("[waydroid]\narch = arm64\nvendor_type = HALIUM_16\nsystem_ota = file:///x/GAPPS.json\n\n"
                    "[properties]\npersist.waydroid.multi_windows = true\n")
        os.chmod(self.cfg, 0o644)
        with open(os.path.join(self.work, "waydroid.log"), "w") as f:
            f.write("log line\n")
        self.log = os.path.join(t, "calls")
        self.state = os.path.join(t, "state")
        self.fake = os.path.join(t, "waydroid")
        with open(self.fake, "w") as f:
            f.write(FAKE_WAYDROID)
        os.chmod(self.fake, 0o755)
        self.bt = os.path.join(t, "waydroid-bluetooth")
        with open(self.bt, "w") as f:
            f.write('#!/bin/sh\necho "bt $1" >> "$FAKE_LOG"\n')
        os.chmod(self.bt, 0o755)
        self.home = os.path.join(t, "home")
        self.data = os.path.join(self.home, ".local/share/waydroid/data")
        os.makedirs(os.path.join(self.data, "media/0/Download"))
        with open(os.path.join(self.data, "media/0/Download/f"), "w") as f:
            f.write("x")
        os.makedirs(os.path.join(self.home, ".local/share/applications"))
        for n in ("waydroid.com.a.desktop", "waydroid.com.b.desktop", "other.desktop"):
            open(os.path.join(self.home, ".local/share/applications", n), "w").close()
        self.mountinfo = os.path.join(t, "mountinfo")
        with open(self.mountinfo, "w") as f:
            f.write("22 1 0:20 / / rw - ext4 /dev/root rw\n")

    def tearDown(self):
        self.tmp.cleanup()

    def helper(self, *argv, container="RUNNING", uid=True, extra_env=None, pkexec_uid=None):
        env = dict(os.environ,
                   WAYDROID_MANAGER_WORK=self.work,
                   WAYDROID_MANAGER_WAYDROID=self.fake,
                   WAYDROID_MANAGER_BLUETOOTH=self.bt,
                   WAYDROID_MANAGER_MOUNTINFO=self.mountinfo,
                   FAKE_LOG=self.log, FAKE_STATE=self.state, FAKE_CONTAINER=container,
                   HOME=self.home)
        if uid:
            env["PKEXEC_UID"] = str(os.getuid() if pkexec_uid is None else pkexec_uid)
        env.update(extra_env or {})
        # caller() reads the home from passwd: point the helper at ours.
        code = ("import pwd, runpy, sys\n"
                "real = pwd.getpwuid\n"
                "class U: pass\n"
                "def fake(uid):\n"
                "    r = real(uid); u = U()\n"
                "    u.pw_uid, u.pw_gid, u.pw_name, u.pw_dir = r.pw_uid, r.pw_gid, r.pw_name, {home!r}\n"
                "    return u\n"
                "pwd.getpwuid = fake\n"
                "sys.argv = [{helper!r}] + sys.argv[1:]\n"
                "runpy.run_path({helper!r}, run_name='__main__')\n").format(home=self.home, helper=HELPER)
        p = subprocess.run([sys.executable, "-c", code] + list(argv), env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        return p.returncode, p.stdout.decode(), p.stderr.decode()

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return f.read().splitlines()

    def cfg_get(self, key):
        c = configparser.ConfigParser()
        c.optionxform = str
        c.read(self.cfg)
        return c.get("waydroid", key, fallback=None), c

    # set-cfg
    def test_set_cfg_writes_key_and_keeps_the_rest(self):
        code, out, err = self.helper("set-cfg", "usb_host", "False")
        self.assertEqual(code, 0, err)
        value, c = self.cfg_get("usb_host")
        self.assertEqual(value, "False")
        self.assertEqual(c.get("waydroid", "vendor_type"), "HALIUM_16")
        self.assertEqual(c.get("properties", "persist.waydroid.multi_windows"), "true")
        self.assertEqual(stat.S_IMODE(os.stat(self.cfg).st_mode), 0o644)
        self.assertEqual(self.calls(), [], "set-cfg must not run waydroid")

    def test_set_cfg_refuses_other_keys_and_values(self):
        for argv in (("set-cfg", "vendor_type", "MAINLINE"), ("set-cfg", "usb_host", "yes"),
                     ("set-cfg", "images_path", "True"), ("set-cfg", "usb_host")):
            code, out, err = self.helper(*argv)
            self.assertEqual(code, 2, argv)
        self.assertIsNone(self.cfg_get("images_path")[0])

    # Android commands
    def test_nav_mode_and_density_go_through_waydroid_shell(self):
        self.assertEqual(self.helper("nav-mode", "threebutton")[0], 0)
        self.assertEqual(self.helper("density", "280")[0], 0)
        self.assertEqual(self.helper("density", "reset")[0], 0)
        shell = [c for c in self.calls() if c.startswith("shell")]
        self.assertEqual(shell, [
            "shell -- cmd overlay enable-exclusive --category com.android.internal.systemui.navbar.threebutton",
            "shell -- cmd window density 280",
            "shell -- cmd window density reset"])

    def test_android_commands_refuse_bad_input(self):
        for argv in (("nav-mode", "twobutton"), ("density", "90"), ("density", "999"),
                     ("density", "280; reboot"), ("clear-app", "com.x;rm"), ("clear-app", "../x"),
                     ("bluetooth", "maybe"), ("frobnicate",)):
            self.assertEqual(self.helper(*argv)[0], 2, argv)
        self.assertEqual([c for c in self.calls() if c.startswith("shell")], [])

    def test_android_commands_need_android_running(self):
        code, out, err = self.helper("density", "280", container="STOPPED")
        self.assertEqual(code, 3)
        self.assertEqual([c for c in self.calls() if c.startswith("shell")], [])

    def test_clear_app(self):
        self.assertEqual(self.helper("clear-app", "com.google.android.youtube")[0], 0)
        self.assertIn("shell -- pm clear --user 0 com.google.android.youtube", self.calls())

    def test_bluetooth_apply_upgrade(self):
        self.assertEqual(self.helper("bluetooth", "off")[0], 0)
        self.assertEqual(self.helper("apply")[0], 0)
        self.assertEqual(self.helper("upgrade")[0], 0)
        c = self.calls()
        self.assertIn("bt off", c)
        self.assertIn("upgrade -o", c)
        self.assertIn("upgrade", c)

    # reset
    def test_reset_removes_data_and_launchers_only(self):
        code, out, err = self.helper("reset", container="STOPPED")
        self.assertEqual(code, 0, err)
        self.assertFalse(os.path.exists(self.data))
        apps = sorted(os.listdir(os.path.join(self.home, ".local/share/applications")))
        self.assertEqual(apps, ["other.desktop"])
        self.assertIn("container stop", self.calls())

    def test_reset_refuses_while_something_is_mounted_below_data(self):
        with open(self.mountinfo, "a") as f:
            f.write("40 22 0:50 / {}/media/0/Download rw - fuse.bindfs /home/x/Downloads rw\n".format(
                self.data.replace(" ", "\\040")))
        code, out, err = self.helper("reset", container="STOPPED")
        self.assertEqual(code, 3)
        self.assertTrue(os.path.exists(os.path.join(self.data, "media/0/Download/f")))

    def test_reset_refuses_while_android_runs(self):
        code, out, err = self.helper("reset", container="RUNNING")
        self.assertEqual(code, 3)
        self.assertTrue(os.path.isdir(self.data))

    def test_reset_refuses_a_linked_data_folder(self):
        real = os.path.join(self.tmp.name, "elsewhere")
        os.rename(self.data, real)
        os.symlink(real, self.data)
        code, out, err = self.helper("reset", container="STOPPED")
        self.assertEqual(code, 3)
        self.assertTrue(os.path.isdir(real))

    def test_reset_and_export_need_pkexec_uid(self):
        self.assertEqual(self.helper("reset", container="STOPPED", uid=False)[0], 2)
        self.assertTrue(os.path.isdir(self.data))
        self.assertEqual(self.helper("export-logs", uid=False)[0], 2)

    # export-logs
    def test_export_logs(self):
        code, out, err = self.helper("export-logs")
        self.assertEqual(code, 0, err)
        path = out.strip().splitlines()[-1]
        self.assertTrue(path.startswith(os.path.join(self.home, "Documents", "waydroid-log-")))
        with tarfile.open(path) as tar:
            names = tar.getnames()
        for n in ("status.txt", "waydroid.log", "waydroid.cfg", "logcat.txt"):
            self.assertIn(n, names)
        self.assertEqual(os.stat(path).st_uid, os.getuid())


    # export-logs: never through a symlink, never as root in the home
    def outside(self):
        d = os.path.join(self.tmp.name, "outside")
        os.makedirs(d, exist_ok=True)
        return d

    def test_export_refuses_a_symlinked_documents(self):
        out = self.outside()
        os.symlink(out, os.path.join(self.home, "Documents"))
        code, o, err = self.helper("export-logs")
        self.assertEqual(code, 3, err)
        self.assertEqual(os.listdir(out), [])

    def test_export_refuses_a_symlink_at_the_target_name(self):
        out = self.outside()
        target = os.path.join(out, "victim")
        with open(target, "w") as f:
            f.write("keep")
        docs = os.path.join(self.home, "Documents")
        os.makedirs(docs)
        os.symlink(target, os.path.join(docs, "waydroid-log-20260101-000000.tar.gz"))
        code, o, err = self.helper("export-logs", extra_env={"WAYDROID_MANAGER_STAMP": "20260101-000000"})
        self.assertEqual(code, 3, err)
        with open(target) as f:
            self.assertEqual(f.read(), "keep")
        # a dangling link is refused too (O_EXCL|O_NOFOLLOW), nothing created at its target
        os.unlink(os.path.join(docs, "waydroid-log-20260101-000000.tar.gz"))
        os.symlink(os.path.join(out, "new"), os.path.join(docs, "waydroid-log-20260101-000000.tar.gz"))
        code, o, err = self.helper("export-logs", extra_env={"WAYDROID_MANAGER_STAMP": "20260101-000000"})
        self.assertEqual(code, 3, err)
        self.assertFalse(os.path.exists(os.path.join(out, "new")))

    def test_export_refuses_someone_elses_documents(self):
        os.makedirs(os.path.join(self.home, "Documents"))
        other = 65534 if os.getuid() != 65534 else 65533
        code, o, err = self.helper("export-logs", pkexec_uid=other)
        self.assertEqual(code, 3, err)
        self.assertEqual(os.listdir(os.path.join(self.home, "Documents")), [])

    def test_export_makes_documents_when_missing(self):
        code, o, err = self.helper("export-logs", extra_env={"WAYDROID_MANAGER_STAMP": "20260101-000001"})
        self.assertEqual(code, 0, err)
        path = os.path.join(self.home, "Documents", "waydroid-log-20260101-000001.tar.gz")
        self.assertTrue(os.path.isfile(path) and not os.path.islink(path))
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o644)

    # reset: no symlinked parent, launchers removed without following links
    def test_reset_refuses_a_data_folder_behind_a_linked_parent(self):
        wd = os.path.join(self.home, ".local/share/waydroid")
        real = os.path.join(self.tmp.name, "elsewhere-waydroid")
        os.rename(wd, real)
        os.symlink(real, wd)
        code, o, err = self.helper("reset", container="STOPPED")
        self.assertEqual(code, 3, err)
        self.assertTrue(os.path.isfile(os.path.join(real, "data/media/0/Download/f")))

    def test_reset_does_not_follow_a_linked_applications_folder(self):
        apps = os.path.join(self.home, ".local/share/applications")
        out = self.outside()
        for n in os.listdir(apps):
            os.rename(os.path.join(apps, n), os.path.join(out, n))
        os.rmdir(apps)
        os.symlink(out, apps)
        code, o, err = self.helper("reset", container="STOPPED")
        self.assertEqual(code, 0, err)
        self.assertFalse(os.path.exists(self.data))
        self.assertEqual(sorted(os.listdir(out)), ["other.desktop", "waydroid.com.a.desktop", "waydroid.com.b.desktop"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
