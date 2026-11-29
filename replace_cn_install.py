"""Offline installer for the daily 115 Chinese replacement service."""
import argparse
from datetime import datetime, timezone
import errno
import os
from pathlib import Path
import re
import shutil
import stat
import time

import replace_chinese as rc
from src import replace_cn_cloud as cloud
from src.replace_cn_cloud import require
from src.replace_cn_handoff import (DAILY_HANDOFF_FIELDS, HANDOFF_FIELDS, env_positive, local_day,
                                    open_transfer, preserve_sample_folder, publish_json, read_completion,
                                    verify_companions, verify_daily_path)
from src.replace_cn_sample import install_identity, installer_lock, private_directory
from video_id import normalize_local_video_id


def validate_handoff(record, request):
    fields = HANDOFF_FIELDS | DAILY_HANDOFF_FIELDS
    require(type(record) is dict and record.keys() in (fields, fields - {"companions"})
            and record["request_id"] == request and record["source"] == "forum-103",
            "invalid daily handoff fields")
    verify_daily_path(record["path"], record["code"], record["folder"])
    verify_companions(record.get("companions", []), record["code"], record["folder"])
    for key, length in (("original", 4), ("directory", 5), ("access", 3), ("staged", 4)):
        data = record[key]
        require(type(data) is list and len(data) == length and all(type(i) is int for i in data),
                "invalid handoff file identity")
    require(record["original"][2] > 0 and record["staged"][2] > 0, "invalid handoff video length")
    access = record["access"]
    require(access[:2] == [0, 0] and 0 <= access[2] <= 0o777 and not access[2] & 0o002,
            "invalid original permissions")
    for key, length in (("old_sha256", 64), ("info_hash", 40), ("magnet_sha256", 64)):
        value = record[key]
        require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]+", value) and len(value) == length,
                "invalid handoff source digest")
    item = record["file"]
    require(type(item) is dict and item.keys() <= {"file_id", "path", "size", "sha256", "sha1"}
            and {"file_id", "path", "size"} <= item.keys()
            and all(isinstance(item[key], str) for key in item.keys() - {"size"})
            and all(not item.get(key) or re.fullmatch(r"[0-9a-f]+", item[key]) and len(item[key]) == length
                    for key, length in (("sha256", 64), ("sha1", 40))), "invalid handoff file")
    return record["old_sha256"], record["info_hash"]


