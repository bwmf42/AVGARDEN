"""Dedicated Linux replacement scheduler. An explicit cutover marker enables the job."""
import argparse
from contextlib import contextmanager
from datetime import date, datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import time
import urllib.request

import replace_chinese as rc
from src import replace_cn_cloud as cloud
from src.replace_cn_cloud import require, sync_dir
from src.replace_cn_handoff import (DAILY_HANDOFF_FIELDS, HandoffPublisher, env_positive, local_day,
                                    read_completion, target_queue_idle, verify_companions, verify_daily_path)
from src.replace_cn_socket import PeachSocketProvider
from video_id import normalize_local_video_id, normalize_video_id
from weekly_store import atomic_write_json


def restricted_linux_process():
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
    return status.get("NoNewPrivs", "").strip() == "1" and all(
        int(status.get(k, "-1"), 16) == 0 for k in ("CapPrm", "CapEff", "CapBnd", "CapAmb"))


def sandbox_identity():
    require(os.geteuid() != 0 and os.getegid() != 0 and restricted_linux_process(),
            "dedicated unprivileged process required")


def daily_fetch_identity():
    sandbox_identity()
    allowed = {env_positive("REPLACE_CN_" + name + "_GID") for name in ("IPC", "RATE", "GUARD")}
    require(set(os.getgroups()) <= allowed | {os.getegid()}, "unexpected fetch supplementary groups")


@contextmanager
def scheduler_lock(state):
    with (state / "scheduler.lock").open("ab") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def dedicated_guard(code, folder, *, companions=()):
    target_queue_idle(Path(os.environ.get("REPLACE_CN_GUARD", "/db")), code, companions=companions)
    # Check all qB owners, including completed/seeding originals, before publishing.
    rc.qb_target_idle(code, folder, companions=companions)


def normalize_skip_code(value):
    return normalize_video_id(value) or normalize_local_video_id(value, include_uc=True)


