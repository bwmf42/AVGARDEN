"""Linux metadata and process gates driven by offline proc/ioctl/xattr fixtures."""
from contextlib import ExitStack
import errno
import fcntl
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src import replace_cn_cloud as cloud
from src import replace_cn_sample as sample


class ZfuseAccess(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.folder, self.work = root / "media", root / "work"
        self.folder.mkdir(mode=0o755)
        self.work.mkdir(mode=0o700)
        self.file = self.folder / "main.mp4"
        self.file.touch(mode=0o644)

    def check(self, *, mounts=None, attrs=None, ioctls=None):
        entries = (self.file, self.folder, self.work)
        mount_types = {self.file: "zfuse.zfsv3", self.folder: "zfuse.zfsv3", self.work: "btrfs"}
        mount_types.update(mounts or {})
        paths = {(p.stat().st_dev, p.stat().st_ino): p for p in entries}

        def entry(fd):
            info = os.fstat(fd)
            return paths[info.st_dev, info.st_ino]

        def proc(path, *_args, **_kwargs):
            if path == Path("/proc/self/mountinfo"):
                # Include distinct mounts even when the descriptor's device is the same.
                return "\n".join(f"{i} 7 0:1 / /m{i} rw - {mount_types[p]} fs rw" for i, p in enumerate(entries))
            self.assertEqual(path.parent, Path("/proc/self/fdinfo"))
            return f"flags:\t0\nmnt_id:\t{entries.index(entry(int(path.name)))}\n"

        def ioctl(fd, _request, flags, _mutate):
            value = (ioctls or {}).get(entry(fd), 0)
            if isinstance(value, OSError):
                raise value
            flags[0] = value

        with ExitStack() as stack:
            stack.enter_context(patch.object(Path, "read_text", proc))
            stack.enter_context(patch.object(os, "uname", return_value=SimpleNamespace(sysname="Linux")))
            stack.enter_context(patch.object(os, "listxattr", side_effect=lambda fd: (attrs or {}).get(entry(fd), ()),
                                             create=True))
            stack.enter_context(patch.object(fcntl, "ioctl", side_effect=ioctl))
            return cloud.check_access(self.file, self.work)

    def test_only_observed_zfuse_attributes_are_allowed(self):
        known = ("user.prjid", "user.labels", "user.nshare", "user.duration", "user.height", "user.width",
                 "user.ori", "user.transcode", "user.brtime", "user.crtime")
        self.assertEqual(self.check(attrs={self.file: known, self.folder: known}), cloud.access_identity(self.file))
        for attr in ("user.unknown", "system.posix_acl_access", "system.posix_acl_default", "security.selinux",
                     "trusted.example"):
            for entry in (self.file, self.folder):
                with self.subTest(attr=attr, entry=entry), self.assertRaisesRegex(cloud.Refused, "extended access"):
                    self.check(attrs={entry: ("user.prjid", attr)})
        with self.assertRaisesRegex(cloud.Refused, "extended access"):
            self.check(attrs={self.work: ("user.prjid",)})

    def test_flags_eio_exception_only_for_zfuse_regular_file(self):
        eio = OSError(errno.EIO, "fixture EIO")
        self.check(ioctls={self.file: eio})
        for kwargs in ({"ioctls": {self.folder: eio}},
                       {"ioctls": {self.file: eio}, "mounts": {self.file: "btrfs"}}):
            with self.assertRaises(OSError) as raised:
                self.check(**kwargs)
            self.assertEqual(raised.exception.errno, errno.EIO)
        with self.assertRaises(OSError) as raised:
            self.check(ioctls={self.file: OSError(errno.EPERM, "fixture EPERM")})
        self.assertEqual(raised.exception.errno, errno.EPERM)
        for bit in (0x10, 0x20):
            for path in (self.file, self.folder, self.work):
                with self.subTest(bit=bit, path=path), self.assertRaisesRegex(cloud.Refused, "immutable or append-only"):
                    self.check(ioctls={path: bit})

    def test_existing_tmpfs_enotty_exception_and_mode_gate(self):
        enotty = OSError(errno.ENOTTY, "fixture ENOTTY")
        self.check(mounts={self.file: "tmpfs", self.work: "tmpfs"}, ioctls={self.file: enotty, self.work: enotty})
        with self.assertRaisesRegex(cloud.Refused, "filesystem flags unavailable"):
            self.check(ioctls={self.file: enotty})
        self.file.chmod(0o764)
        with self.assertRaisesRegex(cloud.Refused, "owner, mode or link count"):
            self.check()
        self.file.chmod(0o644)
        os.link(self.file, self.folder / "hardlink.mp4")
        with self.assertRaisesRegex(cloud.Refused, "owner, mode or link count"):
            self.check()


class RoleIdentity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.handoff = Path(tmp.name) / "handoff"
        self.socket = Path(tmp.name) / "bridge.sock"
        self.status = dict(NoNewPrivs="1", CapPrm="0", CapEff="0", CapBnd="0", CapAmb="0")

    def install_identity(self):
        sample.install_identity(self.handoff)

    def check(self, role, uid, gid, groups, *, status=None, handoff_gid=61232, ipc_gid="61233"):
        if status is None:
            status = self.status
        with patch.object(os, "geteuid", return_value=uid), patch.object(os, "getegid", return_value=gid), \
                patch.object(os, "getgroups", return_value=groups), \
                patch.dict(os.environ, {"REPLACE_CN_IPC_GID": ipc_gid}), \
                patch.object(Path, "read_text", return_value="\n".join(f"{k}: {v}" for k, v in status.items())), \
                patch.object(cloud, "access_identity", return_value=[61231, handoff_gid, 0o750]), \
                patch.object(sample, "SOCKET", self.socket):
            role()

    def test_role_identities_reject_root_fetch_and_capable_installer(self):
        self.check(sample.fetch_identity, 61231, 61232, (61232, 61233))
        self.check(self.install_identity, 0, 0, (0, 61232))
        for role, uid, gid in ((sample.fetch_identity, 0, 61232), (sample.fetch_identity, 61231, 0),
                               (self.install_identity, 61231, 0), (self.install_identity, 0, 61232)):
            with self.subTest(role=role, uid=uid, gid=gid), self.assertRaises(cloud.Refused):
                self.check(role, uid, gid, (61232,))
        for key in self.status:
            with self.subTest(key=key), self.assertRaises(cloud.Refused):
                value = "0" if key == "NoNewPrivs" else "1"
                self.check(self.install_identity, 0, 0, (61232,), status=dict(self.status, **{key: value}))
        self.socket.touch()
        with self.assertRaisesRegex(cloud.Refused, "Peach socket"):
            self.check(self.install_identity, 0, 0, (61232,))

    def test_fetch_rejects_root_and_unknown_supplementary_groups(self):
        self.check(sample.fetch_identity, 61231, 61232, (61233,))
        for denied in (0, 61234):
            with self.subTest(denied=denied), self.assertRaisesRegex(cloud.Refused, "fetch supplementary groups"):
                self.check(sample.fetch_identity, 61231, 61232, (61232, 61233, denied))
        for configured in ("", "0", "-1", "1.5", "ipc"):
            with self.subTest(configured=configured), self.assertRaisesRegex(cloud.Refused, "positive integer"):
                self.check(sample.fetch_identity, 61231, 61232, (61232,), ipc_gid=configured)

    def test_installer_requires_only_its_non_root_handoff_group(self):
        self.check(self.install_identity, 0, 0, (61232,))
        for handoff_gid, groups in ((0, (0,)), (61232, (0,)), (61232, (0, 61232, 61233))):
            with self.subTest(handoff_gid=handoff_gid, groups=groups), \
                    self.assertRaisesRegex(cloud.Refused, "installer supplementary groups"):
                self.check(self.install_identity, 0, 0, groups, handoff_gid=handoff_gid)
