"""Offline end-to-end daily replacement with real local media and a fixture provider."""
from contextlib import ExitStack, contextmanager
from dataclasses import replace as replace_fields
from datetime import datetime, timedelta, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import main_video
import queue_store
import replace_chinese as rc
import replace_cn_install as installer
import replace_cn_job as scheduler
from src import replace_cn_cloud as cloud
from src.replace_cn_handoff import HANDOFF_FIELDS
from src.weekly import chinese_forum
from test_replace_cn_cloud import CODE, HASH, MAGNET, Offline115, fixture_settings


def owner(info, uid, gid):
    values = {key: getattr(info, key) for key in dir(info) if key.startswith("st_")}
    return SimpleNamespace(**dict(values, st_uid=uid, st_gid=gid))


class DailyReplacement(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        media = tempfile.TemporaryDirectory()
        cls.addClassCleanup(media.cleanup)
        cls.videos = Path(media.name)
        for name, color in (("old", "red"), ("new", "green")):
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                            f"color=c={color}:s=48x32:r=2", "-t", "1", "-c:v", "mpeg4",
                            str(cls.videos / (name + ".mp4"))], check=True)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.library, self.guard, self.work, self.state, self.install_work, self.install_state, provider = (
            self.root / name for name in ("media", "db", "work", "state", "install-work", "install-state", "service"))
        for path in (self.library, self.guard, self.work, self.state, self.install_work, self.install_state, provider):
            path.mkdir(mode=0o700)
        self.work.chmod(0o750)
        self.done = self.install_state / "done"
        self.done.mkdir(mode=0o755)
        for name, value in {"queue_state.json": "[]", "queue.json": "[]", "chinese_pending.json": "{}",
                            "download_queue.txt": "", "current_download.txt": "",
                            "replace-cn.owner": "standalone-v1\n"}.items():
            (self.guard / name).write_text(value)
        self.target = self.add_original(CODE)
        self.sidecar = self.target.with_suffix(".jpg")
        self.sidecar.write_bytes(b"keep this image")
        self.folder_time = 1600000011111111111
        self.file_time = 1600000001234567890
        os.utime(self.target, ns=(self.file_time, self.file_time))
        os.utime(self.target.parent, ns=(self.folder_time, self.folder_time))
        self.service = Offline115(provider)
        shutil.copyfile(self.videos / "new.mp4", provider / "new-file")
        self.old_sha, self.new_sha = cloud.digest(self.target), cloud.digest(provider / "new-file")
        self.old_signature = cloud.signature(self.target)
        self.settings = ExitStack()
        self.addCleanup(self.settings.close)
        self.settings_fixture = self.settings.enter_context(fixture_settings(self.root))
        self.settings.enter_context(patch.dict(os.environ, {"REPLACE_CN_GUARD": str(self.guard)}))
        os.environ.pop("REPLACE_CN_SKIP_CODES_FILE", None)
        os.environ.pop("REPLACE_CN_STALL_HOURS", None)
        self.settings.enter_context(patch.object(main_video, "MAIN_VIDEO_MIN_SIZE", 100))
        real_lstat = Path.lstat

        def lstat(path):
            original = real_lstat(path)
            if any(path == root or root in path.parents for root in
                   (self.library, self.install_work, self.install_state)):
                return owner(original, 0, 0)
            return original

        self.settings.enter_context(patch.object(Path, "lstat", lstat))
        real_fstat = os.fstat

        def fstat(fd):
            info = real_fstat(fd)
            paths = self.library.iterdir() if stat.S_ISDIR(info.st_mode) else self.done.glob("*.json")
            if any((p.lstat().st_dev, p.lstat().st_ino) == (info.st_dev, info.st_ino) for p in paths):
                return owner(info, 0, 0)
            return info

        self.settings.enter_context(patch.object(os, "fstat", fstat))
        self.fetcher = self.new_fetcher()
        self.tx = self.new_installer()

    def add_original(self, code):
        folder = self.library / code
        folder.mkdir(mode=0o755)
        path = folder / f"{code}.mp4"
        shutil.copyfile(self.videos / "old.mp4", path)
        path.chmod(0o764)
        return path

    def new_fetcher(self):
        return scheduler.DailyFetch(self.library, self.state / "jobs.json", self.work, self.service, self.done, 1)

    def new_installer(self):
        return installer.DailyInstall(self.library, self.work, self.install_work, self.install_state,
                                      (os.geteuid(), os.getegid()), 1)

    @contextmanager
    def install_identity(self):
        replace = os.replace

        def across_mounts(src, dst):
            if self.install_work in Path(src).parents and self.library in Path(dst).parents:
                raise OSError(errno.EXDEV, "separate fixture mounts")
            return replace(src, dst)

        with patch.object(os, "geteuid", return_value=0), patch.object(os, "getegid", return_value=0), \
                patch.object(os, "replace", side_effect=across_mounts):
            yield

    def install(self):
        with self.install_identity():
            return self.tx.tick()

    def fetch_tick(self, *, once=True):
        with patch.object(cloud, "check_access", side_effect=AssertionError("fetch tried a library write probe")):
            return scheduler.tick(self.fetcher, self.state, once=once)

    def request_ready(self):
        self.assertEqual(self.fetch_tick(), 0)
        job = self.fetcher.records()[CODE]
        key = job["request_id"]
        self.service.publish(cloud.Receipt(key, HASH, "new-task-" + key, "complete", (self.service.item(),)))
        self.assertEqual(self.fetch_tick(once=False), 0)
        job = self.fetcher.records()[CODE]
        self.assertEqual(job["phase"], "staged")
        self.assertEqual(cloud.signature(self.target), self.old_signature)
        self.assertEqual(self.target.parent.stat().st_mtime_ns, self.folder_time)
        self.assertEqual(set(self.target.parent.iterdir()), {self.target, self.sidecar})
        return job

    def test_tick_to_install_and_finish(self):
        job = self.request_ready()
        key = job["request_id"]
        transfer = self.work / key
        record = json.loads((transfer / "handoff.json").read_text())
        self.assertEqual(set(record), HANDOFF_FIELDS | self.fetcher.handoff_fields)
        self.assertEqual(record["source"], "forum-103")
        self.assertEqual(record["companions"], [])
        self.assertEqual(record["magnet_sha256"], hashlib.sha256(MAGNET.encode()).hexdigest())
        self.assertFalse(self.fetcher.start(CODE, CODE, MAGNET, None))
        self.assertEqual(self.install(), "installed")
        self.assertEqual(cloud.digest(self.target), self.new_sha)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o764)
        self.assertEqual(self.target.stat().st_mtime_ns, self.file_time)
        self.assertEqual(self.target.parent.stat().st_mtime_ns, self.folder_time)
        self.assertEqual(self.sidecar.read_bytes(), b"keep this image")
        self.assertTrue((self.target.parent / ".av_garden_chinese").is_file())
        provenance = json.loads((self.target.parent / rc.MEDIA_PROVENANCE_FILE).read_text())["chineseMain"]
        self.assertEqual((provenance["source"], provenance["cloudFileId"]), ("forum-103", "new-file"))
        self.assertTrue(rc.dir_has_cn_video(str(self.target.parent), CODE, [self.target.name]))
        self.assertFalse((self.install_work / key / "original").exists())
        self.assertIn("backup_deleted_at", self.tx.records()[CODE])
        completion = self.done / (key + ".json")
        self.assertEqual(stat.S_IMODE(completion.stat().st_mode), 0o644)
        self.assertEqual(json.loads(completion.read_text())["sha256"], self.new_sha)
        self.assertEqual(self.fetch_tick(once=False), 0)
        self.assertFalse((transfer / "incoming.mp4").exists())
        self.assertEqual(self.fetcher.records()[CODE]["phase"], "completed")
        self.assertFalse(self.fetcher.start(CODE, CODE, MAGNET, None))
        self.assertEqual(len((self.service.root / "submissions").read_text().splitlines()), 1)

    def test_daily_limit_returns_skip_and_marks_discovery_done(self):
        second = "DEMO-037"
        self.add_original(second)
        entries = [dict(id=code, forumUrl="fixture/" + code) for code in (CODE, second)]
        with patch.object(chinese_forum, "get_list_until", return_value=entries) as listing, \
                patch.object(chinese_forum.time, "sleep"), patch.object(rc, "DAILY_PAGES", 3):
            self.assertEqual(self.fetch_tick(), 0)
            self.assertEqual(listing.call_args.kwargs["max_pages"], 3)
            self.assertEqual(self.fetch_tick(once=False), 0)
            listing.assert_called_once()
        self.assertEqual(set(self.fetcher.records()), {CODE})
        self.assertEqual(len((self.service.root / "submissions").read_text().splitlines()), 1)
        self.assertEqual(json.loads((self.state / "discovery.json").read_text())["day"], datetime.now().date().isoformat())

    def test_skip_codes_reload_before_journal_and_guard(self):
        path = self.state / "skip-codes.json"
        with patch.object(self.fetcher, "records") as records, patch.object(self.fetcher, "guard") as guard, \
                patch.object(self.service, "submit") as submit, patch.object(rc, "log") as log:
            for value in (" demo - 036 ", "demo-036UC", "demo-036-c", "demo-036v"):
                with self.subTest(value=value):
                    path.write_text(json.dumps([value]))
                    self.assertFalse(self.fetcher.start(CODE, CODE, MAGNET, None))
                    log.assert_called_with(f"skip {CODE}: on skip list")
            records.assert_not_called()
            guard.assert_not_called()
            submit.assert_not_called()
        self.assertEqual(log.call_count, 4)
        self.assertFalse(self.fetcher.journal.exists())
        self.assertEqual(list(self.work.iterdir()), [])
        path.write_text("[]")
        self.assertEqual(self.fetch_tick(), 0)
        self.assertIn(CODE, self.fetcher.records())

    def test_skip_codes_custom_path_counts_as_scan_skip(self):
        path = self.state / "selected.json"
        path.write_text(json.dumps([CODE]))
        with patch.dict(os.environ, {"REPLACE_CN_SKIP_CODES_FILE": str(path)}):
            self.assertEqual(self.fetch_tick(), 0)
        self.assertIn("skip=1", rc.log_write.call_args.args[1])
        self.assertIn("fail=0", rc.log_write.call_args.args[1])
        self.assertEqual(self.fetcher.records(), {})
        self.assertFalse((self.service.root / "submissions").exists())

    def test_missing_skip_codes_allows_submission(self):
        self.assertFalse((self.state / "skip-codes.json").exists())
        self.assertEqual(self.fetch_tick(), 0)
        self.assertEqual(set(self.fetcher.records()), {CODE})
        self.assertEqual(len((self.service.root / "submissions").read_text().splitlines()), 1)

    def test_invalid_skip_codes_refuse_submission(self):
        path = self.state / "skip-codes.json"
        for content in (b"{", b"{}", b'"DEMO-036"', b'["DEMO-036", 36]', b"\xff"):
            with self.subTest(content=content):
                path.write_bytes(content)
                with self.assertRaisesRegex(cloud.Refused, "REPLACE_CN_SKIP_CODES_FILE"):
                    self.fetcher.start(CODE, CODE, MAGNET, None)
        self.assertFalse((self.service.root / "submissions").exists())
        self.assertFalse(self.fetcher.journal.exists())
        self.assertEqual(list(self.work.iterdir()), [])

    def test_missing_receipt_at_or_before_stall_deadline(self):
        self.assertEqual(self.fetch_tick(), 0)
        jobs = self.fetcher.records()
        job = jobs[CODE]
        created = datetime.fromisoformat(job["created_at"])
        with patch.object(self.service, "status", return_value=None), \
                patch.object(scheduler, "datetime", wraps=datetime) as clock:
            for age in (timedelta(hours=5), timedelta(hours=6)):
                with self.subTest(age=age):
                    clock.now.return_value = created + age
                    self.assertEqual(self.fetcher.reconcile(rc.log), 0)
                    self.assertEqual(self.fetcher.records()[CODE], job)

    def test_running_receipt_does_not_stall(self):
        self.assertEqual(self.fetch_tick(), 0)
        jobs = self.fetcher.records()
        jobs[CODE]["created_at"] = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        self.fetcher.save(jobs)
        self.assertEqual(self.fetcher.reconcile(rc.log), 0)
        job = self.fetcher.records()[CODE]
        self.assertEqual(job["phase"], "awaiting_receipt")
        self.assertEqual(job["task_id"], "new-task-" + job["request_id"])
        self.assertNotIn("stalled_at", job)

    def test_stall_releases_same_day_limit_without_resubmitting_code(self):
        with patch.dict(os.environ, {"REPLACE_CN_STALL_HOURS": "1"}):
            self.fetcher = self.new_fetcher()
        self.assertEqual(self.fetch_tick(), 0)
        jobs = self.fetcher.records()
        first = jobs[CODE]
        now = datetime(2026, 11, 28, 15).astimezone()
        first["created_at"] = (now - timedelta(hours=2)).isoformat()
        self.fetcher.save(jobs)
        second = "DEMO-037"
        target = self.add_original(second)
        scanned = (str(target), cloud.signature(target))
        magnet = MAGNET.replace(HASH.upper(), "BD" * 20)

        with patch.object(scheduler, "datetime", wraps=datetime) as clock, \
                patch.object(self.service, "status", return_value=None) as status, patch.object(rc, "log") as log:
            clock.now.side_effect = lambda tz=None: now.astimezone(tz) if tz else now.replace(tzinfo=None)
            self.assertFalse(self.fetcher.start(second, second, magnet, scanned))
            self.assertEqual(self.fetcher.reconcile(rc.log), 0)
            self.assertEqual(self.fetcher.reconcile(rc.log), 0)
            status.assert_called_once_with(first["request_id"], HASH)
            log.assert_called_once_with(f"stalled {CODE} {first['request_id']}")
            self.assertFalse(self.fetcher.start(CODE, CODE, MAGNET, None))
            self.assertTrue(self.fetcher.start(second, second, magnet, scanned))

        jobs = self.fetcher.records()
        self.assertEqual(jobs[CODE], dict(first, phase="stalled", stalled_at=now.astimezone(timezone.utc).isoformat()))
        self.assertEqual(jobs[second]["phase"], "awaiting_receipt")
        self.assertEqual([json.loads(line)[0] for line in (self.service.root / "submissions").read_text().splitlines()],
                         [first["request_id"], jobs[second]["request_id"]])

    def test_unhealthy_server_pauses_staging_until_it_recovers(self):
        self.assertEqual(self.fetch_tick(), 0)
        key = self.fetcher.records()[CODE]["request_id"]
        self.service.publish(cloud.Receipt(key, HASH, "new-task-" + key, "complete", (self.service.item(),)))
        with patch.object(self.fetcher, "server_healthy", return_value=False), \
                patch.object(self.service, "open_file") as open_file:
            self.assertEqual(self.fetch_tick(once=False), 0)
            open_file.assert_not_called()
        self.assertEqual(self.fetcher.records()[CODE]["phase"], "awaiting_receipt")
        self.assertEqual(self.fetch_tick(once=False), 0)
        self.assertEqual(self.fetcher.records()[CODE]["phase"], "staged")

    def test_server_health_probe(self):
        import http.server
        import threading

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.path == "/ok" else 503)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            for url, expected in (("", True), (base + "/ok", True), (base + "/bad", False)):
                with self.subTest(url=url), patch.dict(os.environ, {"REPLACE_CN_HEALTH_URL": url}):
                    self.assertIs(self.fetcher.server_healthy(), expected)
        finally:
            server.shutdown()
            server.server_close()
        with patch.dict(os.environ, {"REPLACE_CN_HEALTH_URL": base + "/ok"}):
            self.assertIs(self.fetcher.server_healthy(), False)

    def test_stall_hours_must_be_positive_integer(self):
        for value in ("", "0", "-1", "1.5"):
            with self.subTest(value=value), patch.dict(os.environ, {"REPLACE_CN_STALL_HOURS": value}):
                with self.assertRaisesRegex(cloud.Refused, "REPLACE_CN_STALL_HOURS must be a positive integer"):
                    self.new_fetcher()

    def test_daily_backfill_uses_post_date_cutoff(self):
        entries = [dict(id=CODE, forumUrl="fixture/older")]
        with patch.dict(os.environ, {"REPLACE_CN_BACKFILL_SINCE": "2026-09-01"}), \
                patch.object(chinese_forum, "get_list_until", return_value=entries) as listing:
            self.assertEqual(self.fetch_tick(), 0)
            self.assertEqual(listing.call_args.kwargs["stop_date"], "2026-09-01")
            self.assertEqual(listing.call_args.kwargs["max_pages"], rc.BACKFILL_MAX_PAGES)
        self.assertEqual(len(self.fetcher.records()), 1)

    def test_invalid_backfill_date_refuses_start_and_tick(self):
        for value in ("", "2026-9-01", "2026-02-29", "yesterday"):
            with self.subTest(value=value), patch.dict(os.environ, {"REPLACE_CN_BACKFILL_SINCE": value}), \
                    patch.object(rc, "dedicated_owner") as marker:
                with self.assertRaisesRegex(cloud.Refused, "REPLACE_CN_BACKFILL_SINCE"):
                    self.fetch_tick()
                with self.assertRaisesRegex(cloud.Refused, "REPLACE_CN_BACKFILL_SINCE"):
                    scheduler.main(["--once"])
                marker.assert_not_called()

    def test_uc_markers_in_directory_and_filename(self):
        code = "JUR-792"
        for name in ("JUR-792-UC", "JUR-792UC", "489155.com@JUR-792-UC.mp4"):
            self.assertTrue(rc.has_cn_marker_for_avid(name, code), name)
        for name in ("JUR-792-U", "JUR-792U", "JUR-792-UCC"):
            self.assertFalse(rc.has_cn_marker_for_avid(name, code), name)
        original = self.add_original(code)
        uc = self.add_original(code + "UC")
        self.assertNotIn(code, rc.scan_library(self.library)["missing"])
        uc.parent.rename(self.library / (code + "-UC"))
        self.assertNotIn(code, rc.scan_library(self.library)["missing"])
        (self.library / (code + "-UC")).rename(self.root / "off-library")
        original.rename(original.with_name("489155.com@JUR-792-UC.mp4"))
        self.assertNotIn(code, rc.scan_library(self.library)["missing"])

    def test_fetch_install_and_report_deleted_companions(self):
        companion = self.add_original(CODE + "-U").parent
        (companion / "info.nfo").write_text("original sidecar")
        result = rc.scan_library(self.library)
        self.assertEqual(result["missing"][CODE]["companions"], [companion.name])
        self.assertEqual(result["ambiguous"], {})
        job = self.request_ready()
        key = job["request_id"]
        record = json.loads((self.work / key / "handoff.json").read_text())
        self.assertEqual(job["companions"], record["companions"])
        self.assertEqual(record["companions"], [{"name": companion.name, "identity": cloud.directory_identity(companion)}])
        root_time = self.library.stat().st_mtime_ns
        self.assertEqual(self.install(), "installed")
        self.assertEqual(self.library.stat().st_mtime_ns, root_time)
        self.assertEqual(cloud.digest(self.target), self.new_sha)
        self.assertFalse(companion.exists())
        row = self.tx.records()[CODE]
        self.assertLessEqual(row["backup_deleted_at"], row["companions_delete_pending_at"])
        self.assertLessEqual(row["companions_delete_pending_at"], row["companions_deleted_at"])
        self.assertEqual(row["companions_kept"], [])
        self.assertEqual(json.loads((self.done / (key + ".json")).read_text())["companions_deleted"], [companion.name])
        self.assertEqual(self.fetch_tick(once=False), 0)
        self.assertEqual(self.fetcher.records()[CODE]["phase"], "completed")

    def test_install_keeps_changed_and_unsafe_companions(self):
        changed, nested, linked, chinese = [self.add_original(prefix + CODE + "-U").parent
                                            for prefix in ("", "328", "348", "390")]
        job = self.request_ready()
        changed.rename(self.root / "old-companion")
        replacement = self.add_original(changed.name)
        (nested / "extra").mkdir()
        (linked / "link").symlink_to(self.target)
        (chinese / (CODE + "-UC.mp4")).write_bytes(b"Chinese video name")
        self.assertEqual(self.install(), "installed")
        self.assertEqual(cloud.digest(self.target), self.new_sha)
        self.assertEqual(cloud.digest(replacement), self.old_sha)
        self.assertTrue((nested / "extra").is_dir())
        self.assertTrue((linked / "link").is_symlink())
        self.assertTrue((chinese / (CODE + "-UC.mp4")).is_file())
        row = self.tx.records()[CODE]
        self.assertCountEqual(row["companions_kept"], [path.name for path in (changed, nested, linked, chinese)])
        self.assertEqual(json.loads((self.done / (job["request_id"] + ".json")).read_text())["companions_deleted"], [])

    def test_recover_after_companion_removal_before_result_is_saved(self):
        companion = self.add_original(CODE + "-U").parent
        self.request_ready()
        save = self.tx.save

        def interrupt(rows):
            if rows[CODE].get("companions_deleted"):
                raise OSError("fixture stop after rmdir")
            save(rows)

        with patch.object(self.tx, "save", side_effect=interrupt), self.assertRaises(OSError):
            self.install()
        self.assertFalse(companion.exists())
        self.assertEqual(self.tx.records()[CODE]["companion_deleting"], companion.name)
        self.assertEqual(list(self.done.iterdir()), [])
        self.tx = self.new_installer()
        self.assertEqual(self.install(), "installed")
        self.assertEqual(self.tx.records()[CODE]["companions_deleted"], [companion.name])

    def test_recover_after_interrupted_companion_unlink(self):
        companion = self.add_original(CODE + "-U").parent
        (companion / "sidecar.jpg").write_bytes(b"old sidecar")
        self.request_ready()
        unlink = os.unlink

        def interrupt(path, *, dir_fd=None):
            unlink(path, dir_fd=dir_fd)
            if dir_fd is not None:
                raise OSError("fixture stop after first companion file")

        with patch.object(os, "unlink", side_effect=interrupt), self.assertRaises(OSError):
            self.install()
        self.assertEqual(len(list(companion.iterdir())), 1)
        self.tx = self.new_installer()
        self.assertEqual(self.install(), "installed")
        self.assertFalse(companion.exists())

    def test_preexisting_handoff_without_companions_can_finish(self):
        job = self.request_ready()
        handoff = self.work / job["request_id"] / "handoff.json"
        record = json.loads(handoff.read_text())
        record.pop("companions")
        record["old_sha256"] = self.old_sha
        handoff.write_text(json.dumps(record))
        job.pop("companions")
        job["old_sha256"] = self.old_sha
        self.fetcher.save({CODE: job})
        self.assertEqual(self.fetch_tick(once=False), 0)
        self.assertEqual(self.install(), "installed")
        self.assertEqual(self.fetch_tick(once=False), 0)
        self.assertEqual(self.fetcher.records()[CODE]["phase"], "completed")

    def test_companion_queue_and_qb_path_stop_submission(self):
        companion = self.add_original(CODE + "-U")
        queue = self.guard / "download_queue.txt"
        queue.write_text(companion.parent.name + "\n")
        with patch.object(rc, "log") as logger:
            self.assertEqual(self.fetch_tick(), 1)
        self.assertTrue(any("target queued locally" in call.args[0] for call in logger.call_args_list))
        queue.write_text("")
        alias = self.root / "qb-alias"
        alias.symlink_to(companion.parent, target_is_directory=True)
        self.settings_fixture.qb_info.return_value = json.dumps([
            {"name": "other torrent", "content_path": str(alias / "unknown.mp4"), "state": "uploading"}]).encode()
        with patch.object(rc, "log") as logger:
            self.assertEqual(self.fetch_tick(), 1)
        self.assertTrue(any("qB owns this directory" in call.args[0] for call in logger.call_args_list))
        self.assertFalse((self.service.root / "submissions").exists())

    def test_library_groups_chinese_sibling_and_keeps_single_original(self):
        self.add_original(CODE + "-C")
        self.add_original(CODE + "-U")
        single = "DEMO-037"
        self.add_original(single)

        result = rc.scan_library(rc.SAVE_PATH, capture_original=True)

        self.assertEqual(result["existing_cn"], 1)
        self.assertEqual(set(result["missing"]), {single})
        self.assertEqual(result["ambiguous"], {})

    def test_ambiguous_library_sibling_skips_both_transports(self):
        sibling = CODE + "-B"
        self.add_original(sibling)
        with patch.object(rc, "log") as logger:
            result = rc.scan_library(rc.SAVE_PATH)
        self.assertEqual(result["ambiguous"], {CODE: [CODE, sibling]})
        self.assertNotIn(CODE, result["missing"])
        logger.assert_called_once()
        self.assertIn(sibling, logger.call_args.args[0])

        with patch.object(chinese_forum, "get_list_until") as listing, \
                patch.object(rc, "merge_completed_chinese"), patch.object(rc, "_add_qb_replacement") as qb_add:
            self.assertEqual(rc._scan(daily=True), 0)
            self.assertIn("skip=1", rc.log_write.call_args.args[1])
            self.assertEqual(self.fetch_tick(), 0)
            self.assertIn("skip=1", rc.log_write.call_args.args[1])
            self.assertIn("fail=0", rc.log_write.call_args.args[1])
            listing.assert_not_called()
            qb_add.assert_not_called()
        self.assertFalse((self.service.root / "submissions").exists())
        self.assertEqual(self.fetcher.records(), {})
        self.assertEqual(json.loads((self.state / "discovery.json").read_text())["day"], datetime.now().date().isoformat())

    def test_late_library_sibling_skips_at_cloud_start(self):
        def list_after_library_scan(**kwargs):
            self.add_original(CODE + "-U")
            return [dict(id=CODE, forumUrl="fixture/new")]

        with patch.object(chinese_forum, "get_list_until", side_effect=list_after_library_scan):
            self.assertEqual(self.fetch_tick(), 0)
        self.assertIn("skip=1", rc.log_write.call_args.args[1])
        self.assertIn("fail=0", rc.log_write.call_args.args[1])
        self.assertFalse((self.service.root / "submissions").exists())
        self.assertEqual(self.fetcher.records(), {})

    def test_cloud_start_refusal_classification(self):
        for refusal, result, counts in (
                (cloud.Refused("target already has Chinese video"), 0, ("skip=1", "fail=0")),
                (cloud.Refused("ambiguous selected magnet"), 1, ("skip=0", "fail=1")),
                (RuntimeError("provider error"), 1, ("skip=0", "fail=1"))):
            with self.subTest(refusal=refusal), patch.object(self.fetcher, "start", side_effect=refusal):
                self.assertEqual(self.fetch_tick(), result)
                for count in counts:
                    self.assertIn(count, rc.log_write.call_args.args[1])

    def test_installer_daily_limit_with_backlog(self):
        first = self.request_ready()
        second = "DEMO-037"
        target = self.add_original(second)
        self.fetcher.limit = 2
        self.assertTrue(self.fetcher.start(second, second, MAGNET, (str(target), cloud.signature(target))))
        key = self.fetcher.records()[second]["request_id"]
        item = replace_fields(self.service.item(), path=f"{second}-C.mp4")
        self.service.publish(cloud.Receipt(key, HASH, "new-task-" + key, "complete", (item,)))
        with patch.object(self.service, "open_file") as open_file:
            self.assertEqual(self.fetch_tick(once=False), 0)
            open_file.assert_not_called()
        self.assertEqual(self.fetcher.records()[second]["phase"], "awaiting_receipt")
        self.assertEqual(self.install(), "installed")
        with patch.object(self.service, "open_file", side_effect=lambda *_: (self.service.root / "new-file").open("rb")):
            self.assertEqual(self.fetch_tick(once=False), 0)
        self.assertEqual(self.fetcher.records()[second]["phase"], "staged")
        self.assertIsNone(self.install())
        self.assertEqual(len(list(self.done.iterdir())), 1)
        installed = self.tx.records()
        first_done = next(iter(installed.values()))
        first_done["installed_at"] = (datetime.now().astimezone() - timedelta(days=1)).isoformat()
        self.tx.save(installed)
        self.assertEqual(self.install(), "installed")
        self.assertEqual({row["request_id"] for row in self.tx.records().values()}, {first["request_id"], key})

    def test_late_qb_owner_stops_handoff(self):
        self.assertEqual(self.fetch_tick(), 0)
        key = self.fetcher.records()[CODE]["request_id"]
        self.service.publish(cloud.Receipt(key, HASH, "new-task-" + key, "complete", (self.service.item(),)))
        qb = [{"name": CODE, "content_path": str(self.target), "state": "uploading"}]
        self.settings_fixture.qb_info.return_value = json.dumps(qb).encode()
        self.assertEqual(self.fetch_tick(once=False), 1)
        self.assertFalse((self.work / key / "handoff.json").exists())
        self.assertEqual(cloud.signature(self.target), self.old_signature)

    def test_original_size_changed_since_handoff(self):
        self.request_ready()
        data = self.target.read_bytes()
        self.target.write_bytes(data + b"changed")
        os.utime(self.target, ns=(self.file_time, self.file_time))
        self.assertNotEqual(cloud.signature(self.target), self.old_signature)
        self.assertEqual(self.install(), "failed")
        self.assertEqual(self.tx.records()[CODE]["phase"], "failed")
        self.assertEqual(self.target.read_bytes(), data + b"changed")
        self.assertEqual(list(self.done.iterdir()), [])

    def test_tampered_handoff_refused_before_install(self):
        job = self.request_ready()
        path = self.work / job["request_id"] / "handoff.json"
        row = json.loads(path.read_text())
        row["path"] = "../escape.mp4"
        path.write_text(json.dumps(row))
        self.assertIsNone(self.install())
        self.assertEqual(cloud.signature(self.target), self.old_signature)
        self.assertEqual(list(self.install_work.iterdir()), [])

    def test_replaced_stage_and_changed_bytes_refused(self):
        job = self.request_ready()
        stage = self.work / job["request_id"] / "incoming.mp4"
        duplicate = stage.with_suffix(".duplicate")
        shutil.copyfile(stage, duplicate)
        duplicate.chmod(0o640)
        os.utime(duplicate, ns=(job["staged"][3], job["staged"][3]))
        os.replace(duplicate, stage)
        self.assertIsNone(self.install())
        path = stage.with_name("handoff.json")
        record = json.loads(path.read_text())
        record["staged"] = cloud.signature(stage)
        path.write_text(json.dumps(record))
        data = stage.read_bytes()
        stage.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        os.utime(stage, ns=(record["staged"][3], record["staged"][3]))
        self.assertEqual(self.install(), "failed")
        self.assertEqual(cloud.signature(self.target), self.old_signature)
        self.assertEqual(list(self.done.iterdir()), [])

    def test_daily_completes_sha1_receipt_without_probing_decoding_or_rereading_media(self):
        unexpected = AssertionError("unexpected media probe, decode or integrity pass")
        sha1 = hashlib.sha1((self.service.root / "new-file").read_bytes()).hexdigest()
        item = replace_fields(self.service.item(), sha256="", sha1=sha1)
        with patch.object(self.service, "item", return_value=item), \
                patch.object(cloud, "digest", side_effect=unexpected), \
                patch.object(cloud, "digest_stream", side_effect=unexpected), \
                patch.object(cloud, "verify_full_decode", side_effect=unexpected), \
                patch.object(self.fetcher, "validate", side_effect=unexpected), \
                patch.object(self.tx, "validate", side_effect=unexpected):
            job = self.request_ready()
            self.assertEqual(job["old_sha256"], "")
            self.assertEqual(self.install(), "installed")
            self.assertEqual(self.fetch_tick(once=False), 0)
        self.assertEqual(self.fetcher.records()[CODE]["phase"], "completed")
        self.assertEqual(cloud.digest(self.target), self.new_sha)

    def test_failed_post_swap_identity_check_restores_and_keeps_backup(self):
        companion = self.add_original(CODE + "-U")
        job = self.request_ready()
        verify_install = self.tx.verify_install

        def change_mtime_before_verification(rows, record):
            os.utime(self.target, ns=(self.file_time + 1000, self.file_time + 1000))
            verify_install(rows, record)

        with patch.object(self.tx, "verify_install", side_effect=change_mtime_before_verification):
            self.assertEqual(self.install(), "failed")
        self.assertEqual(cloud.digest(self.target), self.old_sha)
        self.assertEqual(cloud.digest(self.install_work / job["request_id"] / "original"), self.old_sha)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o764)
        self.assertEqual(self.target.stat().st_mtime_ns, self.file_time)
        self.assertEqual(self.target.parent.stat().st_mtime_ns, self.folder_time)
        self.assertEqual(set(self.target.parent.iterdir()), {self.target, self.sidecar})
        self.assertTrue((self.work / job["request_id"] / "incoming.mp4").exists())
        self.assertEqual(list(self.done.iterdir()), [])
        self.assertEqual(cloud.digest(companion), self.old_sha)
        self.assertNotIn("companions_delete_pending_at", self.tx.records()[CODE])

    def test_size_failure_immediately_after_rename_rolls_back(self):
        job = self.request_ready()
        replace = os.replace
        corrupted = False

        def corrupt_after_rename(src, dst):
            nonlocal corrupted
            replace(src, dst)
            if Path(dst) == self.target and not corrupted:
                corrupted = True
                original = self.target.stat()
                with self.target.open("ab") as stream:
                    stream.write(b"changed")
                os.utime(self.target, ns=(original.st_atime_ns, original.st_mtime_ns))

        with patch.object(os, "replace", side_effect=corrupt_after_rename):
            self.assertEqual(self.install(), "failed")
        self.assertTrue(corrupted)
        self.assertEqual(cloud.digest(self.target), self.old_sha)
        self.assertEqual(cloud.digest(self.install_work / job["request_id"] / "original"), self.old_sha)
        self.assertEqual(list(self.done.iterdir()), [])

    def test_resume_after_exchange_and_republish_done(self):
        job = self.request_ready()
        with patch.object(self.tx, "exchange_finished", side_effect=OSError("fixture stop after rename")):
            with self.assertRaises(OSError):
                self.install()
        self.assertEqual(self.tx.records()[CODE]["phase"], "installing")
        self.assertEqual(cloud.digest(self.target), self.new_sha)
        self.tx = self.new_installer()
        with patch.object(self.tx, "complete", side_effect=OSError("fixture stop before done")):
            with self.assertRaises(OSError):
                self.install()
        self.assertEqual(self.tx.records()[CODE]["phase"], "installed")
        self.assertFalse((self.install_work / job["request_id"] / "original").exists())
        self.tx = self.new_installer()
        with patch.object(cloud, "verify_full_decode", side_effect=AssertionError("terminal reinstalled")):
            self.assertEqual(self.install(), "installed")
        self.assertEqual(self.target.parent.stat().st_mtime_ns, self.folder_time)

    def test_resume_interrupted_markers_after_durable_verification(self):
        job = self.request_ready()
        with patch.object(installer, "publish_json", side_effect=OSError("fixture stop before marker")), \
                self.assertRaises(OSError):
            self.install()
        self.assertEqual(self.tx.records()[CODE]["phase"], "verified")
        self.assertTrue((self.target.parent / rc.MEDIA_PROVENANCE_FILE).exists())
        self.assertTrue((self.install_work / job["request_id"] / "original").exists())
        self.tx = self.new_installer()
        with patch.object(cloud, "verify_full_decode", side_effect=AssertionError("finished decode repeated")):
            self.assertEqual(self.install(), "installed")
        self.assertEqual(self.target.parent.stat().st_mtime_ns, self.folder_time)
        self.assertFalse((self.install_work / job["request_id"] / "original").exists())

    def test_recover_after_backup_unlink_before_terminal_journal(self):
        job = self.request_ready()
        save = self.tx.save

        def interrupt(rows):
            if rows[CODE]["phase"] == "installed":
                raise OSError("fixture stop after unlink")
            save(rows)

        with patch.object(self.tx, "save", side_effect=interrupt), self.assertRaises(OSError):
            self.install()
        checkpoint = self.tx.records()[CODE]
        self.assertEqual(checkpoint["phase"], "verified")
        self.assertIn("backup_delete_pending_at", checkpoint)
        self.assertFalse((self.install_work / job["request_id"] / "original").exists())
        self.tx = self.new_installer()
        self.assertEqual(self.install(), "installed")
        self.assertEqual(cloud.digest(self.target), self.new_sha)

    def test_group_writable_requires_root_pair_and_other_not_writable(self):
        with self.install_identity():
            self.assertEqual(cloud.check_access(self.target, self.install_work), [0, 0, 0o764])
            self.target.chmod(0o766)
            with self.assertRaises(cloud.Refused):
                cloud.check_access(self.target, self.install_work)
            with patch.object(cloud, "access_identity", return_value=[123, 0, 0o764]), \
                    self.assertRaises(cloud.Refused):
                cloud.check_access(self.target, self.install_work)

    def test_fetch_groups_require_explicit_positive_ids(self):
        env = {"REPLACE_CN_IPC_GID": "20", "REPLACE_CN_RATE_GID": "1000", "REPLACE_CN_GUARD_GID": "2000"}
        with patch.object(scheduler, "restricted_linux_process", return_value=True), \
                patch.object(os, "geteuid", return_value=10), patch.object(os, "getegid", return_value=11), \
                patch.dict(os.environ, env), patch.object(os, "getgroups", return_value=[11, 20, 1000, 2000]):
            scheduler.daily_fetch_identity()
            with patch.object(os, "getgroups", return_value=[0]), self.assertRaises(cloud.Refused):
                scheduler.daily_fetch_identity()
            with patch.dict(os.environ, {"REPLACE_CN_GUARD_GID": "0"}), self.assertRaises(cloud.Refused):
                scheduler.daily_fetch_identity()


