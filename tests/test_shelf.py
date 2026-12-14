import json
import os
import subprocess
import sys
import unittest
import uuid
from pathlib import Path

from tests.test_awake import Machine

from commands import shelf
from commands.probes import run_tool
from commands.toolchain import repaired

RIGHT = {"getent": "vadgr-artifacts:x:998:998::/var/lib/vadgr-artifacts:/bin/sh\n", "%u": "0 755\n1000 755\n", "%a %n": "750 /home/host\n700 /home/host/vadgr\n",
         "prefs": json.dumps({"RunSSH": True, "Config": {"UserProfile": {"LoginName": "somebody"}}})}


HOMES = (Path("/home/host"), Path("/home/host/vadgr"))


class NeedTests(unittest.TestCase):
    def needs(self, platform="linux", **changed):
        return shelf.needs(Machine(**{**RIGHT, **changed}), platform, HOMES, 1000)

    def test_only_a_linux_host_has_one(self):
        for platform in ("windows", "wsl", "macos"):
            self.assertEqual(self.needs(platform, getent=None, **{"%u": None}, prefs=None), [])
        self.assertEqual(self.needs(), [])

    def test_each_part_is_put_right_by_its_own_command(self):
        home = "/var/lib/vadgr-artifacts"
        folders = [["sudo", "-n", "install", "-d", "-o", "root", "-g", "root", "-m", "0755", home],
                   ["sudo", "-n", "install", "-d", "-o", "1000", "-m", "0755", f"{home}/artifacts"]]
        for changed, commands in (
                ({"getent": None}, [["sudo", "-n", "useradd", "--system", "--no-create-home", "--home-dir", home, "--shell", "/bin/sh", "vadgr-artifacts"]]),
                ({"getent": RIGHT["getent"].replace("/bin/sh", "/usr/sbin/nologin")},
                 [["sudo", "-n", "usermod", "--home", home, "--shell", "/bin/sh", "vadgr-artifacts"]]),
                ({"%u": None}, folders), ({"%u": "0 755\n0 755\n"}, folders), ({"%u": "1000 755\n1000 755\n"}, folders),
                ({"%u": "0 755\n1000 775\n"}, folders),
                ({"prefs": json.dumps({"RunSSH": False})}, [["sudo", "-n", "tailscale", "set", "--ssh"]]),
                ({"prefs": None}, [["sudo", "-n", "tailscale", "set", "--ssh"]]), ({"prefs": "[]"}, [["sudo", "-n", "tailscale", "set", "--ssh"]])):
            with self.subTest(changed=changed):
                found = self.needs(**changed)
                self.assertEqual([(m.commands, m.elevated, m.by_hand) for m in found], [(commands, True, False)])

    def test_others_read_no_home_of_this_host(self):
        for shown in (None, "750 /home/host\n", "755 /home/host\n700 /home/host/vadgr\n"):
            found = self.needs(**{"%a %n": shown})
            self.assertEqual([(m.commands, m.elevated) for m in found], [([["chmod", "o-rwx", *map(str, HOMES)]], False)])

    def test_nothing_of_the_login_is_said(self):
        found = self.needs(prefs=json.dumps({"RunSSH": False, "Config": {"UserProfile": {"LoginName": "somebody"}}}))
        self.assertNotIn("somebody", found[0].why)


@unittest.skipUnless(sys.platform == "linux" and os.environ.get("GITHUB_ACTIONS"), "it makes an account, on a machine that ends with the test")
class RealAccountTests(unittest.TestCase):
    def test_the_account_reads_an_archive_and_nothing_else(self):
        def but_the_network(run=run_tool):
            return [m for m in shelf.needs(run, "linux", (Path.home(),)) if "Tailscale" not in m.why]

        self.assertEqual(repaired(but_the_network, run_tool, lambda: True, None), [])
        name = uuid.uuid4().hex
        folder = shelf.HOME / "artifacts" / name
        before = os.umask(0o077)
        try:
            folder.mkdir()
            (folder / "one.tar.gz").write_text("archive")
            shelf.show(folder / "one.tar.gz")
            secret = Path.home() / f".{name}"
            secret.write_text("secret")
        finally:
            os.umask(before)

        def there(*args):
            return subprocess.run(["sudo", "-n", "-u", shelf.ACCOUNT, *args], cwd="/", capture_output=True, text=True)

        self.assertEqual(there("cat", str(folder / "one.tar.gz")).stdout, "archive")
        for args in (("touch", str(folder / "two")), ("touch", str(folder / "one.tar.gz")), ("touch", str(shelf.HOME / "x")), ("cat", str(secret))):
            self.assertNotEqual(there(*args).returncode, 0, args)
        secret.unlink()
