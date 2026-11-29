"""Offline daily scheduler, provider contract, crash recovery and rollback tests."""
import errno
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import launcher
import main_video
import replace_chinese as rc
from src import replace_cn_cloud as cloud
from src.weekly import chinese_forum

CODE = "DEMO-036"
HASH = "ac" * 20
MAGNET = "magnet:?xt=urn:btih:" + HASH.upper() + "&dn=Fixture%20CN&tr=offline"


class Offline115:
    """The service has an unrelated same-code result; only the request namespace is readable."""

    def __init__(self, root):
        self.root = root
        self.short = False
        self.lose_ack = False

    def submit(self, request_id, info_hash, magnet):
        with (self.root / "submissions").open("a") as audit:
            print(json.dumps([request_id, info_hash, magnet]), file=audit)
        self.publish(cloud.Receipt(request_id, info_hash, "new-task-" + request_id, "running"))
        if self.lose_ack:
            raise TimeoutError()

    def publish(self, receipt):
        (self.root / receipt.request_id).write_text(json.dumps(asdict(receipt)))

    def status(self, request_id, info_hash):
        path = self.root / request_id
        if not path.exists():
            return None
        data = json.loads(path.read_text())
        data["files"] = tuple(cloud.CloudFile(**v) for v in data["files"])
        return cloud.Receipt(**data)

    def item(self):
        path = self.root / "new-file"
        return cloud.CloudFile("new-file", CODE + "-C.mp4", path.stat().st_size, cloud.digest(path))

    def open_file(self, receipt, item):
        assert self.status(receipt.request_id, receipt.info_hash) == receipt
        assert item == self.item() and receipt.task_id == "new-task-" + receipt.request_id
        if self.short:
            return closing(io.BytesIO(b"partial"))
        return (self.root / item.file_id).open("rb")


def fixture_settings(root):
    stack = ExitStack()
    stack.enter_context(patch.multiple(rc, SAVE_PATH=str(root / "media"),
                                       PENDING_FILE=str(root / "db" / "chinese_pending.json"),
                                       QUEUE_FILE=str(root / "db" / "queue.json"),
                                       SKIP_WEEKLY_REFILL=True, log_write=Mock()))
    stack.enter_context(patch.dict(os.environ, {
        "MEDIA_DATES_PATH": str(root / "db" / "dates.json"), "STATE_PATH": str(root / "db" / "queue.json"),
        "QUEUE_PATH": str(root / "db" / "download_queue.txt"), "CURRENT_PATH": str(root / "db" / "current_download.txt")}))
    login = stack.enter_context(patch.object(rc, "qb_login"))
    login.return_value.open.return_value.read.return_value = b"[]"
    stack.qb_info = login.return_value.open.return_value.read
    client = stack.enter_context(patch.object(chinese_forum, "ForumClient"))
    client.return_value.ensure_safe.return_value = True
    client.return_value.request_failed = False
    client.return_value.fetch_thread_magnet.return_value = MAGNET
    stack.enter_context(patch.object(chinese_forum, "get_list_until", return_value=[
        dict(id=CODE, forumUrl="fixture/new"), dict(id=CODE, forumUrl="fixture/older")]))
    stack.enter_context(patch.object(rc, "qb_add_magnet", side_effect=AssertionError("unexpected qB submission")))
    return stack


