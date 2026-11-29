"""Offline single-sample acceptance. All media, authorizations and provider calls are synthetic."""
from contextlib import ExitStack
from dataclasses import asdict, replace
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import main_video
import replace_cn_job as scheduler
from src import replace_cn_sample as sample
from src import replace_cn_cloud as cloud
from test_replace_cn_cloud import CODE, HASH, MAGNET, Offline115

KEY = "af" * 16
PROC_STATUS = "NoNewPrivs:\t1\n" + "".join(f"Cap{k}:\t0000\n" for k in ("Prm", "Eff", "Bnd", "Amb"))


def layout_for(root):
    return sample.FetchLayout(root / "media", root / "work", root / "state", root / "guard", root / "approval")


def installer_layout_for(root):
    return sample.InstallLayout(root / "media", root / "work", root / "installer-work",
                                root / "installer-state", root / "approval")


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


class Sample115(Offline115):
    def item(self):
        item = super().item()
        if (self.root / "use-sha1").exists():
            return replace(item, sha256="", sha1=hashlib.sha1((self.root / item.file_id).read_bytes()).hexdigest())
        return item


def fixture_cli(root, args):
    layout = layout_for(root)
    installer = installer_layout_for(root)
    target = layout.library / CODE
    service = Sample115(root / "service")
    service.lose_ack = (service.root / "lost").exists()
    service.short = (service.root / "short").exists()
    original_approval = sample.approval
    original_save = sample.SampleTransaction.save
    original_read = Path.read_text
    original_replace = os.replace
    original_fstat = os.fstat
    fetch_uid, fetch_gid = os.geteuid() or 61231, os.getegid() or 61232
    ipc_gid = 61233

    def mock_proc(path, *args, **kwargs):
        if str(path) == "/proc/self/status":
            return PROC_STATUS
        if str(path) == "/proc/self/mountinfo":
            return "20 1 0:1 / /data rw - zfuse.zfsv3 zfuse rw\n21 1 0:2 / /work rw - btrfs disk rw\n"
        if str(path.parent) == "/proc/self/fdinfo":
            return f"mnt_id:\t{20 if media_fd(int(path.name)) else 21}\n"
        return original_read(path, *args, **kwargs)

    def media_fd(fd):
        ino = os.fstat(fd).st_ino
        return ino in (target.stat().st_ino, (target / (CODE + ".mp4")).stat().st_ino)

    def ioctl(fd, request, flags, mutate):
        if media_fd(fd) and stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "fixture zfuse flags")
        return 0

    def cross_mount(source, dest):
        if Path(dest).parent == target and Path(source).parent == installer.work / KEY:
            raise OSError(errno.EXDEV, "fixture mount boundary")
        return original_replace(source, dest)

    def identity_gate(check, user, group, *params):
        with patch.object(os, "geteuid", return_value=user), patch.object(os, "getegid", return_value=group):
            check(*params)

    if os.geteuid() == 0:
        # When the test runner itself is root, the handoff descriptors simulate
        # a separate fetch owner and group without changing ownership on the host.
        fetch_inodes = {p.stat().st_ino for p in (layout.work / KEY, layout.work / KEY / "handoff.json",
                                                layout.work / KEY / "incoming.mp4") if p.exists()}
        original_access = cloud.access_identity

        def fstat(fd):
            info = original_fstat(fd)
            if info.st_ino in fetch_inodes:
                return SimpleNamespace(st_uid=fetch_uid, st_gid=fetch_gid, **{
                    k: getattr(info, k) for k in ("st_mode", "st_nlink", "st_dev", "st_ino", "st_size", "st_mtime_ns")
                })
            return info

        def access_identity(path):
            access = original_access(path)
            if path == installer.handoff:
                access[:2] = [fetch_uid, fetch_gid]
            return access

    def save(tx, rows):
        if rows[CODE]["phase"] in ("installed", "rolled_back") and (service.root / "exit-after-exchange").exists():
            os._exit(19)
        original_save(tx, rows)
        if (service.root / "exit-after-journal").exists():
            os._exit(17)
        if rows[CODE]["phase"] == "staged" and (service.root / "exit-before-handoff").exists():
            os._exit(18)
        if (service.root / "replace-after-journal").exists():
            path = layout.library / rows[CODE]["path"]
            replacement = path.with_suffix(".external")
            replacement.write_bytes(path.read_bytes())
            os.replace(replacement, path)

    def log_status(k, info_hash):
        with (service.root / "status-calls").open("a") as stream:
            print(k, info_hash, file=stream)
        return Offline115.status(service, k, info_hash)

    def open_bound(receipt, item):
        with (service.root / "read-calls").open("a") as stream:
            print(receipt.request_id, receipt.task_id, item.file_id, file=stream)
        return Offline115.open_file(service, receipt, item)

    def no_scan(*args, **kwargs):
        raise AssertionError("forbidden discovery, transport or registry")

    def guarded_listing(method):
        def listing(path="."):
            # TemporaryDirectory cleanup may open only its own probe directory by fd.
            if isinstance(path, (str, os.PathLike)) and Path(path) in (layout.library, layout.guard,
                    layout.state, layout.slot, layout.work, layout.library / CODE):
                no_scan()
            return method(path)
        return listing

    with ExitStack() as stack:
        if args[0] == "fetch":
            stack.enter_context(patch.object(cloud, "check_access", no_scan))
            stack.enter_context(patch.object(os, "chown", no_scan))
            stack.enter_context(patch.object(os, "fchown", no_scan))
        else:
            stack.enter_context(patch.object(os, "uname", return_value=SimpleNamespace(sysname="Linux")))
            stack.enter_context(patch.object(os, "listxattr", side_effect=lambda fd: ["user.prjid"] if media_fd(fd) else [],
                                             create=True))
            stack.enter_context(patch.object(fcntl, "ioctl", side_effect=ioctl))
            stack.enter_context(patch.object(os, "replace", side_effect=cross_mount))
            if os.geteuid() == 0:
                stack.enter_context(patch.object(os, "fstat", side_effect=fstat))
                stack.enter_context(patch.object(cloud, "access_identity", side_effect=access_identity))
        stack.enter_context(patch.object(Path, "read_text", mock_proc))
        for obj, name in ((sample.rc, "_scan"), (sample.rc, "qb_login"), (sample.rc, "cloud_target_idle"),
                          (sample.rc, "qb_add_magnet"), (cloud.CloudReplacements, "preserve_folder"), (scheduler, "jobs_for")):
            stack.enter_context(patch.object(obj, name, no_scan))
        stack.enter_context(patch.object(os, "scandir", guarded_listing(os.scandir)))
        stack.enter_context(patch.object(os, "listdir", guarded_listing(os.listdir)))
        stack.enter_context(patch.object(sample.SampleTransaction, "save", save))
        if (service.root / "no-backup-space").exists():
            usage = shutil.disk_usage(root)
            stack.enter_context(patch.object(shutil, "disk_usage", return_value=usage._replace(free=0)))
        stack.enter_context(patch.object(service, "status", log_status))
        stack.enter_context(patch.object(service, "open_file", open_bound))
        stack.enter_context(patch.object(main_video, "MAIN_VIDEO_MIN_SIZE", 100))
        stack.enter_context(patch.object(sample, "FetchLayout", return_value=layout))
        stack.enter_context(patch.object(sample, "InstallLayout", return_value=installer))
        stack.enter_context(patch.object(sample, "SOCKET", root / "socket"))
        groups = [fetch_gid, ipc_gid] if args[0] == "fetch" else [0, fetch_gid]
        stack.enter_context(patch.object(os, "getgroups", return_value=groups))
        stack.enter_context(patch.object(sample, "fetch_identity", side_effect=lambda check=sample.fetch_identity:
                                         identity_gate(check, fetch_uid, fetch_gid)))
        stack.enter_context(patch.object(sample, "install_identity", side_effect=lambda handoff, check=sample.install_identity:
                                         identity_gate(check, 0, 0, handoff)))
        stack.enter_context(patch.object(sample, "approval", side_effect=lambda l,k,h,o:
                                         original_approval(l, k, h, os.geteuid())))
        stack.enter_context(patch.object(sample, "PeachSocketProvider", return_value=service,
                                         side_effect=no_scan if args[0] == "install" else None))
        stack.enter_context(patch.dict(os.environ, {"PEACH_REPLACEMENT_SERVER_UID":"101",
                                                   "PEACH_REPLACEMENT_SERVER_GID":"101",
                                                   "REPLACE_CN_IPC_GID": str(ipc_gid)}))
        sample.main(args)