class DailyInstall(cloud.CloudReplacements):
    preserve_folder = staticmethod(preserve_sample_folder)
    keep_rollback_copy = True
    pending_phases = ("importing", "installing", "verifying", "rolling_back", "verified")

    def __init__(self, library, handoff, work, state, owner, limit):
        super().__init__(library, state / "jobs.json", self.guard_target, rc.validate_video_file,
                         is_promo=rc.is_promo_video, workspace=work)
        self.handoff, self.done, self.owner, self.limit = handoff, state / "done", owner, limit

    def guard_target(self, code, folder):
        # The fetcher checked the live queue and qB before handoff. Exchange
        # below rechecks the bound path even if a corrupt install cannot be listed.
        require(normalize_local_video_id(folder) == code, "target directory changed")

    def destination(self, job):
        path = self.library / job["path"]
        require(job["library"] == str(self.library) and path == path.resolve()
                and cloud.directory_identity(path.parent) == job["directory"], "recorded directory changed")
        return path

    def transfer(self, key):
        return open_transfer(self.handoff / key, *self.owner, lambda row: validate_handoff(row, key))

    def verify_original(self, job):
        path = self.destination(job)
        require(self.job_original(job) == path
                and cloud.signature(path) == job["original"] and cloud.access_identity(path) == job["access"]
                and cloud.digest(path) == job["old_sha256"] and cloud.signature(path) == job["original"]
                and cloud.access_identity(path) == job["access"], "original changed since handoff")
        require(not rc.dir_has_cn_video(str(path.parent), job["folder"], [path.name], job["code"]),
                "target already has Chinese video")
        return path

    def import_stage(self, rows, job, stream, item):
        self.verify_original(job)
        work = self.workspace_for(job)
        if "work_identity" not in job:
            work.mkdir(mode=0o700, exist_ok=True)
            private_directory(work)
            job["work_identity"] = cloud.directory_identity(work)[:2]
            cloud.sync_dir(work.parent)
            self.save(rows)
        private_directory(work)
        stage = work / "incoming.mp4"
        if shutil.disk_usage(work).free < item.size + job["original"][2]:
            raise OSError(errno.ENOSPC, "installation space unavailable")
        cloud.receive(stream, stage, item.size, job["received_sha256"], item.sha1)
        require(cloud.stat_signature(os.fstat(stream.fileno())) == job["handoff"]["staged"],
                "staged file changed during import")
        path = self.verify_original(job)
        before, folder = path.stat(), path.parent.stat()
        os.utime(stage, ns=(before.st_atime_ns, before.st_mtime_ns))
        job["folder_times"] = [folder.st_atime_ns, folder.st_mtime_ns]
        self.prepare_install(rows, job)

    def restore_directory_time(self, job):
        path = self.destination(job).parent
        os.utime(path, ns=tuple(job["folder_times"]), follow_symlinks=False)
        cloud.sync_dir(path)

    def exchange_finished(self, rows, job, restore):
        if restore:
            self.restore_directory_time(job)
            job.update(phase="failed", failed_at=datetime.now(timezone.utc).isoformat())
        else:
            job["phase"] = "verifying"
        self.save(rows)

    def exchange(self, rows, job):
        try:
            super().exchange(rows, job)
        except cloud.Refused:
            if job["phase"] != "installing":
                raise
            path = self.destination(job)
            actual = cloud.signature(path)
            installed = job.get("local_install", job["staged"])
            if actual[:2] != installed[:2] or (actual == installed and cloud.digest(path) == job["received_sha256"]):
                raise
            self.rollback_failed_install(rows, job)

    def rollback_failed_install(self, rows, job):
        path = self.destination(job)
        current = cloud.signature(path)
        installed = job.get("local_install", job["staged"])
        require(current[:2] == installed[:2], "cannot roll back an unknown target")
        job.update(phase="rolling_back", rollback_from=[current, cloud.digest(path)])
        self.save(rows)
        self.exchange(rows, job)

    def verify_install(self, rows, job):
        path = self.destination(job)
        expected = job.get("local_install", job["staged"])
        try:
            require(cloud.signature(path) == expected and cloud.digest(path) == job["received_sha256"],
                    "installed video identity or digest changed")
            require(self.validate(str(path)), "installed video validation failed")
            cloud.verify_full_decode(path)
        except Exception as exc:
            rc.log(f"115 install {job['request_id']}: {str(exc) if isinstance(exc, cloud.Refused) else type(exc).__name__}")
            self.rollback_failed_install(rows, job)
            return
        job["phase"] = "verified"
        self.save(rows)

    def finalize(self, rows, job):
        path = self.destination(job)
        backup = self.workspace_for(job) / "original"
        backup_exists = os.path.lexists(backup)
        if backup_exists:
            require(cloud.signature(backup) == job["backup"] and cloud.digest(backup) == job["old_sha256"],
                    "original backup changed")
        else:
            require("backup_delete_pending_at" in job, "original backup missing before deletion intent")
        expected = job.get("local_install", job["staged"])
        require(cloud.signature(path) == expected and cloud.digest(path) == job["received_sha256"],
                "target changed before marking")
        with self.preserve_folder(path.parent):
            item = job["file"]
            rc.write_media_provenance(path.parent, job["code"], job["info_hash"],
                                      {"name": item["path"], "file_id": item["file_id"],
                                       "task_id": job["handoff"]["task_id"]}, path)
            publish_json(path.parent / ".av_garden_chinese", {"request_id": job["request_id"]}, 0o644)
            require(rc.dir_has_cn_video(str(path.parent), job["folder"], [path.name], job["code"]),
                    "Chinese marker not recognized")
        self.restore_directory_time(job)
        if "backup_delete_pending_at" not in job:
            job["backup_delete_pending_at"] = datetime.now(timezone.utc).isoformat()
            self.save(rows)
        require(cloud.signature(path) == expected and cloud.digest(path) == job["received_sha256"]
                and cloud.signature(path) == expected, "target changed before backup deletion")
        if backup_exists:
            backup.unlink()
        cloud.sync_dir(backup.parent)
        now = datetime.now(timezone.utc).isoformat()
        job.update(phase="installed", installed_at=now, backup_deleted_at=now)
        self.save(rows)

    def remove_companion(self, rows, job, row):
        name = row["name"]
        path = self.library / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            cloud.sync_dir(self.library)
            return job.get("companion_deleting") == name
        if not stat.S_ISDIR(info.st_mode) or cloud.stat_directory_identity(info) != row["identity"]:
            return False
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                return False
            raise
        try:
            if cloud.stat_directory_identity(os.fstat(fd)) != row["identity"]:
                return False
            files = {entry: os.stat(entry, dir_fd=fd, follow_symlinks=False) for entry in os.listdir(fd)}
            if any(not stat.S_ISREG(item.st_mode) for item in files.values()):
                return False
            if rc.dir_has_cn_video(str(path), name, [entry for entry in files if rc.is_video_filename(entry)],
                                   job["code"]):
                return False
            if job.get("companion_deleting") != name:
                job["companion_deleting"] = name
                self.save(rows)
            if set(os.listdir(fd)) != files.keys():
                return False
            with self.preserve_folder(self.library):
                for entry, expected in files.items():
                    current = os.stat(entry, dir_fd=fd, follow_symlinks=False)
                    if (cloud.directory_identity(path) != row["identity"] or not stat.S_ISREG(current.st_mode)
                            or cloud.stat_signature(current) != cloud.stat_signature(expected)
                            or cloud.stat_directory_identity(current) != cloud.stat_directory_identity(expected)):
                        return False
                    os.unlink(entry, dir_fd=fd)
                os.fsync(fd)
                if cloud.directory_identity(path) != row["identity"] or os.listdir(fd):
                    return False
                path.rmdir()
            cloud.sync_dir(self.library)
            return True
        finally:
            os.close(fd)

    def cleanup_companions(self, rows, job):
        companions = job.get("companions", [])
        if not companions or "companions_deleted_at" in job:
            return
        verify_companions(companions, job["code"], job["folder"])
        path = self.destination(job)
        require(cloud.signature(path) == job.get("local_install", job["staged"])
                and cloud.digest(path) == job["received_sha256"]
                and rc.dir_has_cn_video(str(path.parent), job["folder"], [path.name], job["code"]),
                "installed Chinese video changed before companion deletion")
        if "companions_delete_pending_at" not in job:
            job["companions_delete_pending_at"] = datetime.now(timezone.utc).isoformat()
            self.save(rows)
        deleted = job.setdefault("companions_deleted", [])
        kept = job.setdefault("companions_kept", [])
        for row in companions:
            name = row["name"]
            if name in deleted or name in kept:
                continue
            if self.remove_companion(rows, job, row):
                deleted.append(name)
            else:
                kept.append(name)
                rc.log(f"115 install {job['request_id']}: kept companion {name} (missing, changed or unsafe)")
            job.pop("companion_deleting", None)
            self.save(rows)
        job["companions_deleted_at"] = datetime.now(timezone.utc).isoformat()
        self.save(rows)

    def complete(self, rows, job):
        self.cleanup_companions(rows, job)
        path = self.done / (job["request_id"] + ".json")
        if read_completion(path, job) is None:
            publish_json(path, dict(request_id=job["request_id"], code=job["code"],
                                    sha256=job["received_sha256"], installed_at=job["installed_at"],
                                    companions_deleted=job.get("companions_deleted", [])), 0o644)

    def advance(self, rows, job):
        if job["phase"] == "importing":
            try:
                with self.transfer(job["request_id"]) as (record, stream, item):
                    require(job["handoff"] == record, "handoff changed since installation reservation")
                    self.import_stage(rows, job, stream, item)
            except cloud.Refused as exc:
                if job["phase"] != "importing":
                    raise
                job.update(phase="failed", failed_at=datetime.now(timezone.utc).isoformat())
                self.save(rows)
                rc.log(f"115 install {job['request_id']}: {exc}")
                return
        if job["phase"] == "installing":
            path = self.destination(job)
            if cloud.signature(path) == job["original"]:
                self.verify_original(job)
                with self.transfer(job["request_id"]) as (record, stream, _):
                    require(job["handoff"] == record and cloud.digest_stream(stream) == job["received_sha256"],
                            "handoff changed since installation reservation")
            self.exchange(rows, job)
        if job["phase"] == "rolling_back":
            self.exchange(rows, job)
        if job["phase"] == "verifying":
            self.verify_install(rows, job)
        if job["phase"] == "verified":
            self.finalize(rows, job)
        if job["phase"] == "installed":
            self.complete(rows, job)

    def tick(self):
        with installer_lock(self.journal.parent, shared=False):
            rows = self.records()
            for job in rows.values():
                if job["phase"] in self.pending_phases:
                    self.advance(rows, job)
                    return job["phase"]
                if job["phase"] == "installed" and not os.path.lexists(self.done / (job["request_id"] + ".json")):
                    self.complete(rows, job)
                    return "installed"
            today = datetime.now().date()
            if sum(job["phase"] == "installed" and local_day(job["installed_at"]) == today
                   for job in rows.values()) >= self.limit:
                return None
            for path in sorted(self.handoff.iterdir()):
                key = path.name
                if not re.fullmatch(r"[0-9a-f]{32}", key) or not os.path.lexists(path / "handoff.json"):
                    continue
                try:
                    with self.transfer(key) as (record, _, _):
                        code = record["code"]
                        if code in rows:
                            continue
                        job = dict(record, handoff=record, phase="importing", library=str(self.library),
                                   workspace=str(self.workspace), transport="115")
                        require(not os.path.lexists(self.workspace / key), "unexpected existing install workspace")
                except (ValueError, OSError, TypeError, KeyError) as exc:
                    rc.log(f"115 install {key}: {str(exc) if isinstance(exc, cloud.Refused) else type(exc).__name__}")
                    continue
                rows[code] = job
                self.save(rows)
                self.advance(rows, job)
                return job["phase"]
            return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    paths = tuple(Path(os.environ.get(key, default)) for key, default in (
        ("SAVE_PATH", "/data"), ("REPLACE_CN_HANDOFF", "/replace-handoff"),
        ("REPLACE_CN_INSTALL_WORK", "/replace-install-work"), ("REPLACE_CN_INSTALL_STATE", "/replace-install-state")))
    require(all(p.is_absolute() and p == p.resolve() and p.is_dir() for p in paths)
            and len({tuple(cloud.directory_identity(p)[:2]) for p in paths}) == len(paths)
            and all(p not in q.parents for p in paths for q in paths), "invalid or overlapping installer mounts")
    library, handoff, work, state = paths
    install_identity(handoff)
    for path in (work, state):
        private_directory(path)
    uid, gid, mode = cloud.access_identity(handoff)
    require(uid > 0 and mode == 0o750, "invalid handoff root permissions")
    (state / "done").mkdir(mode=0o755, exist_ok=True)
    require((state / "done").resolve() == state / "done" and (state / "done").is_dir()
            and cloud.access_identity(state / "done") == [0, 0, 0o755], "invalid completion directory")
    cloud.sync_dir(state)
    tx = DailyInstall(library, handoff, work, state, (uid, gid), env_positive("REPLACE_CN_DAILY_LIMIT", "1"))
    while True:
        try:
            result = tx.tick()
            if args.once:
                return int(result == "failed")
        except Exception as exc:
            rc.log(f"115 install: {str(exc) if isinstance(exc, cloud.Refused) else type(exc).__name__}")
            if args.once:
                return 1
        time.sleep(300)


if __name__ == "__main__":
    raise SystemExit(main())