def daily_process(root, day):
    """One scheduled pass, a new Python process and adapter on every invocation."""
    import replace_cn_job
    with fixture_settings(root), patch.object(rc, "dedicated_owner", return_value=True):
        service = Offline115(root / "service")
        assert replace_cn_job.tick(rc.cloud_replacements(service, root / "work"), root, once=True) == 0


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires local ffmpeg and ffprobe")
class CloudReplacementTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.media = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.media.cleanup)
        for name, color in (("old", "red"), ("new", "green")):
            subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                            f"color=c={color}:s=48x32:r=2", "-t", "1", "-c:v", "mpeg4",
                            str(Path(cls.media.name) / (name + ".mp4"))], check=True)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        for folder in ("media/" + CODE, "service", "work", "db"):
            (self.root / folder).mkdir(parents=True)
        self.path = self.root / "media" / CODE / (CODE + ".mp4")
        self.service = Offline115(self.root / "service")
        shutil.copyfile(Path(self.media.name) / "old.mp4", self.path)
        shutil.copyfile(Path(self.media.name) / "new.mp4", self.service.root / "new-file")
        shutil.copyfile(self.path, self.service.root / (CODE + "-C.mp4"))
        self.settings = fixture_settings(self.root)
        self.addCleanup(self.settings.close)
        self.minimum = patch.object(main_video, "MAIN_VIDEO_MIN_SIZE", 100)
        self.minimum.start()
        self.addCleanup(self.minimum.stop)
        self.jobs = rc.cloud_replacements(self.service, self.root / "work")
        self.original = cloud.digest(self.path)

    def start(self):
        self.assertEqual(rc._scan(daily=True, cloud=self.jobs), 0)
        return self.jobs.records()[CODE]["request_id"]

    def complete(self, request_id):
        receipt = self.service.status(request_id, HASH)
        receipt = replace(receipt, state="complete", files=(self.service.item(),))
        self.service.publish(receipt)
        return receipt

    def assert_original(self):
        self.assertEqual(cloud.digest(self.path), self.original)

    def test_daily_entry_across_processes_real_size_and_rollback(self):
        self.minimum.stop()
        for p in (self.path, self.service.root / "new-file"):
            # A valid ISO BMFF free box. Physically write the entire allocation.
            with p.open("ab") as stream:
                stream.write(struct.pack(">I4s", main_video.MAIN_VIDEO_MIN_SIZE + 8, b"free"))
                for _ in range(100):
                    stream.write(b"\0" * 1024 * 1024)
        self.original = cloud.digest(self.path)
        def run(day):
            subprocess.run([sys.executable, __file__, "--fixture-day", str(self.root), str(day)],
                           capture_output=True, text=True, check=True, timeout=90)
        run(10)
        run(11)
        self.assert_original()
        request_id = self.jobs.records()[CODE]["request_id"]
        self.assertEqual((self.service.root / "submissions").read_text().splitlines(),
                         [json.dumps([request_id, HASH, MAGNET])])
        self.complete(request_id)
        run(12)
        run(13)
        self.assertEqual(cloud.digest(self.path), self.service.item().sha256)
        self.assertEqual(self.jobs.records()[CODE]["phase"], "installed")
        self.assertEqual(rc.scan_library(rc.SAVE_PATH, self.jobs.records())["existing_cn"], 1)
        self.assertEqual(rc.cli(["--rollback-115", request_id]), 0)
        self.assert_original()
        self.assertIn(CODE, rc.scan_library(rc.SAVE_PATH, self.jobs.records())["missing"])
        run(14)
        self.assertEqual(self.jobs.records()[CODE]["phase"], "rolled_back")
        self.assertEqual(len((self.service.root / "submissions").read_text().splitlines()), 1)

    def test_lost_ack_missing_receipt_and_adapter_off_never_resubmit(self):
        self.service.lose_ack = True
        self.assertEqual(rc._scan(daily=True, cloud=self.jobs), 1)
        key = self.jobs.records()[CODE]["request_id"]
        receipt = self.service.status(key, HASH)
        (self.service.root / key).unlink()
        self.start()
        self.assertEqual(rc.main(daily=True), 0)
        self.assert_original()
        self.service.publish(receipt)
        self.complete(key)
        self.start()
        self.assertEqual(self.jobs.records()[CODE]["phase"], "installed")
        self.assertEqual(len((self.service.root / "submissions").read_text().splitlines()), 1)

    def test_concurrent_reservations_and_unsafe_workspace(self):
        original = (str(self.path), cloud.signature(self.path))
        for workspace in (self.path.parent, self.root):
            with self.assertRaises(cloud.Refused):
                rc.cloud_replacements(self.service, workspace).start(CODE, CODE, MAGNET, original)
        with self.assertRaisesRegex(cloud.Refused, "since the library scan"):
            self.jobs.start(CODE, CODE, MAGNET, (str(self.path), []))
        def submit(_):
            jobs = rc.cloud_replacements(self.service, self.root / "work")
            return jobs.start(CODE, CODE, MAGNET, original)
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(submit, range(2)), [True, False])
        self.assertEqual(len((self.service.root / "submissions").read_text().splitlines()), 1)
        self.assert_original()

    @unittest.skipUnless(os.environ.get("PEACH_TEST_CHECKOUT"), "optional adjacent Peach test checkout")
    def test_peach_rescan_keeps_asset_and_watch_event(self):
        peach = Path(os.environ["PEACH_TEST_CHECKOUT"]).resolve()
        def scan(phase):
            # Use only Peach's installed interpreter, source, migrations and empty-ledger fixture.
            child = subprocess.run([str(peach / ".venv/bin/python"), "-B", "-c", PEACH_SCAN,
                                    str(self.root), phase], cwd=self.root, text=True, capture_output=True,
                                   env={"PATH": os.environ["PATH"], "HOME": str(self.root),
                                        "TMPDIR": str(self.root), "PYTHONPATH": os.pathsep.join(
                                            str(peach / name) for name in ("src", "tests"))}, timeout=90)
            self.assertEqual(child.returncode, 0, child.stderr)
            return json.loads(child.stdout.splitlines()[-1])
        initial = scan("before")
        key = self.start()
        self.complete(key)
        self.start()
        self.assertEqual(cloud.digest(self.path), self.service.item().sha256)
        self.assertEqual(scan("installed"), initial)
        self.jobs.rollback(key)
        self.assert_original()
        self.assertEqual(scan("restored"), initial)

    def test_ambiguous_mismatched_and_incomplete_remote_results(self):
        key = self.start()
        self.start()  # pin the running task ID
        normal = self.complete(key)
        item = normal.files[0]
        old = replace(item, sha256=self.original)
        for bad in (replace(normal, info_hash="b"*40), replace(normal, request_id="other"),
                    replace(normal, task_id="older"), replace(normal, state="unknown"),
                    replace(normal, files=(item, replace(item, file_id="another", path="part2.mp4"))),
                    replace(normal, files=(item, replace(item, file_id="disc", path="release.iso"))),
                    replace(normal, files=(replace(item, path="DEMO-0367-C.mp4"),)),
                    replace(normal, files=(replace(item, path="sample/DEMO-036-C.mp4"),)),
                    replace(normal, files=(replace(item, path="../DEMO-036-C.mp4"),)),
                    replace(normal, files=(old,))):
            with self.subTest(receipt=bad):
                (self.service.root / key).write_text(json.dumps(asdict(bad)))
                self.assertEqual(self.jobs.reconcile(lambda _: None), 1)
                self.assert_original()
        self.service.publish(normal)
        self.service.short = True
        self.assertEqual(self.jobs.reconcile(lambda _: None), 1)
        self.assert_original()
        self.service.publish(replace(normal, files=(replace(item, file_id="swapped"),)))
        self.assertEqual(self.jobs.reconcile(lambda _: None), 1)
        self.assert_original()
        self.service.short = False
        self.service.publish(normal)
        self.assertEqual(self.jobs.reconcile(lambda _: None), 0)
        self.assertEqual(cloud.digest(self.path), item.sha256)

    def test_wrong_bytes_and_unreadable_video(self):
        key = self.start()
        self.complete(key)
        wrong = b"x" * self.service.item().size
        with patch.object(self.service, "open_file", return_value=closing(io.BytesIO(wrong))):
            self.assertEqual(self.jobs.reconcile(lambda _: None), 1)
        self.assert_original()

    def test_full_size_unreadable_video(self):
        key = self.start()
        (self.service.root / "new-file").write_bytes(b"not an mp4" * 256)
        self.complete(key)
        self.assertEqual(self.jobs.reconcile(lambda _: None), 1)
        self.assert_original()

    def test_unwritable_directory_and_late_mode_change(self):
        self.path.parent.chmod(0o500)
        try:
            self.assertEqual(rc._scan(daily=True, cloud=self.jobs), 1)
            self.assertFalse(self.jobs.records())
            self.assertFalse((self.service.root / "submissions").exists())
            self.assert_original()
        finally:
            self.path.parent.chmod(0o700)
        key = self.start()
        self.complete(key)
        self.path.chmod(0o400)
        self.assertEqual(self.jobs.reconcile(lambda _: None), 1)
        self.assert_original()

    def test_cutover_during_old_scan_prevents_legacy_submission(self):
        from contextlib import contextmanager
        marker = self.root / "db/replace-cn.owner"
        lock = rc.json_update_lock
        @contextmanager
        def cutover(filename):
            with lock(filename):
                marker.write_text("standalone-v1\n")
                yield
        with patch.object(rc, "json_update_lock", side_effect=cutover), patch.object(rc, "_add_qb_replacement") as add:
            self.assertEqual(rc.main(daily=True), 0)
            add.assert_not_called()
        with patch.object(rc, "merge_completed_chinese") as finish:
            self.assertEqual(rc.main(daily=True), 0)
            finish.assert_called_once_with(sweep=False)

    def test_existing_record_transferred_without_fresh_submission(self):
        import replace_cn_job
        saved = self.start()
        state = self.root / "job"
        state.mkdir(mode=0o700)
        env = dict(REPLACE_CN_WORKSPACE=str(self.root/"work"), PEACH_REPLACEMENT_SOCKET="unused",
                   PEACH_REPLACEMENT_SERVER_UID="1", PEACH_REPLACEMENT_SERVER_GID="1")
        with patch.dict(os.environ, env), patch.object(replace_cn_job, "PeachSocketProvider", return_value=self.service):
            jobs = replace_cn_job.jobs_for(state)
            self.assertEqual(jobs.records()[CODE]["request_id"], saved)
            self.assertEqual(replace_cn_job.jobs_for(state).records(), jobs.records())
            self.assertEqual(len((self.service.root/"submissions").read_text().splitlines()), 1)
            records = jobs.records()
            records[CODE]["request_id"] = "f"*32
            jobs.save(records)
            with self.assertRaises(cloud.Refused):
                replace_cn_job.jobs_for(state)

    def test_remote_failure_persists_without_local_changes(self):
        key = self.start()
        self.service.publish(replace(self.service.status(key, HASH), state="failed"))
        self.assertEqual(rc._scan(daily=True, cloud=self.jobs), 1)
        self.assertEqual(self.jobs.records()[CODE]["phase"], "remote_failed")
        self.assert_original()
        self.start()
        self.assertEqual(len((self.service.root / "submissions").read_text().splitlines()), 1)

    def test_late_qb_owner_and_changed_original(self):
        key = self.start()
        self.complete(key)
        for setting in ("QUEUE_PATH", "CURRENT_PATH"):
            queued = Path(os.environ[setting])
            queued.write_text(CODE.lower() + "\n")
            self.assertEqual(self.jobs.reconcile(lambda _: None), 1)
            self.assert_original()
            queued.unlink()
        self.settings.qb_info.return_value = json.dumps([dict(name="unrelated", hash="123",
            state="checkingUP", content_path=str(self.path))]).encode()
        self.assertEqual(self.jobs.reconcile(lambda _: None), 1)
        self.assert_original()
        self.settings.qb_info.return_value = b"[]"
        other = self.path.with_suffix(".tmp")
        shutil.copyfile(self.path, other)
        os.replace(other, self.path)
        self.assertEqual(self.jobs.reconcile(lambda _: None), 1)
        self.assert_original()

    def test_ambiguous_local_main_or_redirected_tree_skips_before_submission(self):
        extra = self.path.with_suffix(".mkv")
        shutil.copyfile(self.path, extra)
        self.assertEqual(rc._scan(daily=True, cloud=self.jobs), 0)
        self.assertIn("skip=1", rc.log_write.call_args.args[1])
        extra.unlink()
        (self.path.parent.parent / (CODE + "-other")).symlink_to(self.path.parent, target_is_directory=True)
        self.assertEqual(rc._scan(daily=True, cloud=self.jobs), 0)
        self.assertIn("skip=1", rc.log_write.call_args.args[1])
        self.assertFalse((self.service.root / "submissions").exists())
        self.assert_original()

    def test_restart_after_exchange_before_journal_commit_both_directions(self):
        key = self.start()
        self.complete(key)
        original_save = self.jobs.save
        def lose_final_write(jobs):
            if jobs[CODE]["phase"] in ("installed", "rolled_back"):
                raise OSError("simulated journal interruption")
            original_save(jobs)
        with patch.object(self.jobs, "save", side_effect=lose_final_write):
            self.assertEqual(self.jobs.reconcile(lambda _: None), 1)
        self.assertEqual(self.jobs.records()[CODE]["phase"], "installing")
        self.assertEqual(cloud.digest(self.path), self.service.item().sha256)
        self.assertEqual(self.jobs.reconcile(lambda _: None), 0)
        with patch.object(self.jobs, "save", side_effect=lose_final_write), self.assertRaises(OSError):
            self.jobs.rollback(key)
        self.assert_original()
        self.jobs.rollback(key)
        self.assertEqual(self.jobs.records()[CODE]["phase"], "rolled_back")

    def test_interrupted_before_rename_and_changed_installed_file(self):
        key = self.start()
        self.complete(key)
        replace_file = os.replace
        def interrupt(source, target):
            if Path(target) == self.path:
                raise OSError("interrupted before rename")
            return replace_file(source, target)
        with patch.object(os, "replace", side_effect=interrupt):
            self.assertEqual(self.jobs.reconcile(lambda _: None), 1)
        self.assert_original()
        self.assertEqual(self.jobs.records()[CODE]["phase"], "installing")
        self.assertEqual(self.jobs.reconcile(lambda _: None), 0)
        self.path.write_bytes(b"third-party-edit" * 100)
        edited = cloud.digest(self.path)
        with self.assertRaises(cloud.Refused):
            self.jobs.rollback(key)
        self.assertEqual(cloud.digest(self.path), edited)

    def test_cross_mount_rename_refusal_uses_verified_local_slot(self):
        original_mtime = self.path.stat().st_mtime_ns
        original_access = cloud.access_identity(self.path)
        key = self.start()
        self.complete(key)
        real_replace = os.replace
        interrupted = []
        def cross_mount(source, dest):
            if Path(dest) == self.path:
                if Path(source).parent != self.path.parent:
                    raise OSError(errno.EXDEV, "synthetic mount boundary")
                if not interrupted:
                    interrupted.append(source)
                    raise OSError("interrupted local swap")
            return real_replace(source, dest)
        with patch.object(os, "replace", side_effect=cross_mount), \
                patch.object(shutil, "copystat", side_effect=AssertionError("would copy xattrs")), \
                patch.object(os, "setxattr", side_effect=AssertionError("would copy xattrs"), create=True):
            self.assertEqual(self.jobs.reconcile(lambda _: None), 1)
            self.assert_original()
            self.assertTrue(Path(interrupted[0]).name.startswith("._avgarden-"))
            self.assertEqual(self.jobs.reconcile(lambda _: None), 0)
            self.assertEqual(cloud.digest(self.path), self.service.item().sha256)
            self.assertEqual(cloud.access_identity(self.path), original_access)
            backup = self.jobs.workspace_for(self.jobs.records()[CODE]) / "original"
            self.assertEqual(backup.stat().st_mtime_ns, original_mtime)
            self.assertEqual(cloud.access_identity(backup), original_access)
            self.assertEqual(rc.scan_library(rc.SAVE_PATH, self.jobs.records())["existing_cn"], 1)
            self.assertEqual(rc.cli(["--rollback-115", key]), 0)
        self.assert_original()
        self.assertEqual(self.path.stat().st_mtime_ns, original_mtime)
        self.assertEqual(cloud.access_identity(self.path), original_access)
        self.jobs.rollback(key)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])