class TargetQueueIdle(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.guard = Path(tmp.name).resolve()
        self.files = {"queue_state.json": b"[]", "chinese_pending.json": b"{}",
                      "download_queue.txt": b"", "current_download.txt": b""}
        for name, data in self.files.items():
            (self.guard / name).write_bytes(data)
        self.variant = f"  {CODE.lower().replace('-', ' - ')}  "

    def assert_refused(self, reason):
        with self.assertRaises(cloud.Refused) as caught:
            sample.target_queue_idle(self.guard, CODE)
        self.assertEqual(str(caught.exception), reason)

    def test_queue_state_target_status_allowlist(self):
        path = self.guard / "queue_state.json"
        rows = [{"code": "OTHER-012", "status": "unknown"}]
        for status in ("done", "failed", "submitted_to_115", "queued", "downloading",
                       "pending", "processing", "unknown"):
            with self.subTest(status=status):
                path.write_text(json.dumps(rows + [{"code": self.variant, "status": status}]))
                if status in ("done", "failed"):
                    sample.target_queue_idle(self.guard, CODE)
                else:
                    self.assert_refused("target active in queue state")

    def test_queue_state_rejects_malformed_records(self):
        path = self.guard / "queue_state.json"
        for data in ('{}', '[null]', '[{"code":"OTHER-012"}]', '[{"status":"done"}]',
                     '[{"code":12,"status":"done"}]', '[{"code":"OTHER-012","status":null}]',
                     '[{"code":"OTHER-012","code":"OTHER-013","status":"done"}]',
                     '[{"code":"OTHER-012","status":"done","extra":NaN}]', '['):
            with self.subTest(data=data):
                path.write_text(data)
                self.assert_refused("queue state unrecognized")

    def test_queue_file_size_limit(self):
        path = self.guard / "queue_state.json"
        with path.open("wb") as out:
            out.write(b"[]" + b" " * (8 * 1024 * 1024 - 2))
        sample.target_queue_idle(self.guard, CODE)
        with path.open("ab") as out:
            out.write(b" ")
        self.assert_refused("unreadable guard: queue_state.json")

    def test_required_guard_files_cannot_be_missing(self):
        for name, data in self.files.items():
            with self.subTest(name=name):
                path = self.guard / name
                path.unlink()
                try:
                    self.assert_refused(f"required guard unavailable: {name}")
                finally:
                    path.write_bytes(data)

    def test_text_queues_use_utf8_and_match_only_the_target(self):
        for name, reason in (("download_queue.txt", "target queued locally"),
                             ("current_download.txt", "target is the current local download")):
            with self.subTest(name=name):
                path = self.guard / name
                path.write_text("  OTHER-012 \r\n\r\n\t\n")
                sample.target_queue_idle(self.guard, CODE)
                path.write_text(f"OTHER-012\n{self.variant}\n")
                self.assert_refused(reason)
                path.write_bytes(b"OTHER-012\n\xff")
                self.assert_refused(f"unreadable guard: {name}")
                path.write_bytes(b"")

    def test_pending_formats_and_target_matching(self):
        path = self.guard / "chinese_pending.json"
        path.write_text(json.dumps({"old": "OTHER-012", "new": {"avid": "OTHER-013"}}))
        sample.target_queue_idle(self.guard, CODE)
        for item in (self.variant, {"avid": self.variant}):
            with self.subTest(item=item):
                path.write_text(json.dumps({"pending": item}))
                self.assert_refused("target has a pending Chinese replacement")
        for data in ('[]', '{"x":10}', '{"x":{}}', '{"x":{"avid":false}}',
                     '{"x":"OTHER-012","x":"OTHER-013"}'):
            with self.subTest(data=data):
                path.write_text(data)
                self.assert_refused("Chinese pending state unrecognized")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local media tools required")
class SingleSample(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.media = Path(tmp.name)
        for color in ("red", "green"):
            subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                            f"color=c={color}:s=48x32:r=2", "-t", "1", "-c:v", "mpeg4",
                            str(cls.media / (color + ".mp4"))], check=True)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.layout = layout_for(self.root)
        self.installer = installer_layout_for(self.root)
        for path in self.layout.roots().values():
            path.mkdir(mode=0o700)
        self.layout.work.chmod(0o750)
        for path in (self.installer.work, self.installer.state):
            path.mkdir(mode=0o700)
        self.path = self.layout.library / CODE / (CODE + ".mp4")
        self.path.parent.mkdir()
        shutil.copyfile(self.media / "red.mp4", self.path)
        self.path.chmod(0o644)
        self.other = self.layout.library / "OTHER-012"
        self.other.mkdir()
        (self.other / "unrelated.mp4").write_bytes(b"sentinel")
        self.service = Sample115(self.root / "service")
        self.service.root.mkdir()
        shutil.copyfile(self.media / "green.mp4", self.service.root / "new-file")
        for name, value in {"chinese_pending.json":"{}", "queue_state.json":"[]", "download_queue.txt":"",
                            "current_download.txt":"", "replace-cn.owner":"standalone-v1\n"}.items():
            (self.layout.guard / name).write_text(value)
        for path in (self.layout.guard, self.layout.state):
            (path / "chinese_115_jobs.json.lock").touch()
        self.a = dict(request_id=KEY, code=CODE, path=str(self.path.relative_to(self.layout.library)),
                      original=cloud.signature(self.path), old_sha256=cloud.digest(self.path),
                      access=cloud.access_identity(self.path), directory=cloud.directory_identity(self.path.parent),
                      roots={k:cloud.directory_identity(v)[:2] for k,v in self.layout.roots().items()},
                      install_roots={k:cloud.directory_identity(v)[:2] for k,v in self.installer.roots(CODE).items()},
                      info_hash=HASH, magnet=MAGNET, magnet_sha256=sha(MAGNET.encode()), exclusive_target_window=True)
        self.authorize()

    def authorize(self):
        path = self.layout.approval
        path.unlink(missing_ok=True)
        path.write_text(json.dumps(self.a))
        path.chmod(0o400)
        self.fingerprint = sha(path.read_bytes())

    def cmd(self, action, key=None, fingerprint=None):
        role = "fetch" if action in ("submit", "recover") else "install"
        return [sys.executable, __file__, "--fixture", str(self.root), role, action, "--request", key or KEY,
                "--approval-sha256", fingerprint or self.fingerprint]

    def invoke(self, action, ok=True, **kwargs):
        result = subprocess.run(self.cmd(action, **kwargs), capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0 if ok else 1, (result.stdout, result.stderr))
        return result.stdout.strip()

    def calls(self):
        log = self.service.root / "submissions"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def publish(self):
        receipt = replace(self.service.status(KEY, HASH), state="complete", files=(self.service.item(),))
        self.service.publish(receipt)
        return receipt

    def test_default_closed_and_daily_exclusion(self):
        options = ["--request", KEY, "--approval-sha256", self.fingerprint]
        for args in ([], ["--once"], ["submit", *options], ["recover", *options], ["rollback", *options],
                     ["fetch", "submit", "--once", *options], ["install", "install", "--once", *options],
                     ["fetch", "rollback", *options], ["install", "submit", *options]):
            result = subprocess.run([sys.executable, "-m", "src.replace_cn_sample", *args], capture_output=True)
            self.assertEqual(result.returncode, 2)
        with self.assertRaisesRegex(cloud.Refused, "single-sample"):
            scheduler.jobs_for(self.layout.state)
        with scheduler.scheduler_lock(self.layout.state):
            self.invoke("submit", ok=False)
        with sample.admission_lock(self.layout.guard):
            self.invoke("submit", ok=False)
        with sample.admission_lock(self.layout.state):
            self.invoke("submit", ok=False)
        self.assertEqual(self.calls(), [])

    def test_binding_mismatches(self):
        for kwargs in ({"key":"bc"*16}, {"fingerprint":"de"*32}):
            self.invoke("submit", ok=False, **kwargs)
        original = self.a.copy()
        for field, value in (("old_sha256", "09"*32), ("info_hash", "07"*20),
                             ("magnet", MAGNET+"&tr=other"), ("exclusive_target_window", False),
                             ("original", [0,0,0,0]), ("access", [0,0,0]), ("path","../"+self.path.name),
                             ("path", str(self.path)), ("roots",{}), ("directory",[1,2,3,4,5]), ("install_roots", {})):
            with self.subTest(field=field):
                self.a = dict(original, **{field:value})
                self.authorize()
                self.invoke("submit", ok=False)
        self.assertEqual(self.calls(), [])
        self.assertEqual(cloud.digest(self.path), original["old_sha256"])

    def test_replaced_file_parent_and_symlink(self):
        content = self.path.read_bytes()
        new = self.path.with_suffix(".tmp")
        new.write_bytes(content)
        os.replace(new, self.path)
        self.invoke("submit", ok=False)
        self.path.unlink()
        self.path.symlink_to(self.other / "unrelated.mp4")
        self.invoke("submit", ok=False)
        self.path.unlink()
        self.path.parent.rename(self.root/"old-folder")
        self.path.parent.mkdir()
        self.path.write_bytes(content)
        self.invoke("submit", ok=False)
        self.assertEqual(self.calls(), [])

    def test_existing_registration_guard_and_access(self):
        for root, name, old, new in ((self.layout.state, "chinese_115_jobs.json", None, '{"other":1}'),
                                      (self.layout.guard, "chinese_115_jobs.json", None, '{"foreign":1}'),
                                      (self.layout.guard, "current_download.txt", "", CODE),
                                      (self.layout.guard, "replace-cn.owner", "standalone-v1\n", ""),
                                      (self.layout.guard, "chinese_pending.json", "{}", '{"x":1}')):
            path = root / name
            path.write_text(new)
            self.invoke("submit", ok=False)
            self.assertEqual(path.read_text(), new)
            if old is None:
                path.unlink()
            else:
                path.write_text(old)
        self.path.chmod(0o666)
        self.a["access"] = cloud.access_identity(self.path)
        self.authorize()
        self.invoke("submit", ok=False)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.layout.slot / "spent").exists())

    def test_fetch_submit_with_production_shaped_queue(self):
        statuses = ["done"] * 103 + ["submitted_to_115"] * 26 + ["failed"] * 2
        rows = [{"code": f"OTHER-{i:03d}", "status": status} for i, status in enumerate(statuses)]
        queue = self.layout.guard / "queue_state.json"
        data = json.dumps(rows)
        queue.write_text(data)

        self.assertEqual(self.invoke("submit"), "reserved")
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(queue.read_text(), data)
        self.assertEqual((self.layout.slot / "spent").read_text(), self.fingerprint)

    def test_concurrent_submit_lost_ack_restart_recover_rollback(self):
        original_mtime = self.path.stat().st_mtime_ns
        folder_mtime = self.path.parent.stat().st_mtime_ns
        folder_contents = list(self.path.parent.iterdir())
        (self.service.root / "lost").touch()
        processes = [subprocess.Popen(self.cmd("submit"), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                     for _ in range(6)]
        for p in processes:
            p.communicate(timeout=20)
            self.assertEqual(p.returncode, 1)
        self.assertEqual(self.calls(), [[KEY, HASH, MAGNET]])
        self.assertEqual(self.invoke("recover"), "awaiting_receipt")
        self.invoke("submit", ok=False)
        self.publish()
        self.assertEqual(self.invoke("recover"), "staged")
        work = self.layout.work / KEY
        stage = work / "incoming.mp4"
        record = json.loads((work / "handoff.json").read_bytes())
        self.assertEqual(record, {"request_id": KEY, "code": CODE, "path": self.a["path"],
                                  "approval_sha256": self.fingerprint, "task_id": f"new-task-{KEY}",
                                  "received_sha256": self.service.item().sha256,
                                  "file": {k: v for k, v in asdict(self.service.item()).items() if k != "sha1"},
                                  "staged": cloud.signature(stage)})
        self.assertEqual(cloud.access_identity(work), [os.geteuid(), os.getegid(), 0o750])
        for path in (stage, work / "handoff.json"):
            self.assertEqual(cloud.access_identity(path), [os.geteuid(), os.getegid(), 0o640])
        self.assertEqual({p.name for p in work.iterdir()}, {"incoming.mp4", "handoff.json"})
        self.assertEqual(list(self.path.parent.iterdir()), folder_contents)
        self.assertEqual(self.path.parent.stat().st_mtime_ns, folder_mtime)
        self.assertEqual(cloud.signature(self.path), self.a["original"])
        self.assertEqual(cloud.digest(self.path), self.a["old_sha256"])
        self.assertEqual(self.invoke("recover"), "staged")
        self.assertEqual(cloud.signature(stage), record["staged"])
        self.assertEqual(self.invoke("install"), "installed")
        self.assertEqual(self.invoke("install"), "installed")
        final_journal = self.installer.state / "job.json"
        state_before = (list(self.installer.state.iterdir()), cloud.signature(final_journal))
        self.assertEqual(self.invoke("verify"), "installed")
        self.assertEqual((list(self.installer.state.iterdir()), cloud.signature(final_journal)), state_before)
        self.assertIn("local_install", json.loads(final_journal.read_bytes())[CODE])
        self.assertEqual(cloud.digest(self.path), self.service.item().sha256)
        self.assertEqual(cloud.access_identity(self.path), self.a["access"])
        self.assertEqual(self.invoke("rollback"), "rolled_back")
        self.assertEqual(self.invoke("rollback"), "rolled_back")
        self.assertEqual(self.invoke("verify"), "rolled_back")
        self.assertEqual(self.invoke("recover"), "staged")
        self.invoke("submit", ok=False)
        self.assertEqual(cloud.digest(self.path), self.a["old_sha256"])
        self.assertEqual(cloud.access_identity(self.path), self.a["access"])
        self.assertEqual(self.path.stat().st_mtime_ns, original_mtime)
        self.assertEqual(self.path.parent.stat().st_mtime_ns, folder_mtime)
        self.assertEqual(list(self.path.parent.iterdir()), folder_contents)
        self.assertEqual((self.other / "unrelated.mp4").read_bytes(), b"sentinel")
        self.assertEqual(self.calls(), [[KEY, HASH, MAGNET]])
        job = (self.layout.slot / "job.json").read_text()
        self.assertNotIn(MAGNET, job)
        self.assertIn(self.a["magnet_sha256"], job)
        self.assertEqual((self.service.root / "read-calls").read_text().splitlines(), [f"{KEY} new-task-{KEY} new-file"])

    def test_handoff_and_staged_tampering_refused(self):
        self.invoke("submit")
        self.publish()
        self.invoke("recover")
        work = self.layout.work / KEY
        handoff = work / "handoff.json"
        stage = work / "incoming.mp4"
        record = json.loads(handoff.read_bytes())
        for field, invalid in (("request_id", "dc" * 16), ("approval_sha256", "de" * 32),
                               ("received_sha256", "da" * 32), ("code", "ANY-001"),
                               ("path", "DEMO-036/unapproved.mp4")):
            with self.subTest(field=field):
                handoff.write_text(json.dumps(dict(record, **{field: invalid})))
                self.invoke("install", ok=False)
                self.assertFalse((self.installer.state / "job.json").exists())
        handoff.write_text(json.dumps(record))
        # Same size, mtime and inode cannot conceal modified bytes.
        before = stage.stat()
        raw = stage.read_bytes()
        stage.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
        os.utime(stage, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(cloud.signature(stage), record["staged"])
        self.assertEqual(self.invoke("install", ok=False), "incomplete or wrong file")
        stage.write_bytes(raw)
        os.utime(stage, ns=(before.st_atime_ns, before.st_mtime_ns))
        stage.rename(stage.with_suffix(".old"))
        stage.write_bytes(raw)
        stage.chmod(0o640)
        os.utime(stage, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.invoke("install", ok=False)
        self.assertEqual(cloud.digest(self.path), self.a["old_sha256"])
        stage.with_suffix(".old").rename(stage)
        self.assertEqual(self.invoke("install"), "installed")
        handoff.write_text(json.dumps(dict(record, task_id="another-task")))
        self.assertEqual(self.invoke("verify", ok=False), "handoff changed since installation reservation")

    def test_install_mount_binding_and_socket_refusal(self):
        self.invoke("submit")
        self.publish()
        self.invoke("recover")
        with sample.installer_lock(self.installer.state, shared=True):
            self.invoke("install", ok=False)
        (self.root / "socket").symlink_to(self.root / "missing")
        self.assertEqual(self.invoke("install", ok=False), "installer must not see the Peach socket")
        (self.root / "socket").unlink()
        self.installer.work.rename(self.root / "former-work")
        self.installer.work.mkdir(mode=0o700)
        self.assertEqual(self.invoke("install", ok=False), "approved mount changed")
        self.assertEqual(cloud.signature(self.path), self.a["original"])

    def test_peach_sha1_receipt_stages_and_installs_with_local_sha256(self):
        (self.service.root / "use-sha1").touch()
        self.invoke("submit")
        self.publish()
        self.assertEqual(self.invoke("recover"), "staged")
        handoff = self.layout.work / KEY / "handoff.json"
        record = json.loads(handoff.read_bytes())
        expected = cloud.digest(self.service.root / "new-file")
        self.assertEqual(record["received_sha256"], expected)
        self.assertEqual(record["file"], asdict(self.service.item()))
        self.assertEqual(self.invoke("install"), "installed")
        self.assertEqual(self.invoke("verify"), "installed")
        self.assertEqual(cloud.digest(self.path), expected)

    def test_stage_journal_survives_interruption_before_handoff(self):
        self.invoke("submit")
        self.publish()
        flag = self.service.root / "exit-before-handoff"
        flag.touch()
        self.assertEqual(subprocess.run(self.cmd("recover"), capture_output=True, timeout=20).returncode, 18)
        work = self.layout.work / KEY
        stage = cloud.signature(work / "incoming.mp4")
        self.assertFalse((work / "handoff.json").exists())
        self.invoke("install", ok=False)
        flag.unlink()
        self.assertEqual(self.invoke("recover"), "staged")
        self.assertEqual(cloud.signature(work / "incoming.mp4"), stage)
        self.assertEqual(len((self.service.root / "read-calls").read_text().splitlines()), 1)
        self.assertEqual(self.invoke("install"), "installed")

    def test_installer_recovers_interrupted_exchange_in_both_directions(self):
        self.invoke("submit")
        self.publish()
        self.invoke("recover")
        for action, final, digest in (("install", "installed", self.service.item().sha256),
                                       ("rollback", "rolled_back", self.a["old_sha256"])):
            with self.subTest(action=action):
                flag = self.service.root / "exit-after-exchange"
                flag.touch()
                self.assertEqual(subprocess.run(self.cmd(action), capture_output=True, timeout=20).returncode, 19)
                self.assertEqual(cloud.digest(self.path), digest)
                self.invoke("verify", ok=False)
                flag.unlink()
                self.assertEqual(self.invoke(action), final)
                self.assertEqual(self.invoke("verify"), final)

    def test_process_exit_after_journal_before_submit(self):
        flag = self.service.root / "exit-after-journal"
        flag.touch()
        p = subprocess.run(self.cmd("submit"), capture_output=True, timeout=20)
        self.assertEqual(p.returncode, 17)
        flag.unlink()
        self.invoke("submit", ok=False)
        self.invoke("recover", ok=False)
        self.assertEqual(self.calls(), [])
        self.assertEqual(cloud.digest(self.path), self.a["old_sha256"])

    def test_unknown_receipt_remains_read_only(self):
        self.invoke("submit")
        (self.service.root / KEY).unlink()
        for _ in range(2):
            self.assertEqual(self.invoke("recover"), "awaiting_receipt")
            self.invoke("submit", ok=False)
        self.assertFalse((self.service.root / "read-calls").exists())
        self.assertEqual(self.calls(), [[KEY, HASH, MAGNET]])
        self.assertEqual(cloud.digest(self.path), self.a["old_sha256"])

    def test_backup_admission_precedes_quota(self):
        (self.service.root / "no-backup-space").touch()
        self.invoke("submit", ok=False)
        self.assertFalse((self.layout.slot / "spent").exists())
        self.assertFalse((self.layout.slot / "job.json").exists())
        self.assertEqual(self.calls(), [])
        self.assertEqual(cloud.digest(self.path), self.a["old_sha256"])

    def test_identity_swapped_after_reservation_before_submit(self):
        (self.service.root / "replace-after-journal").touch()
        self.invoke("submit", ok=False)
        self.invoke("submit", ok=False)
        self.assertEqual(self.calls(), [])
        self.assertNotEqual(cloud.signature(self.path), self.a["original"])
        self.assertEqual(cloud.digest(self.path), self.a["old_sha256"])

    def test_different_request_receipt_or_missing_journal(self):
        self.invoke("submit")
        a = self.a.copy()
        self.a.update(request_id="dc"*16)
        self.authorize()
        for action in ("submit", "recover", "rollback"):
            self.invoke(action, key=self.a["request_id"], ok=False)
        self.a = a
        self.authorize()
        receipt = self.publish()
        for changed in (replace(receipt, request_id="dc"*16), replace(receipt, info_hash="dc"*20),
                        replace(receipt, files=receipt.files*2)):
            self.service.publish(changed)
            (self.service.root / KEY).write_text(json.dumps(asdict(changed)))
            self.invoke("recover", ok=False)
        self.assertFalse((self.service.root / "read-calls").exists())
        self.assertEqual(cloud.digest(self.path), a["old_sha256"])
        (self.layout.slot / "job.json").unlink()
        self.invoke("submit", ok=False)
        self.invoke("recover", ok=False)
        self.assertEqual(self.calls(), [[KEY, HASH, MAGNET]])

    def test_short_read_member_change_and_local_race(self):
        self.invoke("submit")
        receipt = self.publish()
        (self.service.root/"short").touch()
        self.invoke("recover", ok=False)
        self.assertEqual(cloud.digest(self.path), self.a["old_sha256"])
        self.service.publish(replace(receipt, files=(replace(receipt.files[0], file_id="other-file"),)))
        self.invoke("recover", ok=False)
        self.service.publish(receipt)
        self.path.write_bytes(b"new external contents")
        self.invoke("recover", ok=False)
        self.assertEqual(self.path.read_bytes(), b"new external contents")
        self.assertEqual(len((self.service.root/"read-calls").read_text().splitlines()), 1)
        self.assertEqual(self.calls(), [[KEY, HASH, MAGNET]])


if __name__ == "__main__":
    if sys.argv[1:2] == ["--fixture"]:
        try:
            fixture_cli(Path(sys.argv[2]), sys.argv[3:])
        except (cloud.Refused, OSError) as exc:
            print(str(exc) if isinstance(exc, cloud.Refused) else type(exc).__name__)
            raise SystemExit(1)
    else:
        unittest.main()
