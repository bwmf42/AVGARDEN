"""Daily A/GARDEN 115 replacement using the existing exchange transaction."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time

from src.replace_cn_cloud import (
    CloudReplacements, Refused, access_identity, require, signature, stat_signature, sync_dir, sync_file,
)
from src.replace_cn_handoff import local_day, read_regular


WORKFLOW = "direct-115-v1"
MARKER = ".av_garden_chinese"
PROVENANCE = ".av_garden_media.json"
SIDECARS = (MARKER, PROVENANCE)


def snapshot_sidecar(path):
    try:
        before = signature(path)
    except FileNotFoundError:
        return None
    access = access_identity(path)
    data = read_regular(path, 1024 * 1024)
    require(signature(path) == before and access_identity(path) == access, "replacement sidecar changed")
    return {"data": data.hex(), "access": access, "mtime_ns": before[3]}


def belongs_to_job(name, snapshot, job):
    if snapshot is None:
        return False
    try:
        record = json.loads(bytes.fromhex(snapshot["data"]))
    except (UnicodeError, ValueError):
        return False
    if name == MARKER:
        return record == {"request_id": job["request_id"]}
    main = record.get("chineseMain") if isinstance(record, dict) else None
    return isinstance(main, dict) and (
        main.get("cloudTaskId"), main.get("cloudFileId"), main.get("torrentHash"), main.get("path")
    ) == (job["task_id"], job["file"]["file_id"], job["info_hash"], Path(job["path"]).name)


def restore_sidecar(path, original):
    if original is None:
        path.unlink()
        return
    uid, gid, mode = original["access"]
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".rollback-", delete=False) as output:
        pending = Path(output.name)
        try:
            output.write(bytes.fromhex(original["data"]))
            output.flush()
            info = os.fstat(output.fileno())
            if (info.st_uid, info.st_gid) != (uid, gid):
                os.fchown(output.fileno(), uid, gid)
            os.fchmod(output.fileno(), mode)
            os.utime(output.fileno(), ns=(info.st_atime_ns, original["mtime_ns"]))
            os.fsync(output.fileno())
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


class DirectReplacements(CloudReplacements):
    verify_media_contents = False
    probe_staged_video = True
    terminal_phases = CloudReplacements.terminal_phases + ("stalled", "blocked")

    def __init__(self, *args, mark_installed, **kwargs):
        super().__init__(*args, **kwargs)
        self.mark_installed = mark_installed

    def admit_request(self, jobs):
        today = datetime.now().date()
        return not any(job.get("workflow") == WORKFLOW and (
            job["phase"] not in self.terminal_phases
            or local_day(job["created_at"]) == today
            or (job.get("installed_at") and local_day(job["installed_at"]) == today)
        ) for job in jobs.values())

    def describe_request(self, job, magnet):
        job["workflow"] = WORKFLOW

    def workspace_for(self, job):
        require(self.workspace is None or Path(job["workspace"]) == self.workspace,
                "recorded direct 115 workspace differs from configuration")
        return super().workspace_for(job)

    def finish_download(self, jobs, job, stage, original_info):
        os.utime(stage, ns=(original_info.st_atime_ns, original_info.st_mtime_ns))
        sync_file(stage)
        sync_dir(stage.parent)
        job.update(phase="downloaded", staged=signature(stage))
        self.save(jobs)

    def paced_reader(self, source, *, check_health=True):
        from src.replace_cn_clouddrive import PacedDownload

        health = self.provider.health if check_health else None
        if health is not None:
            health.check()
        return PacedDownload(source, health, time.monotonic())

    def paced_digests(self, path, algorithms, expected_signature, *, reason):
        require(path.resolve(strict=True) == path, reason)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            handle = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            require(stat_signature(os.fstat(handle.fileno())) == expected_signature, reason)
            reader = self.paced_reader(handle)
            digests = {name: hashlib.new(name) for name in algorithms}
            for block in iter(lambda: reader.read(1024 * 1024), b""):
                for digest in digests.values():
                    digest.update(block)
            require(stat_signature(os.fstat(handle.fileno())) == expected_signature
                    and signature(path) == expected_signature, reason)
        return {name: digest.hexdigest() for name, digest in digests.items()}

    def backup_reader(self, source):
        return self.paced_reader(source)

    def swap_reader(self, source, *, restore=False):
        return self.paced_reader(source, check_health=not restore)

    def verify_backup(self, job, path, backup):
        backup_info = backup.lstat()
        backup_sig = stat_signature(backup_info)
        require(backup_info.st_nlink == 1
                and backup_sig[2] == job["original"][2]
                and backup_sig[:2] != job["original"][:2]
                and access_identity(backup) == job["access"],
                "backup identity or access changed")
        original_hash = self.paced_digests(
            path, ("sha256",), job["original"], reason="original changed during backup verification"
        )["sha256"]
        backup_hash = self.paced_digests(
            backup, ("sha256",), backup_sig, reason="backup changed during verification"
        )["sha256"]
        require(original_hash == backup_hash, "backup content differs from original")
        require(signature(path) == job["original"]
                and signature(backup) == backup_sig
                and access_identity(backup) == job["access"],
                "original or backup changed during verification")
        job["backup_sha256"] = backup_hash

    def verify_installed(self, jobs, job, path):
        expected_sig = job.get("local_install", job["staged"])
        expected_sha1 = job.get("file", {}).get("sha1", "")
        expected_sha256 = job.get("received_sha256") or job.get("file", {}).get("sha256", "")
        require(expected_sha1 or expected_sha256, "installed file checksum unavailable")
        algorithms = tuple(name for name, value in (("sha1", expected_sha1), ("sha256", expected_sha256)) if value)
        actual = self.paced_digests(
            path, algorithms, expected_sig, reason="installed file identity changed during verification"
        )
        matched = ((not expected_sha1 or actual["sha1"] == expected_sha1)
                   and (not expected_sha256 or actual["sha256"] == expected_sha256))
        if not matched:
            require(signature(path) == expected_sig, "installed file identity changed before rollback")
            job["phase"] = "rolling_back"
            job["rollback_reason"] = "installed file checksum mismatch"
            self.save(jobs)
            self.exchange(jobs, job)
            raise Refused("installed file checksum mismatch")
        if expected_sha1:
            job["installed_sha1"] = actual["sha1"]

    def prepare_install(self, jobs, job):
        folder = self.destination(job).parent
        # Save the exact prior bytes before either sidecar can be overwritten.
        sidecars = {name: snapshot_sidecar(folder / name) for name in SIDECARS}
        info = folder.stat()
        gid = info.st_gid if info.st_mode & stat.S_ISGID else os.getegid()
        require(all(sidecar is None or sidecar["access"][:2] == [os.geteuid(), gid]
                    for sidecar in sidecars.values()), "replacement sidecar owner or group cannot be preserved")
        job["sidecars_before"] = sidecars
        self.save(jobs)
        super().prepare_install(jobs, job, expected_stage=job["staged"])

    def advance(self, jobs, job):
        if job.get("workflow") != WORKFLOW:
            return
        if job["phase"] not in ("awaiting_receipt", "downloaded"):
            return super().advance(jobs, job)
        today = datetime.now().date()
        if any(row is not job and row.get("workflow") == WORKFLOW and row.get("installed_at")
               and local_day(row["installed_at"]) == today for row in jobs.values()):
            return
        downloaded = job["phase"] == "downloaded" or self.stage_receipt(jobs, job)
        if downloaded:
            self.install_downloaded(jobs, job)
        elif downloaded is None:
            now = datetime.now(timezone.utc)
            if now - datetime.fromisoformat(job["created_at"]) >= timedelta(hours=6):
                job.update(phase="stalled", stalled_at=now.isoformat())
                self.save(jobs)

    def install_downloaded(self, jobs, job):
        from src.replace_cn_clouddrive import ServerUnhealthy

        try:
            stage = self.workspace_for(job) / "incoming.mp4"
            require(stage.is_file() and signature(stage) == job["staged"], "downloaded file identity changed")
            require(signature(self.destination(job)) == job["original"], "original identity changed")
            self.validate_download(job, stage)
            self.prepare_install(jobs, job)
        except ServerUnhealthy:
            raise  # Keep the verified download and retry only the local installation.
        except Refused as exc:
            if job["phase"] == "downloaded":
                job.update(phase="blocked", blocked_at=datetime.now(timezone.utc).isoformat(),
                           blocked_reason=str(exc))
                self.save(jobs)
            raise

    def rollback_sidecars(self, folder, job):
        saved = job.get("sidecars_before")
        changes = {}
        for name in SIDECARS:
            path = folder / name
            current = snapshot_sidecar(path)
            owned = belongs_to_job(name, current, job)
            if saved is None:
                # Earlier journals can identify their own files, but have no prior bytes.
                if owned:
                    changes[path] = None
            elif current != saved[name]:
                require(current is None or owned, "replacement sidecar changed")
                changes[path] = saved[name]
        return changes

    def exchange(self, jobs, job):
        if job["phase"] == "rolling_back":
            self.rollback_sidecars(self.destination(job).parent, job)
        super().exchange(jobs, job)

    def exchange_finished(self, jobs, job, restore):
        path = self.destination(job)
        with self.preserve_folder(path.parent):
            if restore:
                for sidecar, original in self.rollback_sidecars(path.parent, job).items():
                    restore_sidecar(sidecar, original)
                sync_dir(path.parent)
            else:
                self.mark_installed(path, job)
        return super().exchange_finished(jobs, job, restore)

    def rollback(self, request_id):
        super().rollback(request_id, workflow=WORKFLOW)
        return "rolled_back"
