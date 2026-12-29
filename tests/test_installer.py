"""Run: python3 tests/test_installer.py (subprocess is fully mocked: nothing touches the system)."""
import errno
import io
import json
import os
import subprocess
import sys
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.dont_write_bytecode = True
from configs.installer import Installer


def disk(**overrides):
    return {"path": "/dev/sda", "type": "disk", "size": 500 * 1024**3, "fstype": None, "label": None, "uuid": None, "mountpoints": [None], **overrides}


def run(fail=lambda cmd: False, confirm="ERASE /dev/sda", device=None, typed="sda", secure_boot=False, busy=False, later=None, extra=()):
    calls = []
    device = device or disk()

    def fake_run(cmd, *args, check=False, **kwargs):
        calls.append(cmd if isinstance(cmd, str) else " ".join(cmd))
        code = 1 if fail(calls[-1]) else 0
        if code and check:
            raise subprocess.CalledProcessError(code, cmd)
        out = ""
        if calls[-1].startswith("lsblk -J"):
            seen = sum(c.startswith("lsblk -J") for c in calls)
            out = json.dumps({"blockdevices": [later if later and seen > 1 else device]})
        return subprocess.CompletedProcess(cmd, code, stdout=out)

    def mirror(name):
        def install(**kwargs):
            if fail(name):
                sys.exit(1337)
        return mock.Mock(nalca_install=install)

    modules = {"mirrors.blackarch.strap": mirror("blackarch"), "mirrors.cachyos.mirrors": mirror("cachyos")}
    modules["mirrors"] = mock.Mock()
    modules["mirrors.blackarch"] = mock.Mock(strap=modules["mirrors.blackarch.strap"])
    modules["mirrors.cachyos"] = mock.Mock(mirrors=modules["mirrors.cachyos.mirrors"])
    modules["mirrors"].blackarch = modules["mirrors.blackarch"]
    modules["mirrors"].cachyos = modules["mirrors.cachyos"]
    answers = iter(["1", "3", "1", typed, confirm, *extra])
    real_open = open
    real_os_open, real_os_close = os.open, os.close

    def fake_os_open(path, *args, **kwargs):
        if str(path).startswith("/dev/sd"):
            if busy:
                raise OSError(errno.EBUSY, "busy")
            return -100
        return real_os_open(path, *args, **kwargs)

    def fake_open(path, *args, **kwargs):
        if str(path).startswith("/sys/"):
            return io.BytesIO(b"\x06\0\0\0" + bytes([secure_boot]))
        if str(path).startswith(("/etc/", "/mnt/", "/proc/")):
            return io.StringIO()
        return real_open(path, *args, **kwargs)

    with mock.patch("subprocess.run", fake_run), mock.patch.dict(sys.modules, modules), \
            mock.patch("builtins.input", lambda *a: next(answers)), mock.patch("builtins.open", fake_open), \
            mock.patch("os.geteuid", return_value=0), mock.patch("os.path.isdir", return_value=True), \
            mock.patch("os.remove"), mock.patch("os.open", fake_os_open), \
            mock.patch("os.close", lambda fd: None if fd == -100 else real_os_close(fd)), mock.patch("os.path.isfile", return_value=True), \
            mock.patch("os.path.getsize", return_value=1), \
            mock.patch("os.path.realpath", lambda p: "/dev/sda" if "by-id" in p else p):
        installer = Installer("yukitest", "pa'ss")
        try:
            installer.run()
            code = None
        except StopIteration:  # asked for another disk: the typed one was rejected
            code = "rejected"
        except SystemExit as e:
            code = e.code
    return installer, calls, code


def destructive(calls):
    return [c for c in calls if c.startswith(("parted", "mkfs"))]


for broken in ("-Sp", "-Sy"):  # unresolvable package, no network
    _, calls, code = run(lambda c: c.startswith("pacman") and broken in c.split())
    assert code and not destructive(calls), (broken, calls)

_, calls, code = run(confirm="yes")
assert code and not destructive(calls)

_, calls, code = run(secure_boot=True)
assert code and not destructive(calls)

# partition, too small, mounted, live medium and open LUKS are all rejected
for bad in (disk(type="part"), disk(size=8 * 1024**3), disk(children=[disk(type="part", mountpoints=["/data"])]),
            disk(fstype="iso9660"), disk(children=[disk(type="part", children=[disk(type="crypt")])]),
            disk(fstype="zfs_member")):
    # "rejected" means it asked again: the confirmation text is consumed as a second disk name
    _, calls, code = run(device=bad, confirm="sda")
    assert code == "rejected" and not destructive(calls), (bad, code)

_, calls, code = run(busy=True, confirm="sda")
assert code == "rejected" and not destructive(calls)

# disk changed between choosing and confirming
_, calls, code = run(later=disk(children=[disk(type="part", mountpoints=["/data"])]))
assert code and not destructive(calls)

_, calls, code = run(lambda c: "archlinux-keyring" in c)
assert code and not destructive(calls)

# pacstrap is retried after a failure
failures = iter([True])
_, calls, code = run(lambda c: c.startswith("pacstrap") and next(failures, False), extra=[""])
assert code is None and sum(c.startswith("pacstrap") for c in calls) == 2

# an alias is resolved before confirming and partitioning
_, calls, code = run(typed="/dev/disk/by-id/ata-x")
assert code is None and any(c.startswith("parted -s /dev/sda ") for c in calls)
assert any("--removable" in c for c in calls)

installer, calls, code = run(lambda c: c in ("blackarch", "cachyos") or ".pkg.tar.zst" in c or c.endswith(" yay"))
assert code is None and destructive(calls)
assert any(c.startswith("pacstrap") and {"linux", "grub"} <= set(c.split()) for c in calls)
assert any("grub-install" in c for c in calls)
assert installer.failed == ["BlackArch", "CachyOS", "yay", "PortProton"], installer.failed
assert not any("pa'ss" in c for c in calls)
# real lines of LC_ALL=C pacman -Si / -Sii cachyos-v3-mirrorlist
from mirrors.cachyos.mirrors import get_official_hash

SI = b"Build Date      : Sat Apr 11 18:17:00 2026\nValidated By    : SHA-256 Sum  Signature\n"
HASH = "bce9178b60daf6cae1892cc8bd21603443a92352f3d5bc231465e157dc269207"
SII = SI + f"MD5 Sum         : None\nSHA-256 Sum     : {HASH}\nSignatures      : F3B607488DB35A47\n".encode()
for output, expected in ((SI, None), (SII, HASH)):
    with mock.patch("subprocess.check_output", return_value=output):
        assert get_official_hash("cachyos-v3-mirrorlist") == expected
print("OK")
