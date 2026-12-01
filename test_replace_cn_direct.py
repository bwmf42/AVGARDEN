import errno
import hashlib
import io
import json
import os
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

import launcher
import main_video
import replace_chinese as rc
from src import p115_offline
from src import replace_cn_cloud as cloud
from src.replace_cn_cloud import CloudFile, Receipt, Refused, receive, signature
from src import replace_cn_clouddrive as clouddrive
from src.replace_cn_clouddrive import Direct115Provider, Entry, Fields, grpc_frames, text_field, varint
from src import replace_cn_direct as direct
from src.weekly import chinese_forum


CODE = "DEMO-036"
HASH = "1" * 40
MAGNET = "magnet:?xt=urn:btih:" + HASH
PARENT = "/115open/replacement"
ACCOUNT = ("115open", "test")
CONTENT = b"test MP4 fixture"


def number(number, value):
    return varint(number << 3) + varint(value)


class FakeCloudDrive:
    def __init__(self):
        self.entries, self.rows = {}, []
        self.entries[PARENT] = Entry("100", "replacement", PARENT, 0, ACCOUNT, True, "")
        self.folder = ""

    def find(self, path):
        return self.entries.get(path)

    def create(self, parent, name):
        self.folder = parent + "/" + name
        self.entries[self.folder] = Entry("101", name, self.folder, 0, ACCOUNT, True, "")
        return "101"

    def children(self, path):
        return [entry for key, entry in self.entries.items() if key.rsplit("/", 1)[0] == path]

    def tasks(self, path):
        return self.rows

    def receipt(self, state, *, info_hash=HASH, content=CONTENT):
        name = CODE + "-C.mp4"
        path = self.folder + "/" + name
        self.entries[path] = Entry("102", name, path, len(content), ACCOUNT, False,
                                   hashlib.sha1(content).hexdigest())
        self.rows = [Fields(number(2, len(content)) + number(4, state) + text_field(5, info_hash)
                            + text_field(6, "102") + text_field(8, "101"))]

    @contextmanager
    def open_file(self, path, size):
        yield io.BytesIO(CONTENT)


class DirectWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.validate_video_file = rc.validate_video_file
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.library, self.work = root / "library", root / "work"
        self.library.mkdir()
        self.work.mkdir(mode=0o700)
        self.original = self.library / CODE / f"{CODE}.mp4"
        self.original.parent.mkdir()
        self.original.write_bytes(b"old version")
        self.original.chmod(0o644)
        self.old_time = self.original.stat().st_mtime_ns
        self.sidecar = self.original.with_suffix(".nfo")
        self.sidecar.write_bytes(b"old sidecar")
        self.client = FakeCloudDrive()
        self.journal = root / "chinese_115_jobs.json"
        token = root / "test-token"
        token.write_text("fixture")
        env = {"REPLACE_CN_DIRECT_115": "1", "REPLACE_CN_DIRECT_WORKSPACE": str(self.work),
               "REPLACE_CN_DIRECT_CLOUDDRIVE_TOKEN_FILE": str(token),
               "REPLACE_CN_DIRECT_CLOUDDRIVE_FOLDER": PARENT, "MEDIA_DATES_PATH": str(root / "dates.json")}
        for mocked in (
            patch.dict(os.environ, env), patch.object(rc, "SAVE_PATH", str(self.library)),
            patch.object(rc, "PENDING_FILE", str(root / "chinese_pending.json")),
            patch.object(main_video, "MAIN_VIDEO_MIN_SIZE", 1),
            patch("src.replace_cn_clouddrive.CloudDriveClient", return_value=self.client),
            patch.object(clouddrive.DownloadHealth, "check"),
            patch.object(rc, "cloud_target_idle"), patch.object(rc, "qb_has_cn_avid", return_value=False),
            patch.object(rc, "avid_exists_in_system", return_value=(False, None, "")),
            patch.object(rc, "log_write"), patch.object(rc, "is_promo_video", return_value=False),
            patch.object(rc, "validate_video_file", return_value=True),
            patch.object(p115_offline, "load_config", return_value={"enabled": True, "cookies": "fixture"}),
        ):
            mocked.start()
            self.addCleanup(mocked.stop)

    def test_daily_scan_and_poll_complete_exact_request_without_deleting_original(self):
        with patch.object(p115_offline, "submit_magnet", return_value=(True, "", {})) as submit, \
                patch.object(chinese_forum, "ForumClient") as forum, \
                patch.object(chinese_forum, "get_list_until", return_value=[{"id": CODE}]) as listing, \
                patch.object(chinese_forum, "fetch_magnets_for_targets", return_value={CODE: {"magnet": MAGNET}}), \
                patch.object(rc, "merge_completed_chinese") as legacy, \
                patch.object(rc, "_refill_weekly_gaps") as refill, \
                patch.object(rc, "update_weekly_magnet") as update_weekly:
            forum.return_value.ensure_safe.return_value = True
            forum.return_value.request_failed = False
            self.assertEqual(rc.main(daily=True), 0)
            self.assertEqual(listing.call_args.kwargs["max_pages"], 3)
            legacy.assert_called_once_with(sweep=False)
            refill.assert_called_once_with()
            update_weekly.assert_called_once_with(CODE, MAGNET)
        submit.assert_called_once()
        self.assertEqual(submit.call_args.args, (MAGNET,))
        self.assertEqual(submit.call_args.kwargs["expected_dir_id"], 101)
        self.assertEqual(submit.call_args.kwargs["save_path"], self.client.folder[len("/115open"):])
        active = json.loads(self.journal.read_text())[CODE]
        self.assertEqual(active["phase"], "awaiting_receipt")
        self.client.receipt(1)
        rc.poll_direct_115()
        self.assertEqual(self.original.read_bytes(), b"old version")
        self.client.receipt(2)
        with patch("src.replace_cn_cloud.verify_full_decode") as decode:
            rc.poll_direct_115()
        decode.assert_not_called()
        rc.poll_direct_115()
        rc.validate_video_file.assert_called_once()
        jobs = json.loads(self.journal.read_text())
        self.assertEqual(jobs[CODE]["phase"], "installed")
        self.assertEqual(self.original.read_bytes(), CONTENT)
        self.assertEqual(self.original.stat().st_mtime_ns, self.old_time)
        self.assertEqual((self.work / active["request_id"] / "original").read_bytes(), b"old version")
        self.assertEqual(self.sidecar.read_bytes(), b"old sidecar")
        self.assertTrue((self.original.parent / ".av_garden_chinese").is_file())
        self.assertFalse(rc.direct_115_jobs().admit_request(jobs))
        transaction = rc.direct_115_jobs()
        self.assertEqual(transaction.rollback(active["request_id"]), "rolled_back")
        self.assertEqual(transaction.rollback(active["request_id"]), "rolled_back")
        self.assertEqual(self.original.read_bytes(), b"old version")
        self.assertEqual(self.original.stat().st_mtime_ns, self.old_time)
        self.assertEqual(self.sidecar.read_bytes(), b"old sidecar")
        for name in direct.SIDECARS:
            self.assertFalse((self.original.parent / name).exists())

    def start_fixture(self):
        jobs = rc.direct_115_jobs()
        with patch.object(p115_offline, "submit_magnet", return_value=(True, "", {})):
            self.assertTrue(jobs.start(CODE, CODE, MAGNET, (str(self.original), signature(self.original))))
        self.client.receipt(2)
        return jobs, jobs.records()[CODE]["request_id"]

    def install_fixture(self):
        jobs, key = self.start_fixture()
        self.assertEqual(jobs.reconcile(lambda _: None), 0)
        return jobs, key

    def test_daily_maintenance_runs_even_when_no_candidate_or_adapter_is_missing(self):
        self.original.unlink()
        with patch.object(rc, "merge_completed_chinese") as merge, \
                patch.object(rc, "_refill_weekly_gaps") as refill, \
                patch.object(chinese_forum, "ForumClient") as forum:
            self.assertEqual(rc.main(daily=True), 0)
            forum.assert_not_called()
            with patch.object(rc, "direct_115_jobs", side_effect=Refused("no credential")), self.assertRaises(Refused):
                rc.main(daily=True)
        self.assertEqual(merge.call_count, 2)
        self.assertEqual(refill.call_count, 2)

    def test_rollback_command_works_without_cloud_configuration_and_checks_workflow(self):
        jobs, key = self.install_fixture()
        with patch.dict(os.environ, {"REPLACE_CN_DIRECT_115": "0", "REPLACE_CN_DIRECT_CLOUDDRIVE_TOKEN_FILE": ""}), \
                patch.object(clouddrive, "CloudDriveClient") as client, redirect_stdout(io.StringIO()) as output:
            with self.assertRaisesRegex(ValueError, "require separately authorized restoration"):
                rc.cli(["--rollback-115", key])
            self.assertEqual(rc.cli(["--rollback-direct-115", key]), 0)
            self.assertEqual(rc.cli(["--rollback-direct-115", key]), 0)
            client.assert_not_called()
        self.assertEqual(output.getvalue().splitlines(), ["rolled_back", "rolled_back"])
        self.assertEqual(self.original.read_bytes(), b"old version")
        records = jobs.records()
        records[CODE].pop("workflow")
        jobs.save(records)
        with self.assertRaisesRegex(Refused, "workflow mismatch"):
            rc.cli(["--rollback-direct-115", key])

    def assert_blocked_without_redownload(self, reason):
        logs = []
        with patch.object(self.client, "open_file", wraps=self.client.open_file) as opened:
            self.assertEqual(rc.direct_115_jobs().reconcile(logs.append), 1)
            for _ in range(2):
                self.assertEqual(rc.direct_115_jobs().reconcile(logs.append), 0)
            opened.assert_called_once()
        job = rc.direct_115_jobs().records()[CODE]
        self.assertEqual(job["phase"], "blocked")
        self.assertEqual(job["blocked_reason"], reason)
        self.assertIn("blocked_at", job)
        self.assertEqual(len(logs), 1)
        self.assertIn("blocked: " + reason, logs[0])
        self.assertTrue((self.work / job["request_id"] / "incoming.mp4").is_file())

    def test_staged_probe_failure_blocks_without_redownload(self):
        self.start_fixture()
        with patch.object(rc, "validate_video_file", return_value=False):
            self.assert_blocked_without_redownload("local main video validation failed")
        self.assertEqual(self.original.read_bytes(), b"old version")

    def test_foreign_sidecar_blocks_without_redownload(self):
        self.start_fixture()
        foreign = {"data": "", "access": [os.geteuid() + 1, os.getegid(), 0o644], "mtime_ns": 0}
        with patch.object(direct, "snapshot_sidecar", return_value=foreign):
            self.assert_blocked_without_redownload("replacement sidecar owner or group cannot be preserved")
        self.assertEqual(self.original.read_bytes(), b"old version")

    def test_original_changed_during_backup_blocks_without_redownload(self):
        self.start_fixture()
        copy = direct.DirectReplacements.backup_reader

        def change_original(transaction, source):
            self.original.write_bytes(b"new version")
            changed_time = self.old_time + 1_000_000_000
            os.utime(self.original, ns=(changed_time, changed_time))
            return copy(transaction, source)

        with patch.object(direct.DirectReplacements, "backup_reader", change_original):
            self.assert_blocked_without_redownload("original changed during backup")
        self.assertEqual(self.original.read_bytes(), b"new version")

    def test_backup_health_pause_reuses_download_on_next_poll(self):
        original = b"x" * (2 * 1024 * 1024)
        self.original.write_bytes(original)
        self.old_time = self.original.stat().st_mtime_ns
        jobs, key = self.start_fixture()
        work = self.work / key
        clock = [0.0]
        logs = []

        def sleep(delay):
            clock[0] += delay

        pause = clouddrive.ServerUnhealthy("paused direct 115 transfer: Server health probe failed")
        calls = [0]

        def check_health():
            calls[0] += 1
            if calls[0] == 3:
                raise pause

        with patch.object(self.client, "open_file", wraps=self.client.open_file) as opened, \
                patch.object(clouddrive.DownloadHealth, "check", side_effect=check_health) as probes, \
                patch.object(clouddrive, "HEALTH_INTERVAL", 0.2), \
                patch.object(clouddrive, "DOWNLOAD_BYTES_PER_SECOND", 4 * 1024 * 1024), \
                patch.object(clouddrive.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(clouddrive.time, "sleep", side_effect=sleep):
            self.assertEqual(jobs.reconcile(logs.append), 1)
            self.assertEqual(probes.call_count, 3)
            self.assertAlmostEqual(clock[0] - len(CONTENT) / (4 * 1024 * 1024), 0.25)
            checkpoint = jobs.records()[CODE]
            self.assertEqual(checkpoint["phase"], "downloaded")
            self.assertEqual(checkpoint["staged"], signature(work / "incoming.mp4"))
            self.assertFalse((work / ".copying").exists())
            self.assertFalse((work / "original").exists())
            self.assertEqual(self.original.read_bytes(), original)
            self.assertIn("Server health probe failed", logs[-1])
            self.assertEqual(rc.direct_115_jobs().reconcile(logs.append), 0)
            opened.assert_called_once()
        installed = jobs.records()[CODE]
        self.assertEqual(installed["phase"], "installed")
        self.assertEqual(installed["backup_sha256"], hashlib.sha256(original).hexdigest())
        self.assertEqual(installed["installed_sha1"], hashlib.sha1(CONTENT).hexdigest())
        self.assertEqual((work / "original").read_bytes(), original)
        self.assertEqual(self.original.read_bytes(), CONTENT)
        self.assertEqual(self.original.stat().st_mtime_ns, self.old_time)

    def _cross_mount_replace(self):
        real_replace = os.replace

        def replace(src, dst, *args, **kwargs):
            if Path(src).parent != Path(dst).parent:
                raise OSError(errno.EXDEV, "synthetic cross-mount")
            return real_replace(src, dst, *args, **kwargs)

        return replace

    def test_swap_copy_health_pause_cleans_slot_resumes_and_paces_rollback(self):
        old_bytes = b"old version"
        new_bytes = b"n" * (2 * 1024 * 1024)
        jobs = rc.direct_115_jobs()
        with patch.object(p115_offline, "submit_magnet", return_value=(True, "", {})):
            self.assertTrue(jobs.start(CODE, CODE, MAGNET, (str(self.original), signature(self.original))))
        key = jobs.records()[CODE]["request_id"]
        work = self.work / key
        slot = self.original.with_name(f"._avgarden-{key}-local_install.part")
        self.client.receipt(2, content=new_bytes)
        clock = [0.0]
        logs = []
        stage = ["before_swap"]
        swap_probes = [0]
        pause = clouddrive.ServerUnhealthy("paused direct 115 transfer: Server health probe failed")
        real_backup_reader = direct.DirectReplacements.backup_reader
        real_swap_reader = direct.DirectReplacements.swap_reader
        backup_calls = [0]
        swap_calls = []

        def sleep(delay):
            clock[0] += delay

        def check_health():
            if stage[0] == "in_swap":
                swap_probes[0] += 1
                if swap_probes[0] == 2:
                    stage[0] = "recovered"
                    raise pause

        def track_backup(tx, source):
            backup_calls[0] += 1
            return real_backup_reader(tx, source)

        def track_swap(tx, source, *, restore=False):
            swap_calls.append(restore)
            if not restore and stage[0] == "before_swap":
                stage[0] = "in_swap"
            return real_swap_reader(tx, source, restore=restore)

        @contextmanager
        def open_new(path, size):
            yield io.BytesIO(new_bytes)

        with patch.object(self.client, "open_file", side_effect=open_new) as opened, \
                patch.object(cloud.os, "replace", side_effect=self._cross_mount_replace()), \
                patch.object(direct.DirectReplacements, "backup_reader", track_backup), \
                patch.object(direct.DirectReplacements, "swap_reader", track_swap), \
                patch.object(clouddrive.DownloadHealth, "check", side_effect=check_health) as probes, \
                patch.object(clouddrive, "HEALTH_INTERVAL", 0.2), \
                patch.object(clouddrive, "DOWNLOAD_BYTES_PER_SECOND", 4 * 1024 * 1024), \
                patch.object(clouddrive.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(clouddrive.time, "sleep", side_effect=sleep):
            self.assertEqual(jobs.reconcile(logs.append), 1)
            self.assertEqual(swap_probes[0], 2)
            self.assertEqual(swap_calls, [False])
            self.assertEqual(backup_calls[0], 1)
            self.assertFalse(slot.exists())
            checkpoint = jobs.records()[CODE]
            self.assertEqual(checkpoint["phase"], "installing")
            self.assertEqual(checkpoint["backup_sha256"], hashlib.sha256(old_bytes).hexdigest())
            self.assertEqual(self.original.read_bytes(), old_bytes)
            self.assertTrue((work / "incoming.mp4").is_file())
            self.assertTrue((work / "original").is_file())
            self.assertIn("Server health probe failed", logs[-1])

            self.assertEqual(rc.direct_115_jobs().reconcile(logs.append), 0)
            opened.assert_called_once()
            self.assertEqual(backup_calls[0], 1)
            self.assertEqual(swap_calls, [False, False])
            installed = jobs.records()[CODE]
            self.assertEqual(installed["phase"], "installed")
            self.assertEqual(installed["installed_sha1"], hashlib.sha1(new_bytes).hexdigest())
            self.assertEqual(self.original.read_bytes(), new_bytes)
            self.assertEqual(self.original.stat().st_mtime_ns, self.old_time)
            self.assertFalse((work / "incoming.mp4").exists())
            self.assertFalse(slot.exists())

            # Rollback across mounts works without provider/credentials and stays paced without health probes.
            probes_before_rollback = probes.call_count
            clock_before_rollback = clock[0]
            with patch.dict(os.environ, {"REPLACE_CN_DIRECT_115": "0", "REPLACE_CN_DIRECT_CLOUDDRIVE_TOKEN_FILE": ""}):
                self.assertEqual(rc.direct_115_jobs(for_rollback=True).rollback(key), "rolled_back")
            self.assertEqual(probes.call_count, probes_before_rollback)
            self.assertEqual(swap_calls, [False, False, True])
            self.assertGreater(clock[0], clock_before_rollback)
            self.assertEqual(self.original.read_bytes(), old_bytes)
            self.assertTrue((work / "original").is_file())

    def test_corrupted_backup_same_length_refuses_exchange_and_keeps_original(self):
        old_bytes = b"original media payload!" * 16
        self.original.write_bytes(old_bytes)
        self.old_time = self.original.stat().st_mtime_ns
        jobs, key = self.start_fixture()
        real_verify = direct.DirectReplacements.verify_backup

        def silently_corrupt_backup(tx, job, path, backup):
            st = backup.lstat()
            with backup.open("r+b") as handle:
                first = handle.read(1)
                handle.seek(0)
                handle.write(bytes([first[0] ^ 0xFF]))
                handle.flush()
                os.fsync(handle.fileno())
            os.utime(backup, ns=(st.st_atime_ns, st.st_mtime_ns))
            return real_verify(tx, job, path, backup)

        with patch.object(direct.DirectReplacements, "verify_backup", silently_corrupt_backup), \
                patch.object(direct.DirectReplacements, "exchange",
                             side_effect=AssertionError("exchange must not run after corrupt backup")):
            self.assert_blocked_without_redownload("backup content differs from original")
        record = jobs.records()[CODE]
        self.assertNotIn("backup_sha256", record)
        self.assertNotIn("installed_at", record)
        self.assertEqual(self.original.read_bytes(), old_bytes)
        self.assertEqual(self.original.stat().st_mtime_ns, self.old_time)
        for name in direct.SIDECARS:
            self.assertFalse((self.original.parent / name).exists())

    def test_verify_backup_health_pause_retries_from_downloaded_without_redownload(self):
        old_bytes = b"b" * (2 * 1024 * 1024)
        self.original.write_bytes(old_bytes)
        self.old_time = self.original.stat().st_mtime_ns
        jobs, key = self.start_fixture()
        work = self.work / key
        clock = [0.0]
        logs = []
        in_verify = [False]
        verify_probes = [0]
        pause = clouddrive.ServerUnhealthy("paused direct 115 transfer: Server health probe failed")
        real_verify = direct.DirectReplacements.verify_backup

        def sleep(delay):
            clock[0] += delay

        def wrap_verify(tx, job, path, backup):
            in_verify[0] = True
            try:
                return real_verify(tx, job, path, backup)
            finally:
                in_verify[0] = False

        def check_health():
            if in_verify[0]:
                verify_probes[0] += 1
                if verify_probes[0] == 2:
                    raise pause

        with patch.object(self.client, "open_file", wraps=self.client.open_file) as opened, \
                patch.object(direct.DirectReplacements, "verify_backup", wrap_verify), \
                patch.object(clouddrive.DownloadHealth, "check", side_effect=check_health), \
                patch.object(clouddrive, "HEALTH_INTERVAL", 0.2), \
                patch.object(clouddrive, "DOWNLOAD_BYTES_PER_SECOND", 4 * 1024 * 1024), \
                patch.object(clouddrive.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(clouddrive.time, "sleep", side_effect=sleep):
            self.assertEqual(jobs.reconcile(logs.append), 1)
            self.assertEqual(verify_probes[0], 2)
            checkpoint = jobs.records()[CODE]
            self.assertEqual(checkpoint["phase"], "downloaded")
            self.assertNotIn("backup_sha256", checkpoint)
            self.assertEqual(self.original.read_bytes(), old_bytes)
            self.assertTrue((work / "incoming.mp4").is_file())
            self.assertEqual(rc.direct_115_jobs().reconcile(logs.append), 0)
            opened.assert_called_once()
        installed = jobs.records()[CODE]
        self.assertEqual(installed["phase"], "installed")
        self.assertEqual(installed["backup_sha256"], hashlib.sha256(old_bytes).hexdigest())
        self.assertEqual(self.original.read_bytes(), CONTENT)

    def test_installed_sha1_mismatch_rolls_back_and_preserves_original(self):
        jobs, key = self.start_fixture()
        work = self.work / key
        logs = []
        real_verify = direct.DirectReplacements.verify_installed

        def corrupt_installed_same_sig(tx, rows, job, path):
            st = path.lstat()
            with path.open("r+b") as handle:
                first = handle.read(1)
                handle.seek(0)
                handle.write(bytes([first[0] ^ 0xFF]))
                handle.flush()
                os.fsync(handle.fileno())
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
            return real_verify(tx, rows, job, path)

        with patch.object(self.client, "open_file", wraps=self.client.open_file) as opened, \
                patch.object(cloud.os, "replace", side_effect=self._cross_mount_replace()), \
                patch.object(direct.DirectReplacements, "verify_installed", corrupt_installed_same_sig):
            self.assertEqual(jobs.reconcile(logs.append), 1)
            self.assertEqual(rc.direct_115_jobs().reconcile(logs.append), 0)
            opened.assert_called_once()
        record = jobs.records()[CODE]
        self.assertEqual(record["phase"], "rolled_back")
        self.assertEqual(record["rollback_reason"], "installed file checksum mismatch")
        self.assertIn("rolled_back_at", record)
        self.assertNotIn("installed_at", record)
        self.assertNotIn("installed_sha1", record)
        self.assertIn("rolled_back: installed file checksum mismatch", logs[0])
        self.assertEqual(self.original.read_bytes(), b"old version")
        self.assertEqual(self.original.stat().st_mtime_ns, self.old_time)
        self.assertTrue((work / "original").is_file())
        self.assertTrue((work / "incoming.mp4").is_file())
        for name in direct.SIDECARS:
            self.assertFalse((self.original.parent / name).exists())
        self.assertEqual(rc.direct_115_jobs(for_rollback=True).rollback(key), "rolled_back")

    def test_verify_installed_health_pause_retries_without_rollback_or_redownload(self):
        new_bytes = b"v" * (2 * 1024 * 1024)
        jobs = rc.direct_115_jobs()
        with patch.object(p115_offline, "submit_magnet", return_value=(True, "", {})):
            self.assertTrue(jobs.start(CODE, CODE, MAGNET, (str(self.original), signature(self.original))))
        key = jobs.records()[CODE]["request_id"]
        work = self.work / key
        self.client.receipt(2, content=new_bytes)
        clock = [0.0]
        logs = []
        in_verify = [False]
        verify_probes = [0]
        pause = clouddrive.ServerUnhealthy("paused direct 115 transfer: Server health probe failed")
        real_verify = direct.DirectReplacements.verify_installed
        real_swap_reader = direct.DirectReplacements.swap_reader
        swap_calls = [0]

        def sleep(delay):
            clock[0] += delay

        def track_swap(tx, source, *, restore=False):
            swap_calls[0] += 1
            return real_swap_reader(tx, source, restore=restore)

        def wrap_verify(tx, rows, job, path):
            in_verify[0] = True
            try:
                return real_verify(tx, rows, job, path)
            finally:
                in_verify[0] = False

        def check_health():
            if in_verify[0]:
                verify_probes[0] += 1
                if verify_probes[0] == 2:
                    raise pause

        @contextmanager
        def open_new(path, size):
            yield io.BytesIO(new_bytes)

        with patch.object(self.client, "open_file", side_effect=open_new) as opened, \
                patch.object(cloud.os, "replace", side_effect=self._cross_mount_replace()), \
                patch.object(direct.DirectReplacements, "swap_reader", track_swap), \
                patch.object(direct.DirectReplacements, "verify_installed", wrap_verify), \
                patch.object(clouddrive.DownloadHealth, "check", side_effect=check_health), \
                patch.object(clouddrive, "HEALTH_INTERVAL", 0.2), \
                patch.object(clouddrive, "DOWNLOAD_BYTES_PER_SECOND", 4 * 1024 * 1024), \
                patch.object(clouddrive.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(clouddrive.time, "sleep", side_effect=sleep):
            self.assertEqual(jobs.reconcile(logs.append), 1)
            self.assertEqual(verify_probes[0], 2)
            self.assertEqual(jobs.records()[CODE]["phase"], "installing")
            self.assertTrue((work / "incoming.mp4").is_file())
            for name in direct.SIDECARS:
                self.assertFalse((self.original.parent / name).exists())
            self.assertEqual(rc.direct_115_jobs().reconcile(logs.append), 0)
            opened.assert_called_once()
            self.assertEqual(swap_calls[0], 1)
        installed = jobs.records()[CODE]
        self.assertEqual(installed["phase"], "installed")
        self.assertEqual(installed["installed_sha1"], hashlib.sha1(new_bytes).hexdigest())
        self.assertFalse((work / "incoming.mp4").exists())
        self.assertTrue((self.original.parent / direct.MARKER).is_file())

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires ffmpeg and ffprobe")
    def test_direct_install_checks_real_video_stream_without_full_decode(self):
        video = self.work.parent / "generated.mp4"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=s=16x16:r=1",
                        "-frames:v", "1", "-c:v", "mpeg4", str(video)],
                       check=True, capture_output=True, timeout=10)
        content = video.read_bytes()
        with patch.object(rc, "validate_video_file", wraps=self.validate_video_file) as validate, \
                patch("src.replace_cn_cloud.verify_full_decode") as decode, \
                patch.object(self.client, "open_file", side_effect=lambda *_: io.BytesIO(content)), \
                patch.object(p115_offline, "submit_magnet", return_value=(True, "", {})):
            jobs = rc.direct_115_jobs()
            self.assertTrue(jobs.start(CODE, CODE, MAGNET, (str(self.original), signature(self.original))))
            self.client.receipt(2, content=content)
            self.assertEqual(jobs.reconcile(lambda _: None), 0)
        validate.assert_called_once()
        decode.assert_not_called()
        self.assertEqual(self.original.read_bytes(), content)

    def test_restores_prior_sidecars_after_interrupted_rollback(self):
        folder = self.original.parent
        for name in direct.SIDECARS:
            path = folder / name
            path.write_bytes(("original " + name + "\n").encode())
            path.chmod(0o640)
            os.utime(path, ns=(1700000000000000000, 1700000000000000000))
        original = {name: direct.snapshot_sidecar(folder / name) for name in direct.SIDECARS}
        jobs, key = self.install_fixture()
        restore = direct.restore_sidecar

        def interrupt(path, saved):
            if path.name == direct.PROVENANCE:
                raise OSError("interrupted sidecar restore")
            restore(path, saved)

        with patch.object(direct, "restore_sidecar", side_effect=interrupt), self.assertRaises(OSError):
            jobs.rollback(key)
        self.assertEqual(jobs.records()[CODE]["phase"], "rolling_back")
        self.assertEqual(self.original.read_bytes(), b"old version")
        self.assertEqual(jobs.reconcile(lambda _: None), 0)
        with patch("src.replace_cn_cloud.digest", side_effect=AssertionError("must not reread direct media")), \
                patch.object(direct, "restore_sidecar", side_effect=AssertionError("must not rewrite sidecars")):
            self.assertEqual(jobs.rollback(key), "rolled_back")
        self.assertEqual({name: direct.snapshot_sidecar(folder / name) for name in direct.SIDECARS}, original)

    def test_rollback_refuses_changed_sidecar_before_touching_video(self):
        jobs, key = self.install_fixture()
        marker = self.original.parent / direct.MARKER
        marker.write_bytes(b'{"request_id":"different"}')
        with self.assertRaisesRegex(Refused, "replacement sidecar changed"):
            jobs.rollback(key)
        self.assertEqual(self.original.read_bytes(), CONTENT)
        self.assertEqual(marker.read_bytes(), b'{"request_id":"different"}')

    def test_legacy_rollback_removes_only_sidecars_owned_by_job(self):
        jobs, key = self.install_fixture()
        records = jobs.records()
        records[CODE].pop("sidecars_before")
        jobs.save(records)
        provenance = self.original.parent / direct.PROVENANCE
        provenance.write_bytes(b'{"unrelated":true}')
        self.assertEqual(jobs.rollback(key), "rolled_back")
        self.assertEqual(provenance.read_bytes(), b'{"unrelated":true}')
        self.assertFalse((self.original.parent / direct.MARKER).exists())

    def test_wrong_hash_and_changed_bytes_never_exchange(self):
        jobs = rc.direct_115_jobs()
        before = str(self.original), signature(self.original)
        with patch.object(p115_offline, "submit_magnet", return_value=(True, "", {})):
            self.assertTrue(jobs.start(CODE, CODE, MAGNET, before))
        self.client.receipt(2, info_hash="2" * 40)
        self.assertEqual(jobs.reconcile(lambda _: None), 1)
        self.client.receipt(2, content=b"wrong file data!")
        self.assertEqual(jobs.reconcile(lambda _: None), 1)
        self.assertEqual(signature(self.original), before[1])
        self.assertEqual(jobs.records()[CODE]["phase"], "awaiting_receipt")

    def test_ambiguous_submit_is_never_retried_and_preserves_old_record(self):
        jobs = rc.direct_115_jobs()
        before = str(self.original), signature(self.original)
        with patch.object(p115_offline, "submit_magnet", return_value=(False, "", {})) as submit:
            with self.assertRaisesRegex(Refused, "submission unconfirmed"):
                jobs.start(CODE, CODE, MAGNET, before)
            self.assertFalse(jobs.start(CODE, CODE, MAGNET, before))
        submit.assert_called_once()
        rows = jobs.records()
        old = datetime.now(timezone.utc) - timedelta(days=1)
        rows[CODE]["created_at"] = old.isoformat()
        jobs.save(rows)
        self.assertFalse(jobs.admit_request(rows))
        rc.poll_direct_115()
        self.assertEqual(jobs.records()[CODE]["phase"], "stalled")
        self.assertTrue(jobs.admit_request(jobs.records()))
        self.assertFalse(jobs.start(CODE, CODE, MAGNET, before))
        self.assertEqual(self.original.read_bytes(), b"old version")

    def test_recovers_interrupted_marker_without_fetching_the_file_again(self):
        jobs = rc.direct_115_jobs()
        with patch.object(p115_offline, "submit_magnet", return_value=(True, "", {})):
            jobs.start(CODE, CODE, MAGNET, (str(self.original), signature(self.original)))
        self.client.receipt(2)
        with patch.object(rc, "write_media_provenance", side_effect=OSError("fixture interruption")):
            self.assertEqual(jobs.reconcile(lambda _: None), 1)
        self.assertEqual(jobs.records()[CODE]["phase"], "installing")
        self.assertEqual(self.original.read_bytes(), CONTENT)
        with patch.object(self.client, "open_file", side_effect=AssertionError("must not re-fetch")):
            self.assertEqual(rc.direct_115_jobs().reconcile(lambda _: None), 0)
        self.assertEqual(jobs.records()[CODE]["phase"], "installed")
        self.assertTrue((self.original.parent / ".av_garden_chinese").is_file())

    def test_disabled_poll_and_conflicting_owner(self):
        with patch.dict(os.environ, {"REPLACE_CN_DIRECT_115": "0"}), \
                patch.object(rc, "direct_115_jobs") as build:
            rc.poll_direct_115()
            build.assert_not_called()
        Path(rc.PENDING_FILE).with_name("replace-cn.owner").write_text("standalone-v1\n")
        with self.assertRaisesRegex(Refused, "owner still active"):
            rc.main(daily=True)

    def test_preexisting_folder_is_not_adopted(self):
        key = "a" * 32
        provider = Direct115Provider(self.client, PARENT, self.work)
        (self.work / key).mkdir()
        self.client.create(PARENT, "replace-" + key)
        with patch.object(p115_offline, "submit_magnet") as submit:
            with self.assertRaisesRegex(Refused, "already exists"):
                provider.submit(key, HASH, MAGNET)
            submit.assert_not_called()
        self.assertIsNone(provider.status(key, HASH))


class DirectTransportTest(unittest.TestCase):
    def test_production_pacing_does_not_accumulate_credit_during_health_probe(self):
        health = clouddrive.DownloadHealth(clouddrive.DEFAULT_HEALTH_URL, 10)
        reader = clouddrive.PacedDownload(io.BytesIO(b"x" * (1024 * 1024)), health, 0)
        clock = [15.0]

        def check():
            clock[0] += 5

        with patch.object(health, "check", side_effect=check) as probe, \
                patch.object(clouddrive.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(clouddrive.time, "sleep") as sleep:
            self.assertEqual(len(reader.read(1024 * 1024)), 1024 * 1024)
        probe.assert_called_once()
        self.assertAlmostEqual(sleep.call_args.args[0], 1 / 24)

    def test_http_transfer_is_paced_and_timeouts_close_it_until_next_attempt(self):
        content = b"x" * (2 * 1024 * 1024)
        item = CloudFile("3", CODE + ".mp4", len(content), sha1=hashlib.sha1(content).hexdigest())
        receipt = Receipt("a" * 32, HASH, "id", "complete", (item,))
        hits = {"health": 0, "download": 0}
        finish_timeout = Event()
        failed_probe = 2

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/health":
                    hits["health"] += 1
                    if hits["health"] == failed_probe:
                        finish_timeout.wait(2)
                        return
                    self.send_response(200)
                    self.end_headers()
                elif self.path == "/static/media":
                    hits["download"] += 1
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(content)))
                    self.end_headers()
                    try:
                        self.wfile.write(content)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                else:
                    self.send_error(404)

            def log_message(self, *_):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server, TemporaryDirectory() as tmp:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                origin = f"http://127.0.0.1:{server.server_port}"
                client = clouddrive.CloudDriveClient(origin, "fixture")
                stage = Path(tmp) / "incoming.mp4"
                provider = Direct115Provider(client, PARENT, stage.parent, health_url=origin + "/health",
                                             health_timeout=0.2)
                with patch.object(client, "unary", return_value=Fields(text_field(1, "/static/media"))), \
                        patch.object(provider, "status", return_value=receipt), \
                        patch.object(clouddrive, "HEALTH_INTERVAL", 0.15), \
                        patch.object(clouddrive, "DOWNLOAD_BYTES_PER_SECOND", 4 * 1024 * 1024):
                    with self.assertRaisesRegex(Refused, "Server health probe failed"):
                        with provider.open_file(receipt, item) as stream:
                            receive(stream, stage, item.size, "", item.sha1)
                    self.assertEqual(hits, {"health": 2, "download": 1})
                    self.assertFalse(stage.exists())
                    self.assertFalse(stage.with_name(".copying").exists())
                    finish_timeout.set()
                    start = time.monotonic()
                    with provider.open_file(receipt, item) as stream:
                        receive(stream, stage, item.size, "", item.sha1)
                    self.assertGreaterEqual(time.monotonic() - start, 0.49)
                    self.assertEqual(hits["download"], 2)
                    self.assertEqual(stage.read_bytes(), content)
            finally:
                finish_timeout.set()
                server.shutdown()
                thread.join()

    def test_unhealthy_server_prevents_opening_download(self):
        item = CloudFile("3", CODE + ".mp4", 1)
        receipt = Receipt("a" * 32, HASH, "id", "complete", (item,))
        client = FakeCloudDrive()
        provider = Direct115Provider(client, PARENT, Path("/tmp"))
        with patch.object(provider.health, "check", side_effect=Refused("Server health probe failed")), \
                patch.object(client, "open_file") as opened, self.assertRaisesRegex(Refused, "health probe failed"):
            with provider.open_file(receipt, item):
                self.fail("transfer started")
        opened.assert_not_called()

    def test_size_fields_and_grpc_stream_boundaries(self):
        payload = number(4, 6625999900) + text_field(1, CODE)
        frame = b"\0" + len(payload).to_bytes(4, "big") + payload
        self.assertEqual([fields.one(4, 0) for fields in grpc_frames(frame * 2)], [6625999900] * 2)
        with self.assertRaises(Refused):
            list(grpc_frames(frame[:-1]))

    def test_115_exact_destination_and_one_post(self):
        with patch.object(p115_offline, "resolve_dir_id_raw", return_value=(100, "")), \
                patch.object(p115_offline, "fetch_cloud_sign", return_value=("", "", "")), \
                patch.object(p115_offline, "_http_json", side_effect=TimeoutError), \
                patch.object(p115_offline, "load_config", return_value={}):
            ok, _, _ = p115_offline.submit_magnet(MAGNET, cookies="fixture", save_path="/testing", expected_dir_id=101)
            self.assertFalse(ok)
            p115_offline._http_json.assert_not_called()
            ok, _, _ = p115_offline.submit_magnet(MAGNET, cookies="fixture", save_path="/testing", expected_dir_id=100)
            self.assertFalse(ok)
            p115_offline._http_json.assert_called_once()

    def test_existing_watcher_polls_before_next_scan(self):
        with patch.dict(os.environ, {"REPLACE_CN_DIRECT_115": "1", "MERGE_ENABLE": "1"}), \
                patch.object(launcher, "running", True), patch.object(launcher, "log"), \
                patch.object(launcher, "merge_completed_on", return_value=True), \
                patch.object(launcher, "next_merge_target", side_effect=lambda now: now), \
                patch.object(launcher.time, "sleep", side_effect=lambda _: setattr(launcher, "running", False)), \
                patch("importlib.import_module") as imported:
            launcher.merge_watcher()
        imported.return_value.poll_direct_115.assert_called_once()
        imported.return_value.main.assert_not_called()

    def test_watcher_backs_off_after_long_poll_and_logs_only_safe_details(self):
        for error, message in ((Refused("direct 115 workspace must be private"), "workspace must be private"),
                               (ValueError("private configuration"), "ValueError")):
            with self.subTest(error=type(error).__name__):
                clock = [0]

                def poll():
                    clock[0] += 600
                    raise error

                with patch.dict(os.environ, {"REPLACE_CN_DIRECT_115": "1", "MERGE_ENABLE": "1"}), \
                        patch.object(launcher, "running", True), patch.object(launcher, "log") as log, \
                        patch.object(launcher, "next_merge_target", side_effect=lambda now: now + timedelta(minutes=1)), \
                        patch.object(launcher.time, "monotonic", side_effect=lambda: clock[0]), \
                        patch.object(launcher.time, "sleep", side_effect=lambda _: setattr(launcher, "running", False)), \
                        patch("importlib.import_module") as imported:
                    imported.return_value.poll_direct_115.side_effect = poll
                    launcher.merge_watcher()
                imported.return_value.poll_direct_115.assert_called_once()
                deferred = log.call_args_list[0].args[0]
                self.assertIn(message, deferred)
                self.assertNotIn("private configuration", deferred)
