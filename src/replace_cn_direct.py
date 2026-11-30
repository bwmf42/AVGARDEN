"""Daily A/GARDEN 115 replacement using the existing exchange transaction."""

from datetime import datetime, timedelta, timezone
import os

from src.replace_cn_cloud import CloudReplacements
from src.replace_cn_handoff import local_day


WORKFLOW = "direct-115-v1"


class DirectReplacements(CloudReplacements):
    verify_media_contents = False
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

    def exchange_finished(self, jobs, job, restore):
        if not restore:
            path = self.destination(job)
            with self.preserve_folder(path.parent):
                self.mark_installed(path, job)
        return super().exchange_finished(jobs, job, restore)
