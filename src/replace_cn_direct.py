"""Daily A/GARDEN 115 replacement using the existing exchange transaction."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
import tempfile

from src.replace_cn_cloud import CloudReplacements, access_identity, require, signature, sync_dir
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
    terminal_phases = CloudReplacements.terminal_phases + ("stalled",)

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
        super().prepare_install(jobs, job)

    def advance(self, jobs, job):
        if job.get("workflow") != WORKFLOW:
            return
        if job["phase"] != "awaiting_receipt":
            return super().advance(jobs, job)
        today = datetime.now().date()
        if any(row is not job and row.get("workflow") == WORKFLOW and row.get("installed_at")
               and local_day(row["installed_at"]) == today for row in jobs.values()):
            return
        staged = self.stage_receipt(jobs, job)
        if staged:
            original = self.destination(job).stat()
            os.utime(self.workspace_for(job) / "incoming.mp4",
                     ns=(original.st_atime_ns, original.st_mtime_ns))
            self.prepare_install(jobs, job)
        elif staged is None:
            now = datetime.now(timezone.utc)
            if now - datetime.fromisoformat(job["created_at"]) >= timedelta(hours=6):
                job.update(phase="stalled", stalled_at=now.isoformat())
                self.save(jobs)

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