class DailyFetch(HandoffPublisher, cloud.CloudReplacements):
    handoff_fields = DAILY_HANDOFF_FIELDS
    supports_companions = True
    verify_media_contents = False
    terminal_phases = cloud.CloudReplacements.terminal_phases + ("completed", "stalled")

    def __init__(self, library, journal, workspace, provider, done, limit):
        super().__init__(library, journal, dedicated_guard, rc.validate_video_file,
                         is_promo=rc.is_promo_video, workspace=workspace, provider=provider)
        self.done = done
        self.limit = limit
        self.stall_hours = env_positive("REPLACE_CN_STALL_HOURS", "6")

    def start(self, code, folder, magnet, scanned_original, *, companions=()):
        path = Path(os.environ.get("REPLACE_CN_SKIP_CODES_FILE", self.journal.parent / "skip-codes.json"))
        error = "REPLACE_CN_SKIP_CODES_FILE must contain a JSON array of strings"
        try:
            codes = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            codes = []
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise cloud.Refused(error) from None
        require(isinstance(codes, list) and all(isinstance(value, str) for value in codes), error)
        normalized = normalize_skip_code(code)
        if normalized and any(normalize_skip_code(value) == normalized for value in codes):
            rc.log(f"skip {normalized}: on skip list")
            return False
        return super().start(code, folder, magnet, scanned_original, companions=companions)

    def admit_request(self, jobs):
        today = datetime.now().date()
        return sum(job["phase"] != "stalled" and local_day(job["created_at"]) == today
                   for job in jobs.values()) < self.limit

    def describe_request(self, job, magnet):
        verify_daily_path(job["path"], job["code"], job["folder"])
        job.setdefault("companions", [])
        job["magnet_sha256"] = hashlib.sha256(magnet.encode()).hexdigest()
        job["workflow"] = "daily-handoff-v1"

    def handoff_keys(self, job):
        keys = super().handoff_keys(job)
        return keys if "companions" in job else keys - {"companions"}

    def check_target(self, code, folder, companions):
        verify_companions(list(companions), code, folder)
        self.guard(code, folder, companions=[row["name"] for row in companions])
        for row in companions:
            path = self.library / row["name"]
            info = path.lstat()
            require(stat.S_ISDIR(info.st_mode) and cloud.stat_directory_identity(info) == row["identity"],
                    "companion directory changed before handoff")

    def check_original_access(self, path, work, expected=None, *, probe=False):
        info = path.lstat()
        access = [info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)]
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and access[:2] == [0, 0]
                and access[2] <= 0o777 and not access[2] & 0o002,
                "original access unsuitable")
        require(expected is None or access == expected, "original access changed")
        if probe:
            require(shutil.disk_usage(work).free >= info.st_size, "fetch space unavailable")
        return access

    def server_healthy(self):
        # Heavy library I/O (copy from 115, install) starts only while the A/GARDEN
        # server answers; an unset URL disables the gate.
        url = os.environ.get("REPLACE_CN_HEALTH_URL", "")
        if not url:
            return True
        timeout = env_positive("REPLACE_CN_HEALTH_TIMEOUT", "10")
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(url, timeout=timeout) as response:
                return response.status == 200
        except Exception:
            return False

    def advance(self, jobs, job):
        if job.get("workflow") != "daily-handoff-v1":
            # Imported work retains its old reservation. The old journal did
            # not record the magnet digest or use the daily installer protocol.
            return
        starts_io = job["phase"] == "awaiting_receipt" or (
            job["phase"] == "staged" and not os.path.lexists(self.workspace_for(job) / "handoff.json"))
        if starts_io and not self.server_healthy():
            rc.log(f"paused {job['code']}: server health probe failed")
            return
        if job["phase"] == "awaiting_receipt":
            # Publish at most one handoff at a time so download copies and
            # installation copies do not contend for the library disk.
            if any(row["phase"] in ("staged", "completing") for row in jobs.values()):
                return
            staged = self.stage_receipt(jobs, job)
            if staged:
                self.finish_stage(jobs, job)
            elif staged is None:
                now = datetime.now(timezone.utc)
                created = datetime.fromisoformat(job["created_at"])
                if (now - created).total_seconds() > self.stall_hours * 3600:
                    job.update(phase="stalled", stalled_at=now.isoformat())
                    self.save(jobs)
                    rc.log(f"stalled {job['code']} {job['request_id']}")
        if job["phase"] == "staged":
            completed = read_completion(self.done / (job["request_id"] + ".json"), job)
            if completed is None:
                if not os.path.lexists(self.workspace_for(job) / "handoff.json"):
                    self.check_target(job["code"], job["folder"], job.get("companions", ()))
                self.publish_handoff(job)
                return
            job.update(phase="completing", completion=completed)
            self.save(jobs)
        if job["phase"] == "completing":
            work = self.workspace_for(job)
            staged = work / "incoming.mp4"
            if os.path.lexists(staged):
                require(cloud.signature(staged) == job["staged"], "staged file changed")
                staged.unlink()
            sync_dir(work)
            job.update(phase="completed", completed_at=datetime.now(timezone.utc).isoformat())
            self.save(jobs)


def jobs_for(state):
    require(not os.path.lexists(state / "sample-slot"), "single-sample state reserved")
    peer = tuple(int(os.environ["PEACH_REPLACEMENT_SERVER_" + k]) for k in ("UID", "GID"))
    provider = PeachSocketProvider(os.environ["PEACH_REPLACEMENT_SOCKET"], peer, state / "claims")
    legacy = rc.cloud_replacements()
    jobs = DailyFetch(legacy.library, legacy.journal, os.environ["REPLACE_CN_WORKSPACE"], provider,
                      Path(os.environ.get("REPLACE_CN_DONE", "/replace-done")),
                      env_positive("REPLACE_CN_DAILY_LIMIT", "1"))
    old = jobs.records()
    jobs.journal = state / jobs.journal.name
    # The marker has retired the old submitter. Copy each exact record once.
    # Pre-cutover absolute library/work paths must still resolve inside the job.
    changed = False
    with rc.json_update_lock(str(jobs.journal)):
        active = jobs.records()
        for code, row in old.items():
            existing = active.get(code)
            if existing is None:
                require(row["library"] == str(jobs.library) and row["workspace"] == str(jobs.workspace),
                        "previous journal mount identities unavailable")
                jobs.workspace_for(row)
                active[code] = row
                changed = True
            else:
                require(all(existing.get(k) == row[k] for k in
                            ("request_id", "original", "old_sha256", "info_hash", "path", "library", "workspace")),
                        "previous journal conflict")
        if changed:
            jobs.save(active)
    return jobs