PEACH_SCAN = r"""
import json, sqlite3, sys
from pathlib import Path
from peach import scan
from support.ledger import fresh_ledger
root, phase = Path(sys.argv[1]), sys.argv[2]
db = fresh_ledger(root) if phase == "before" else root / "ledger.db"
prefix = r"R:\media"
scan.scan_location(db, "local", prefix, declared_roots={"local": (prefix,)},
                   mounts={"local": (root / "media",)}, windows=False)
with sqlite3.connect(db) as conn:
    asset, = conn.execute("SELECT id,path,size FROM asset WHERE medium='video' AND disposal IS NULL").fetchall()
    assert asset[1] == prefix + r"\DEMO-036\DEMO-036.mp4"
    assert asset[2] == (root / "media/DEMO-036/DEMO-036.mp4").stat().st_size
    if phase == "before":
        conn.execute("UPDATE asset SET play_count=3,last_played='2026-01-01' WHERE id=?", (asset[0],))
        conn.execute("INSERT INTO activity_event(asset_id,profile_id,kind,occurred_at,position_seconds,source) "
                     "VALUES(?,'default','play','2026-01-01',61.5,'web')", (asset[0],))
    rows = conn.execute("SELECT a.id,a.path,a.play_count,a.last_played,e.id,e.asset_id,e.position_seconds "
                        "FROM asset a JOIN activity_event e ON a.id=e.asset_id WHERE a.medium='video'").fetchall()
    assert len(rows) == 1 and rows[0][2:4] == (3, '2026-01-01') and rows[0][-1] == 61.5
    print(json.dumps(rows))
"""


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--fixture-day":
        daily_process(Path(sys.argv[2]), int(sys.argv[3]))
    else:
        unittest.main()
