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
from src.replace_cn_clouddrive import Direct115Provider, Entry, Fields, grpc_frames, text_field, varint, varint_field
from src import replace_cn_direct as direct
from src.weekly import chinese_forum


CODE = "DEMO-036"
HASH = "1" * 40
MAGNET = "magnet:?xt=urn:btih:" + HASH
PARENT = "/115open/replacement"
CHINESE_PARENT = "/115open/中文换版"
ACCOUNT = ("115open", "test")
CONTENT = b"test MP4 fixture"


def number(number, value):
    return varint_field(number, value)


def message_field(field_number, payload):
    return varint(field_number << 3 | 2) + varint(len(payload)) + payload


def grpc_frame(payload):
    return b"\0" + len(payload).to_bytes(4, "big") + payload


class FakeCloudDrive:
    def __init__(self, parent=PARENT, parent_id="100"):
        self.parent = parent
        self.entries, self.rows, self.submitted = {}, [], []
        self.entries[parent] = Entry(parent_id, parent.rsplit("/", 1)[1], parent, 0, ACCOUNT, True, "", True, True)
        self.folder = ""
        self.submit_error = None
        self.create_error = None

    def find(self, path):
        return self.entries.get(path)

    def create(self, parent, name):
        if self.create_error is not None:
            raise self.create_error
        self.folder = parent + "/" + name
        self.entries[self.folder] = Entry("101", name, self.folder, 0, ACCOUNT, True, "", True, True)
        return "101"

    def add_offline(self, magnet, path):
        self.submitted.append((magnet, path))
        if self.submit_error is not None:
            raise self.submit_error

    def children(self, path):
        return [entry for key, entry in self.entries.items() if key.rsplit("/", 1)[0] == path]

    def delete(self, path):
        assert not self.children(path)
        del self.entries[path]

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
            patch.object(p115_offline, "load_config",
                         side_effect=AssertionError("direct 115 must not read A/GARDEN 115 config")),
            patch.object(p115_offline, "submit_magnet",
                         side_effect=AssertionError("direct 115 must not use A/GARDEN 115 cookie")),
        ):
            mocked.start()
            self.addCleanup(mocked.stop)

    def test_daily_scan_and_poll_remove_verified_local_backup_and_retain_cloud_binding(self):
        with patch.object(chinese_forum, "ForumClient") as forum, \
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
        self.assertEqual(self.client.submitted, [(MAGNET, self.client.folder)])
        self.assertTrue(self.client.folder.startswith(PARENT + "/replace-"))
        active = json.loads(self.journal.read_text())[CODE]
        self.assertEqual(active["phase"], "awaiting_receipt")
        evidence = json.loads((self.work / active["request_id"] / "cloud-folder.json").read_text())
        self.assertEqual(evidence, {"folder": "101", "parent_id": "100", "path": self.client.folder,
                                    "account": list(ACCOUNT), "info_hash": HASH})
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
        self.assertFalse((self.work / active["request_id"]).exists())
        self.assertEqual(self.sidecar.read_bytes(), b"old sidecar")
        self.assertTrue(all((self.original.parent / name).is_file() for name in direct.SIDECARS))
        self.assertTrue(jobs[CODE]["local_cleanup_complete"])
        self.assertEqual(jobs[CODE]["cloud_folder"], evidence)
        self.assertEqual(jobs[CODE]["cloud_cleanup"], "done")
        self.assertIsNone(self.client.find(self.client.folder))
        self.assertFalse(rc.direct_115_jobs().admit_request(jobs))
        with self.assertRaisesRegex(Refused, "backup released"):
            rc.direct_115_jobs().rollback(active["request_id"])
        self.assertEqual(rc.direct_115_jobs().records()[CODE]["phase"], "installed")

    def start_fixture(self):
        jobs = rc.direct_115_jobs()
        self.assertTrue(jobs.start(CODE, CODE, MAGNET, (str(self.original), signature(self.original))))
        self.client.receipt(2)
        return jobs, jobs.records()[CODE]["request_id"]

    def install_legacy_fixture(self):
        jobs, key = self.start_fixture()
        records = jobs.records()
        del records[CODE]["cleanup_after_install"]
        jobs.save(records)
        self.assertEqual(jobs.reconcile(lambda _: None), 0)
        return jobs, key

    def test_cleanup_resumes_after_interrupted_unlink_and_after_rmdir(self):
        jobs, key = self.start_fixture()
        work = self.work / key
        unlink = Path.unlink
        def fail_backup(path, *args, **kwargs):
            if path == work / "original":
                raise OSError("interrupted")
            return unlink(path, *args, **kwargs)
        with patch.object(cloud.os, "replace", side_effect=self._cross_mount_replace()), \
                patch.object(Path, "unlink", fail_backup):
            self.assertEqual(jobs.reconcile(lambda _: None), 1)
        checkpoint = jobs.records()
        self.assertEqual(checkpoint[CODE]["phase"], "cleaning")
        self.assertTrue((work / "original").is_file())
        self.assertFalse((work / "cloud-folder.json").exists())
        self.assertEqual(jobs.reconcile(lambda _: None), 0)
        self.assertFalse(work.exists())
        jobs.save(checkpoint)  # crash after rmdir and before final journal save
        self.assertEqual(jobs.reconcile(lambda _: None), 0)
        self.assertTrue(jobs.records()[CODE]["local_cleanup_complete"])

    def test_cleanup_preserves_backup_on_extra_entry_or_replaced_evidence(self):
        jobs, key = self.start_fixture()
        work = self.work / key
        extra = work / "unrelated"
        extra.touch()
        self.assertEqual(jobs.reconcile(lambda _: None), 1)
        backup = work / "original"
        self.assertEqual(backup.read_bytes(), b"old version")
        self.assertTrue(extra.exists())
        extra.unlink()
        evidence = work / "cloud-folder.json"
        evidence.unlink()
        evidence.symlink_to(self.original)
        self.assertEqual(jobs.reconcile(lambda _: None), 1)
        self.assertTrue(evidence.is_symlink())
        self.assertEqual(backup.read_bytes(), b"old version")

    def test_changed_installed_bytes_on_cleanup_retry_preserve_backup(self):
        jobs, key = self.start_fixture()
        work = self.work / key
        extra = work / "unrelated"
        extra.touch()
        self.assertEqual(jobs.reconcile(lambda _: None), 1)
        extra.unlink()
        st = self.original.stat()
        self.original.write_bytes(b"x" * st.st_size)
        os.utime(self.original, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(jobs.reconcile(lambda _: None), 1)
        self.assertEqual((work / "original").read_bytes(), b"old version")

    def test_wrong_provenance_after_mark_blocks_cleanup(self):
        jobs, key = self.start_fixture()
        publish = jobs.mark_installed
        def change_size(path, job):
            publish(path, job)
            record = path.parent / direct.PROVENANCE
            row = json.loads(record.read_bytes())
            row["chineseMain"]["size"] += 1
            record.write_text(json.dumps(row))
        jobs.mark_installed = change_size
        self.assertEqual(jobs.reconcile(lambda _: None), 1)
        self.assertEqual(jobs.records()[CODE]["phase"], "blocked")
        self.assertEqual((self.work / key / "original").read_bytes(), b"old version")

    def test_cloud_cleanup_removes_bound_tree_bottom_up_and_preserves_sibling(self):
        jobs, key = self.start_fixture()
        root = self.client.folder
        video = self.client.entries.pop(root + "/" + CODE + "-C.mp4")
        nested = root + "/collection"
        self.client.entries[nested] = Entry("201", "collection", nested, 0, ACCOUNT, True, "")
        target = nested + "/" + video.name
        self.client.entries[target] = Entry(video.id, video.name, target, video.size, ACCOUNT, False, video.sha1)
        extra = nested + "/readme.txt"
        self.client.entries[extra] = Entry("202", "readme.txt", extra, 4, ACCOUNT, False, "")
        sibling = PARENT + "/unrelated"
        self.client.entries[sibling] = Entry("203", "unrelated", sibling, 0, ACCOUNT, True, "")
        self.client.rows = [Fields(number(2, video.size + 4) + number(4, 2) + text_field(5, HASH)
                                   + text_field(6, "201") + text_field(8, "101"))]
        with patch.object(self.client, "delete", wraps=self.client.delete) as deleted:
            self.assertEqual(jobs.reconcile(lambda _: None), 0)
        paths = [call.args[0] for call in deleted.call_args_list]
        self.assertEqual(set(paths[:2]), {target, extra})
        self.assertEqual(paths[2:], [nested, root])
        self.assertIsNotNone(self.client.find(sibling))
        self.assertTrue(self.client.rows)  # removing the offline task was never requested
        self.assertFalse((self.work / key).exists())

    def test_cloud_cleanup_blocks_mismatched_tree_folder_account_and_task(self):
        jobs, key = self.start_fixture()
        root, original_find = self.client.folder, self.client.find
        with patch.object(jobs.provider, "cleanup", side_effect=Refused("pause")):
            self.assertEqual(jobs.reconcile(lambda _: None), 1)
        foreign = Entry("301", "foreign", root + "/foreign", 2, ACCOUNT, False, "")
        self.client.entries[foreign.path] = foreign
        with patch.object(self.client, "delete", wraps=self.client.delete) as deleted:
            self.assertEqual(jobs.reconcile(lambda _: None), 1)
            del self.client.entries[foreign.path]
            for location, replacement in (
                (PARENT, Entry("other", "replacement", PARENT, 0, ACCOUNT, True, "")),
                (root, Entry("other", root.split("/")[-1], root, 0, ACCOUNT, True, "")),
                (root, Entry("101", root.split("/")[-1], root, 0, ("115open","foreign"), True, "")),
                (root, Entry("101", root.split("/")[-1], PARENT + "/different", 0, ACCOUNT, True, "")),
            ):
                with self.subTest(location=location), patch.object(self.client, "find",
                        side_effect=lambda path: replacement if path == location else original_find(path)):
                    self.assertEqual(jobs.reconcile(lambda _: None), 1)
            self.client.rows = []
            self.assertEqual(jobs.reconcile(lambda _: None), 1)
            deleted.assert_not_called()
        self.assertEqual((self.work / key / "original").read_bytes(), b"old version")

    def test_cloud_ambiguous_delete_resumes_only_for_persisted_intent(self):
        jobs, key = self.start_fixture()
        removed = []
        real_delete = self.client.delete
        def lost_reply(path):
            removed.append(path)
            real_delete(path)
            raise Refused("reply lost")
        with patch.object(self.client, "delete", side_effect=lost_reply):
            self.assertEqual(jobs.reconcile(lambda _: None), 1)
        self.assertTrue((self.work / key / "original").is_file())
        self.assertEqual(len(removed), 1)
        with patch.object(self.client, "delete", wraps=real_delete) as deleted:
            self.assertEqual(jobs.reconcile(lambda _: None), 0)
            deleted.assert_called_once_with(self.client.folder)
        self.assertFalse((self.work / key).exists())

    def test_cloud_delete_permission_failure_preserves_evidence_and_original(self):
        jobs, key = self.start_fixture()
        with patch.object(self.client, "delete", side_effect=Refused("permission denied")):
            self.assertEqual(jobs.reconcile(lambda _: None), 1)
        self.assertIsNotNone(self.client.find(self.client.folder))
        self.assertTrue((self.work / key / "cloud-folder.json").is_file())
        self.assertEqual((self.work / key / "original").read_bytes(), b"old version")
        self.assertEqual(jobs.records()[CODE]["phase"], "cleaning")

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
        jobs, key = self.install_legacy_fixture()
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
        self.assertFalse(work.exists())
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
        self.assertTrue(jobs.start(CODE, CODE, MAGNET, (str(self.original), signature(self.original))))
        # Jobs admitted by the previous version retain their manual rollback behavior.
        records = jobs.records()
        del records[CODE]["cleanup_after_install"]
        jobs.save(records)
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
                patch.object(self.client, "open_file", side_effect=lambda *_: io.BytesIO(content)):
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
        jobs, key = self.install_legacy_fixture()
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
        jobs, key = self.install_legacy_fixture()
        marker = self.original.parent / direct.MARKER
        marker.write_bytes(b'{"request_id":"different"}')
        with self.assertRaisesRegex(Refused, "replacement sidecar changed"):
            jobs.rollback(key)
        self.assertEqual(self.original.read_bytes(), CONTENT)
        self.assertEqual(marker.read_bytes(), b'{"request_id":"different"}')

    def test_legacy_rollback_removes_only_sidecars_owned_by_job(self):
        jobs, key = self.install_legacy_fixture()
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
        self.client.submit_error = Refused("CloudDrive2 115 submission unconfirmed")
        with self.assertRaisesRegex(Refused, "submission unconfirmed"):
            jobs.start(CODE, CODE, MAGNET, before)
        self.assertFalse(jobs.start(CODE, CODE, MAGNET, before))
        self.assertEqual(len(self.client.submitted), 1)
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
        with self.assertRaisesRegex(Refused, "already exists"):
            provider.submit(key, HASH, MAGNET)
        self.assertEqual(self.client.submitted, [])
        self.assertIsNone(provider.status(key, HASH))

    def test_direct_submit_module_has_no_p115_dependency_and_supports_chinese_parent(self):
        self.assertFalse(hasattr(clouddrive, "p115_offline"))
        cn_client = FakeCloudDrive(parent=CHINESE_PARENT, parent_id="3574925522758534917")
        with patch.dict(os.environ, {"REPLACE_CN_DIRECT_CLOUDDRIVE_FOLDER": CHINESE_PARENT}), \
                patch("src.replace_cn_clouddrive.CloudDriveClient", return_value=cn_client), \
                patch.object(chinese_forum, "ForumClient") as forum, \
                patch.object(chinese_forum, "get_list_until", return_value=[{"id": CODE}]), \
                patch.object(chinese_forum, "fetch_magnets_for_targets", return_value={CODE: {"magnet": MAGNET}}), \
                patch.object(rc, "merge_completed_chinese"), \
                patch.object(rc, "_refill_weekly_gaps"), \
                patch.object(rc, "update_weekly_magnet"):
            forum.return_value.ensure_safe.return_value = True
            forum.return_value.request_failed = False
            self.assertEqual(rc.main(daily=True), 0)
            active = json.loads(self.journal.read_text())[CODE]
            expected_folder = f"{CHINESE_PARENT}/replace-{active['request_id']}"
            self.assertEqual(cn_client.submitted, [(MAGNET, expected_folder)])
            evidence = json.loads((self.work / active["request_id"] / "cloud-folder.json").read_text(encoding="utf-8"))
            self.assertEqual(evidence, {"folder": "101", "parent_id": "3574925522758534917", "path": expected_folder,
                                        "account": list(ACCOUNT), "info_hash": HASH})
            cn_client.receipt(2)
            rc.poll_direct_115()
        self.assertEqual(json.loads(self.journal.read_text())[CODE]["phase"], "installed")
        self.assertEqual(self.original.read_bytes(), CONTENT)

    def test_submit_transport_failure_keeps_evidence_for_poll_recovery_without_resubmit(self):
        jobs = rc.direct_115_jobs()
        before = str(self.original), signature(self.original)
        self.client.submit_error = Refused("CloudDrive2 RPC transport failed")
        with self.assertRaisesRegex(Refused, "RPC transport failed"):
            jobs.start(CODE, CODE, MAGNET, before)
        key = jobs.records()[CODE]["request_id"]
        self.assertTrue((self.work / key / "cloud-folder.json").is_file())
        self.assertFalse(jobs.start(CODE, CODE, MAGNET, before))
        self.assertEqual(len(self.client.submitted), 1)
        self.client.submit_error = None
        self.client.receipt(2)
        rc.poll_direct_115()
        self.assertEqual(jobs.records()[CODE]["phase"], "installed")
        self.assertEqual(len(self.client.submitted), 1)
        self.assertEqual(self.original.read_bytes(), CONTENT)

    def test_submit_create_folder_failure_does_not_write_evidence_or_submit_offline(self):
        key = "b" * 32
        (self.work / key).mkdir()
        provider = Direct115Provider(self.client, PARENT, self.work)
        self.client.create_error = Refused("CloudDrive2 could not reserve the 115 folder")
        with self.assertRaisesRegex(Refused, "could not reserve"):
            provider.submit(key, HASH, MAGNET)
        self.assertEqual(self.client.submitted, [])
        self.assertFalse((self.work / key / "cloud-folder.json").exists())
        self.assertIsNone(provider.status(key, HASH))

    def test_submit_rejects_unconfirmed_non_empty_or_capability_missing_new_folder(self):
        cases = (
            ("missing_after_create", "not confirmed", lambda c, p: c.entries.pop(p)),
            ("id_mismatch", "not confirmed", lambda c, p: c.entries.__setitem__(
                p, Entry("999", p.rsplit("/", 1)[1], p, 0, ACCOUNT, True, "", True, True))),
            ("non_decimal_id", "not confirmed", lambda c, p: c.entries.__setitem__(
                p, Entry("not-digits", p.rsplit("/", 1)[1], p, 0, ACCOUNT, True, "", True, True))),
            ("no_offline_download", "not confirmed", lambda c, p: c.entries.__setitem__(
                p, Entry("101", p.rsplit("/", 1)[1], p, 0, ACCOUNT, True, "", False, True))),
            ("no_manage_offline", "not confirmed", lambda c, p: c.entries.__setitem__(
                p, Entry("101", p.rsplit("/", 1)[1], p, 0, ACCOUNT, True, "", True, False))),
            ("non_empty_children", "not empty", lambda c, p: c.entries.__setitem__(
                p + "/extra.mp4", Entry("202", "extra.mp4", p + "/extra.mp4", 1, ACCOUNT, False, ""))),
            ("non_empty_tasks", "not empty", lambda c, p: c.rows.append(
                Fields(number(4, 1) + text_field(5, HASH) + text_field(8, "101")))),
        )
        for index, (label, expected_error, mutate) in enumerate(cases):
            with self.subTest(case=label):
                key = f"{index + 1:032x}"
                (self.work / key).mkdir()
                client = FakeCloudDrive()
                real_create = client.create

                def create_and_mutate(parent, name):
                    fid = real_create(parent, name)
                    mutate(client, parent + "/" + name)
                    return fid if label != "non_decimal_id" else "not-digits"

                provider = Direct115Provider(client, PARENT, self.work)
                with patch.object(client, "create", side_effect=create_and_mutate):
                    with self.assertRaisesRegex(Refused, expected_error):
                        provider.submit(key, HASH, MAGNET)
                self.assertEqual(client.submitted, [])
                self.assertFalse((self.work / key / "cloud-folder.json").exists())

    def test_submit_rejects_malformed_or_newline_injected_magnet_before_rpc(self):
        key = "c" * 32
        (self.work / key).mkdir()
        provider = Direct115Provider(self.client, PARENT, self.work)
        bad_inputs = (
            (HASH, MAGNET + "\nmagnet:?xt=urn:btih:" + "2" * 40),
            (HASH, MAGNET + "\r\nmagnet:?xt=urn:btih:" + "2" * 40),
            (HASH, MAGNET + " trailing"),
            (HASH, "https://example.com/file.torrent"),
            (HASH, MAGNET + "&xt=urn:btih:" + "2" * 40),
            ("2" * 40, MAGNET),
            ("not-hex", MAGNET),
        )
        with patch.object(self.client, "find", wraps=self.client.find) as find, \
                patch.object(self.client, "children", wraps=self.client.children) as children, \
                patch.object(self.client, "create", wraps=self.client.create) as create, \
                patch.object(self.client, "add_offline", wraps=self.client.add_offline) as add_offline:
            for bad_hash, bad_magnet in bad_inputs:
                with self.subTest(magnet=repr(bad_magnet), info_hash=bad_hash):
                    with self.assertRaisesRegex(Refused, "invalid direct 115 magnet"):
                        provider.submit(key, bad_hash, bad_magnet)
            find.assert_not_called()
            children.assert_not_called()
            create.assert_not_called()
            add_offline.assert_not_called()
        self.assertFalse((self.work / key / "cloud-folder.json").exists())

    def test_duplicate_submit_blocked_locally_remotely_and_by_daily_limit(self):
        # 1. Local cloud-folder.json already exists -> fail fast before any remote RPC.
        key = "d" * 32
        (self.work / key).mkdir()
        evidence = self.work / key / "cloud-folder.json"
        evidence.write_text('{"folder":"101"}', encoding="utf-8")
        provider = Direct115Provider(self.client, PARENT, self.work)
        with patch.object(self.client, "find") as find, \
                patch.object(self.client, "children") as children, \
                patch.object(self.client, "create") as create, \
                patch.object(self.client, "add_offline") as add_offline:
            with self.assertRaisesRegex(Refused, "already exists"):
                provider.submit(key, HASH, MAGNET)
            find.assert_not_called()
            children.assert_not_called()
            create.assert_not_called()
            add_offline.assert_not_called()

        # 2. Case-insensitive remote child collision -> blocked before create/add_offline.
        key2 = "e" * 32
        (self.work / key2).mkdir()
        upper_name = "REPLACE-" + key2.upper()
        self.client.entries[PARENT + "/" + upper_name] = Entry(
            "199", upper_name, PARENT + "/" + upper_name, 0, ACCOUNT, True, "", True, True
        )
        with patch.object(self.client, "create", wraps=self.client.create) as create:
            with self.assertRaisesRegex(Refused, "already exists"):
                provider.submit(key2, HASH, MAGNET)
            create.assert_not_called()
        self.assertEqual(self.client.submitted, [])
        self.assertFalse((self.work / key2 / "cloud-folder.json").exists())

        # 3. Second code on the same day blocked by daily admission limit.
        other_code = "DEMO-037"
        other_original = self.library / other_code / f"{other_code}.mp4"
        other_original.parent.mkdir()
        other_original.write_bytes(b"other old")
        jobs = rc.direct_115_jobs()
        self.assertTrue(jobs.start(CODE, CODE, MAGNET, (str(self.original), signature(self.original))))
        self.assertFalse(jobs.start(other_code, other_code, "magnet:?xt=urn:btih:" + "2" * 40,
                                    (str(other_original), signature(other_original))))
        self.assertEqual(len(self.client.submitted), 1)

    def test_missing_or_unavailable_parent_directory_refuses_before_remote_write(self):
        bad_parents = (
            ("missing_parent", None),
            ("parent_is_file", Entry("100", "中文换版", CHINESE_PARENT, 12, ACCOUNT, False, "", True, True)),
            ("wrong_cloud", Entry("100", "中文换版", CHINESE_PARENT, 0, ("pikpak", "test"), True, "", True, True)),
            ("empty_account_user", Entry("100", "中文换版", CHINESE_PARENT, 0, ("115open", ""), True, "", True, True)),
            ("empty_parent_id", Entry("", "中文换版", CHINESE_PARENT, 0, ACCOUNT, True, "", True, True)),
            ("wrong_parent_path", Entry("100", "中文换版", "/115open/other", 0, ACCOUNT, True, "", True, True)),
            ("wrong_parent_name", Entry("100", "other", CHINESE_PARENT, 0, ACCOUNT, True, "", True, True)),
            ("cannot_offline_download", Entry("100", "中文换版", CHINESE_PARENT, 0, ACCOUNT, True, "", False, True)),
            ("cannot_manage_offline", Entry("100", "中文换版", CHINESE_PARENT, 0, ACCOUNT, True, "", True, False)),
        )
        for index, (label, entry) in enumerate(bad_parents):
            with self.subTest(case=label):
                key = f"{index + 100:032x}"
                (self.work / key).mkdir()
                client = FakeCloudDrive(parent=CHINESE_PARENT)
                if entry is None:
                    client.entries.pop(CHINESE_PARENT)
                else:
                    client.entries[CHINESE_PARENT] = entry
                provider = Direct115Provider(client, CHINESE_PARENT, self.work)
                with patch.object(client, "children") as children, \
                        patch.object(client, "create") as create, \
                        patch.object(client, "add_offline") as add_offline:
                    with self.assertRaisesRegex(Refused, "CloudDrive2 115 parent unavailable"):
                        provider.submit(key, HASH, MAGNET)
                    children.assert_not_called()
                    create.assert_not_called()
                    add_offline.assert_not_called()
                self.assertFalse((self.work / key / "cloud-folder.json").exists())

        for bad_config in ("", "/", "/115open", "/115open/中文换版/", "/115open/../艾薇",
                           "/115open/a\\b", "/115open/a\nb", "/115open/a\x7fb"):
            with self.subTest(bad_parent_config=repr(bad_config)):
                with self.assertRaisesRegex(Refused, "dedicated CloudDrive2 115 directory"):
                    Direct115Provider(self.client, bad_config, self.work)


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

    def _run_stubbed_rpc(self, action, *, response_body=b"", status=200, grpc_status=b"0", perform_error=None):
        import curl_cffi

        recorded = {}

        class FakeCurl:
            def setopt(self, option, value):
                recorded[option] = value

            def perform(self):
                if perform_error is not None:
                    raise perform_error
                if response_body:
                    recorded[curl_cffi.CurlOpt.WRITEFUNCTION](response_body)
                if grpc_status is not None:
                    recorded[curl_cffi.CurlOpt.HEADERDATA].write(
                        b"HTTP/2 200\r\ncontent-type: application/grpc\r\ngrpc-status: " + grpc_status + b"\r\n"
                    )

            def getinfo(self, info):
                if info == curl_cffi.CurlInfo.RESPONSE_CODE:
                    return status
                return 0

            def close(self):
                recorded["closed"] = True

        with patch.object(curl_cffi, "Curl", side_effect=FakeCurl):
            result = action()
        return result, recorded

    def test_clouddrive_delete_uses_only_normal_single_path_rpc(self):
        import curl_cffi
        client = clouddrive.CloudDriveClient("http://127.0.0.1:19798", "fixture")
        path = CHINESE_PARENT + "/replace-" + "a" * 32 + "/member.mp4"
        _, sent = self._run_stubbed_rpc(lambda: client.delete(path), response_body=grpc_frame(number(1, 1)))
        self.assertTrue(sent[curl_cffi.CurlOpt.URL].endswith("/DeleteFile"))
        self.assertEqual(sent[curl_cffi.CurlOpt.POSTFIELDS], grpc_frame(text_field(1, path)))
        for payload in (number(1, 0), number(1, 1) + text_field(2, "rejected")):
            with self.assertRaisesRegex(Refused, "deletion unconfirmed"):
                self._run_stubbed_rpc(lambda: client.delete(path), response_body=grpc_frame(payload))

    def test_clouddrive_add_offline_wire_format_utf8_and_failures_without_credential_leak(self):
        import curl_cffi

        token = "secret-token-fixture"
        client = clouddrive.CloudDriveClient("http://127.0.0.1:19798", token)
        folder = CHINESE_PARENT + "/replace-" + "a" * 32
        ok_body = grpc_frame(number(1, 1))
        _, recorded = self._run_stubbed_rpc(lambda: client.add_offline(MAGNET, folder), response_body=ok_body)
        self.assertTrue(recorded["closed"])
        self.assertEqual(recorded[curl_cffi.CurlOpt.URL],
                         "http://127.0.0.1:19798/clouddrive.CloudDriveFileSrv/AddOfflineFiles")
        self.assertEqual(recorded[curl_cffi.CurlOpt.HTTP_VERSION], curl_cffi.CurlHttpVersion.V2_PRIOR_KNOWLEDGE)
        self.assertEqual(recorded[curl_cffi.CurlOpt.PROXY], "")
        self.assertEqual(recorded[curl_cffi.CurlOpt.TIMEOUT], 30)
        self.assertEqual(recorded[curl_cffi.CurlOpt.POST], 1)
        self.assertEqual(recorded[curl_cffi.CurlOpt.HTTPHEADER], [
            b"content-type: application/grpc",
            b"te: trailers",
            ("authorization: Bearer " + token).encode("ascii"),
        ])
        expected_payload = text_field(1, MAGNET) + text_field(2, folder) + b"\x18\x0a"
        expected_frame = grpc_frame(expected_payload)
        self.assertEqual(recorded[curl_cffi.CurlOpt.POSTFIELDS], expected_frame)
        self.assertEqual(recorded[curl_cffi.CurlOpt.POSTFIELDSIZE], len(expected_frame))
        decoded = next(grpc_frames(recorded[curl_cffi.CurlOpt.POSTFIELDS]))
        self.assertEqual(decoded.text(1), MAGNET)
        self.assertEqual(decoded.text(2), folder)
        self.assertEqual(decoded.one(3, 0), clouddrive.CHECK_FOLDER_AFTER_SECS)

        # Success with optional resultFilePaths (field 3) also accepted.
        ok_with_paths = grpc_frame(number(1, 1) + text_field(3, folder + "/file.mp4"))
        self._run_stubbed_rpc(lambda: client.add_offline(MAGNET, folder), response_body=ok_with_paths)

        # Failure modes: duplicate 10008, empty/false result, warning/error with success=True,
        # gRPC status errors (including NOT_FOUND=5), and transport errors.
        duplicate_msg = "code: 10008, 任务已存在，请勿输入重复的链接地址"
        failure_cases = (
            ("duplicate_10008", grpc_frame(number(1, 0) + text_field(2, duplicate_msg)), b"0", None,
             "CloudDrive2 115 submission unconfirmed"),
            ("empty_false_result", grpc_frame(b""), b"0", None,
             "CloudDrive2 115 submission unconfirmed"),
            ("success_with_error_message", grpc_frame(number(1, 1) + text_field(2, "error " + token)), b"0", None,
             "CloudDrive2 115 submission unconfirmed"),
            ("grpc_permission_denied", b"", b"7", None,
             "CloudDrive2 RPC rejected or incomplete"),
            ("grpc_not_found_not_swallowed", b"", b"5", None,
             "CloudDrive2 RPC rejected or incomplete"),
            ("grpc_unauthenticated", b"", b"16", None,
             "CloudDrive2 RPC rejected or incomplete"),
            ("transport_timeout", b"", None, RuntimeError("connect failed Bearer " + token),
             "CloudDrive2 RPC transport failed"),
        )
        for label, body, grpc_status, err, expected in failure_cases:
            with self.subTest(case=label):
                with self.assertRaises(Refused) as ctx:
                    self._run_stubbed_rpc(lambda: client.add_offline(MAGNET, folder),
                                          response_body=body, grpc_status=grpc_status, perform_error=err)
                self.assertEqual(str(ctx.exception), expected)
                self.assertNotIn(token, str(ctx.exception))
                self.assertNotIn("10008", str(ctx.exception))
                self.assertNotIn("任务已存在", str(ctx.exception))

        # Validation rejects newline injection or invalid paths before opening Curl.
        with patch.object(curl_cffi, "Curl", side_effect=AssertionError("must not invoke Curl")):
            for bad_magnet in (MAGNET + "\n" + MAGNET, "http://example.com/a.torrent"):
                with self.assertRaisesRegex(Refused, "invalid CloudDrive2 offline magnet"):
                    client.add_offline(bad_magnet, folder)
            for bad_path in ("", "/", "/115open", "/115open/中文换版/", "/115open/../艾薇", "/115open/a\nb"):
                with self.assertRaisesRegex(Refused, "invalid CloudDrive2 offline destination"):
                    client.add_offline(MAGNET, bad_path)

    def test_clouddrive_find_capabilities_missing_and_create_error_message(self):
        client = clouddrive.CloudDriveClient("http://127.0.0.1:19798", "fixture-token")
        cloud_api = text_field(1, "115open") + text_field(2, "account-user")
        folder_bytes = (
            text_field(1, "3574925522758534917")
            + text_field(2, "中文换版")
            + text_field(3, CHINESE_PARENT)
            + message_field(9, cloud_api)
            + number(30, 1)
            + number(66, 1)
            + number(75, 1)
        )
        entry, recorded = self._run_stubbed_rpc(lambda: client.find(CHINESE_PARENT),
                                                response_body=grpc_frame(folder_bytes))
        import curl_cffi
        find_req = next(grpc_frames(recorded[curl_cffi.CurlOpt.POSTFIELDS]))
        self.assertEqual(find_req.text(1), "/115open")
        self.assertEqual(find_req.text(2), "中文换版")
        self.assertEqual(entry.id, "3574925522758534917")
        self.assertEqual(entry.name, "中文换版")
        self.assertEqual(entry.path, CHINESE_PARENT)
        self.assertEqual(entry.account, ("115open", "account-user"))
        self.assertTrue(entry.is_directory)
        self.assertTrue(entry.can_offline_download)
        self.assertTrue(entry.can_manage_offline)

        # Omitted fields 66 and 75 default to False.
        without_caps = (
            text_field(1, "3574925522758534917")
            + text_field(2, "中文换版")
            + text_field(3, CHINESE_PARENT)
            + message_field(9, cloud_api)
            + number(30, 1)
        )
        entry_no_caps, _ = self._run_stubbed_rpc(lambda: client.find(CHINESE_PARENT),
                                                 response_body=grpc_frame(without_caps))
        self.assertFalse(entry_no_caps.can_offline_download)
        self.assertFalse(entry_no_caps.can_manage_offline)

        # gRPC NOT_FOUND (5) maps cleanly to None for missing parent directory.
        missing_entry, _ = self._run_stubbed_rpc(lambda: client.find(CHINESE_PARENT),
                                                 response_body=b"", grpc_status=b"5")
        self.assertIsNone(missing_entry)

        # CreateFolder succeeds only when result.success == 1 and result.errorMessage == "".
        created_ok = grpc_frame(
            message_field(1, text_field(1, "3574925522758534999"))
            + message_field(2, number(1, 1))
        )
        fid, _ = self._run_stubbed_rpc(lambda: client.create(CHINESE_PARENT, "replace-" + "a" * 32),
                                       response_body=created_ok)
        self.assertEqual(fid, "3574925522758534999")

        for bad_result in (number(1, 0) + text_field(2, "permission denied"),
                           number(1, 1) + text_field(2, "unexpected error")):
            bad_frame = grpc_frame(
                message_field(1, text_field(1, "3574925522758534999"))
                + message_field(2, bad_result)
            )
            with self.assertRaisesRegex(Refused, "could not reserve the 115 folder"):
                self._run_stubbed_rpc(lambda: client.create(CHINESE_PARENT, "replace-" + "a" * 32),
                                      response_body=bad_frame)