def prepare_legacy_claim(jobs, state, key):
    old = rc.cloud_replacements().records()
    matches = [r for r in old.values() if r["request_id"] == key]
    require(len(matches) == 1 and matches[0]["phase"] == "awaiting_receipt", "legacy request evidence required")
    row = matches[0]
    require(jobs.records()[row["code"]]["request_id"] == key, "local request changed")
    provider = jobs.provider
    proof = provider.claim_path(key)
    if not proof.exists():
        provider.create_proof(key)
    offer = dict(request=key, info_hash=row["info_hash"], uid=os.geteuid(), gid=os.getegid(),
                 proof_digest=hashlib.sha256(proof.read_bytes()).hexdigest())
    atomic_write_json(str(state / ("legacy-" + key + ".json")), offer)
    sync_dir(state)


def backfill_since():
    value = os.environ.get("REPLACE_CN_BACKFILL_SINCE")
    if value is None:
        return ""
    error = "REPLACE_CN_BACKFILL_SINCE must be a valid YYYY-MM-DD date"
    require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value), error)
    try:
        date.fromisoformat(value)
    except ValueError:
        raise cloud.Refused(error) from None
    return value


def tick(jobs, state, *, once=False):
    since = backfill_since()
    require(rc.dedicated_owner(), "cutover marker required")
    now = datetime.now()
    daily = state / "discovery.json"
    try:
        last = json.loads(daily.read_text())["day"]
    except FileNotFoundError:
        last = None
    today = now.date().isoformat()
    if once or (13 <= now.hour < 18 and last != today):
        result = rc._scan(daily=True, cloud=jobs, daily_backfill_since=since)
        if not result:
            atomic_write_json(str(daily), {"day": today})
            sync_dir(state)
        return result
    return int(bool(jobs.reconcile(rc.log)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--once", action="store_true")
    group.add_argument("--prepare-legacy-claim", metavar="REQUEST_ID")
    args = parser.parse_args(argv)
    backfill_since()
    while not rc.dedicated_owner():
        if args.once or args.prepare_legacy_claim:
            return 1
        time.sleep(300)
    daily_fetch_identity()
    state = Path(os.environ["REPLACE_CN_STATE"])
    require(state == state.resolve() and state.is_dir() and state.stat().st_uid == os.geteuid()
            and not state.stat().st_mode & 0o077, "private job state required")
    with scheduler_lock(state) as owned:
        if not owned:
            return 1
        jobs = jobs_for(state)
        if args.prepare_legacy_claim:
            prepare_legacy_claim(jobs, state, args.prepare_legacy_claim)
            return 0
        require(cloud.access_identity(jobs.workspace) == [os.geteuid(), os.getegid(), 0o750],
                "fetch work must be group-readable by the installer")
        require(jobs.done == jobs.done.resolve() and jobs.done.is_dir()
                and cloud.access_identity(jobs.done) == [0, 0, 0o755], "invalid completion directory")
        while rc.dedicated_owner():
            result = tick(jobs, state, once=args.once)
            if args.once:
                return result
            time.sleep(300)
    return 0


if __name__ == "__main__":
    # Never log raw network errors or request contents from dependencies.
    try:
        result = main()
    except Exception as exc:
        from src.replace_cn_cloud import Refused
        print(str(exc) if isinstance(exc, Refused) else type(exc).__name__, flush=True)
        result = 1
    raise SystemExit(result)
