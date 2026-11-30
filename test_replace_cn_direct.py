import hashlib
import io
import json
import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import launcher
import main_video
import replace_chinese as rc
from src import p115_offline
from src.replace_cn_cloud import Refused, signature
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
            patch.object(rc, "cloud_target_idle"), patch.object(rc, "qb_has_cn_avid", return_value=False),
            patch.object(rc, "avid_exists_in_system", return_value=(False, None, "")),
            patch.object(rc, "log_write"), patch.object(rc, "is_promo_video", return_value=False),
            patch.object(p115_offline, "load_config", return_value={"enabled": True, "cookies": "fixture"}),
        ):
            mocked.start()
            self.addCleanup(mocked.stop)

    def test_daily_scan_and_poll_complete_exact_request_without_deleting_original(self):
        with patch.object(p115_offline, "submit_magnet", return_value=(True, "", {})) as submit, \
                patch.object(chinese_forum, "ForumClient") as forum, \
                patch.object(chinese_forum, "get_list_until", return_value=[{"id": CODE}]) as listing, \
                patch.object(chinese_forum, "fetch_magnets_for_targets", return_value={CODE: {"magnet": MAGNET}}), \
                patch.object(rc, "merge_completed_chinese") as legacy:
            forum.return_value.ensure_safe.return_value = True
            forum.return_value.request_failed = False
            self.assertEqual(rc.main(daily=True), 0)
            self.assertEqual(listing.call_args.kwargs["max_pages"], 3)
            legacy.assert_not_called()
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
        rc.poll_direct_115()
        rc.poll_direct_115()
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

    def install_fixture(self):
        jobs = rc.direct_115_jobs()
        with patch.object(p115_offline, "submit_magnet", return_value=(True, "", {})):
            self.assertTrue(jobs.start(CODE, CODE, MAGNET, (str(self.original), signature(self.original))))
        self.client.receipt(2)
        self.assertEqual(jobs.reconcile(lambda _: None), 0)
        return jobs, jobs.records()[CODE]["request_id"]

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