class QueueTextMode(unittest.TestCase):
    def test_queue_and_current_atomic_writes_are_group_readable(self):
        with tempfile.TemporaryDirectory() as directory:
            for name in ("download_queue.txt", "current_download.txt"):
                path = str(Path(directory) / name)
                queue_store.write_queue(path, [CODE])
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o640)
                self.assertTrue(queue_store.clear_if_matches(path, CODE))
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o640)
                self.assertEqual(queue_store.read_queue(path), [])
            queue = str(Path(directory) / "download_queue.txt")
            for write in (lambda: queue_store.append_unique(queue, CODE),
                          lambda: queue_store.append_many_unique(queue, ["DEMO-037"]),
                          lambda: queue_store.remove_code(queue, CODE),
                          lambda: queue_store.pop_first(queue)):
                self.assertTrue(write())
                self.assertEqual(stat.S_IMODE(os.stat(queue).st_mode), 0o640)

    def test_cutover_keeps_guard_json_group_readable_after_rewrite(self):
        import heal_runner
        import queue_api

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "queue_state.json"
            pending = root / "chinese_pending.json"
            with patch.dict(os.environ, {"REPLACE_CN_GUARD_GID": "1000"}), \
                    patch.object(queue_api, "STATE_PATH", str(state)), \
                    patch.object(heal_runner, "STATE_PATH", str(state)), patch.object(rc, "PENDING_FILE", str(pending)):
                queue_api.save_state([])
                self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o640)
                queue_api.update_state(lambda rows: rows + [{"code": CODE, "status": "done"}])
                self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o640)
                heal_runner.save_json(str(state), [])
                self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o640)
                rc.save_pending({})
                self.assertEqual(stat.S_IMODE(pending.stat().st_mode), 0o640)
