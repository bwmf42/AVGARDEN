"""One explicitly approved replacement. Run separately from the library scheduler."""
import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat

import main_video
import replace_chinese as rc
from qb_file_selection import magnet_info_hash
from replace_cn_job import restricted_linux_process, sandbox_identity, scheduler_lock
from src import replace_cn_cloud as cloud
from src.replace_cn_cloud import require
from src.replace_cn_handoff import (HANDOFF_FIELDS, HandoffPublisher, mapping, open_transfer,
                                    preserve_sample_folder, read_regular, target_queue_idle)
from src.replace_cn_socket import PeachSocketProvider
from video_id import normalize_local_video_id, normalize_video_id, title_has_exact_code


SOCKET = Path("/replace-ipc/bridge.sock")
APPROVAL = Path("/run/replace-cn-sample/approval.json")


@dataclass(frozen=True)
class FetchLayout:
    library: Path
    work: Path
    state: Path
    guard: Path
    approval: Path

    @property
    def slot(self):
        return self.state / "sample-slot"

    def roots(self):
        return {k: getattr(self, k) for k in ("library", "work", "state", "guard", "slot")}


@dataclass(frozen=True)
class InstallLayout:
    library: Path
    handoff: Path
    work: Path
    state: Path
    approval: Path

    def roots(self, folder):
        return {"target": self.library / folder, "handoff": self.handoff,
                "work": self.work, "state": self.state}


def fetch_identity():
    sandbox_identity()
    raw_gid = os.environ.get("REPLACE_CN_IPC_GID", "")
    ipc_gid = int(raw_gid) if re.fullmatch(r"[0-9]+", raw_gid) else 0
    require(ipc_gid > 0, "REPLACE_CN_IPC_GID must be a positive integer")
    require(set(os.getgroups()) <= {os.getegid(), ipc_gid}, "unexpected fetch supplementary groups")


def verify_install_groups(handoff_gid):
    groups = set(os.getgroups())
    require(handoff_gid != 0 and handoff_gid in groups and groups <= {0, handoff_gid},
            "installer supplementary groups must match the handoff group")


def install_identity(handoff):
    require(os.geteuid() == os.getegid() == 0 and restricted_linux_process(),
            "dedicated capability-free root installer required")
    try:
        SOCKET.lstat()
    except FileNotFoundError:
        pass
    else:
        raise cloud.Refused("installer must not see the Peach socket")
    verify_install_groups(cloud.access_identity(handoff)[1])


def approval(layout, key, fingerprint, owner):
    raw = read_regular(layout.approval, 64 * 1024, owner)
    require(hashlib.sha256(raw).hexdigest() == fingerprint, "approval digest mismatch")
    a = json.loads(raw, object_pairs_hook=mapping)
    require(set(a) == {"request_id", "path", "code", "original", "access", "directory", "roots", "install_roots",
                       "old_sha256", "info_hash", "magnet", "magnet_sha256", "exclusive_target_window"}
            and a["exclusive_target_window"] is True, "explicit exclusive target approval required")
    require(re.fullmatch("[0-9a-f]{32}", key) and key == a["request_id"], "request not approved")
    parts = a["path"].split("/")
    require(len(parts) == 2 and all(p and not p.startswith((".", "_")) and "\\" not in p
            and all(c.isprintable() for c in p) for p in parts), "invalid target relative path")
    folder, name = parts
    code = a["code"]
    require(code and normalize_video_id(code) == normalize_local_video_id(folder) == code
            and title_has_exact_code(code, name) and name.lower().endswith(".mp4")
            and not rc.is_promo_video(name), "target identity mismatch")
    for k, n in (("original", 4), ("directory", 5), ("access", 3)):
        require(type(a[k]) is list and len(a[k]) == n and all(type(i) is int for i in a[k]),
                "invalid original identity")
    require(a["access"][2] == 0o644, "sample requires a 0644 original")
    mounts = a["install_roots"]
    require(type(mounts) is dict and mounts.keys() == {"target", "handoff", "work", "state"}
            and all(type(value) is list and len(value) == 2 and all(type(i) is int for i in value)
                    for value in mounts.values())
            and mounts["target"] == a["directory"][:2] and mounts["handoff"] == a["roots"].get("work"),
            "installer mount bindings incomplete")
    require(re.fullmatch("[0-9a-f]{64}", a["old_sha256"]) and re.fullmatch("[0-9a-f]{40}", a["info_hash"])
            and a["info_hash"] == magnet_info_hash(a["magnet"])
            and a["magnet_sha256"] == hashlib.sha256(a["magnet"].encode()).hexdigest(),
            "approved source mismatch")
    return a


def verify_mounts(roots, approved):
    require(set(roots) == set(approved), "incomplete mount binding")
    for name, path in roots.items():
        require(path.is_absolute() and path == path.resolve() and path.is_dir()
                and approved[name] == cloud.directory_identity(path)[:2], "approved mount changed")


def private_directory(path):
    require(cloud.access_identity(path) == [os.geteuid(), os.getegid(), 0o700],
            "private job storage required")


def verify_roots(layout, a):
    roots = layout.roots()
    verify_mounts(roots, a["roots"])
    for path in (layout.state, layout.slot):
        info = path.stat()
        require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700,
                "private job storage required")
    require(cloud.access_identity(layout.work) == [os.geteuid(), os.getegid(), 0o750],
            "fetch work must be group-readable by the installer")
    for path in (layout.state, layout.guard, layout.work):
        require(path != layout.library and path not in layout.library.parents and layout.library not in path.parents,
                "workspace overlaps library")
    require(len(set(roots.values())) == len(roots) and layout.work not in layout.slot.parents
            and layout.slot not in layout.work.parents, "overlapping sample storage")


def verify_install_roots(layout, a):
    roots = layout.roots(Path(a["path"]).parent.name)
    verify_mounts(roots, a["install_roots"])
    paths = tuple(roots.values())
    require(len({tuple(v) for v in a["install_roots"].values()}) == len(set(paths)) == len(paths)
            and all(p not in q.parents for p in paths for q in paths)
            and all(p != layout.library and layout.library not in p.parents and p not in layout.library.parents
                    for p in (layout.handoff, layout.work, layout.state)), "overlapping installer storage")
    for path in (layout.work, layout.state):
        private_directory(path)
    uid, gid, mode = cloud.access_identity(layout.handoff)
    require(uid != 0 and mode == 0o750, "invalid handoff root permissions")
    verify_install_groups(gid)
    return uid, gid


def known_empty(path, allowed, *, missing=False):
    # Shared aggregates have no per-request index. Reject a non-empty or unknown
    # encoding without parsing it, querying qB, or looking through other records.
    try:
        data = read_regular(path, max(map(len, allowed)))
    except FileNotFoundError:
        require(missing, "required guard unavailable")
        return
    require(data in allowed, "shared register is occupied or unrecognized")


@contextmanager
def admission_lock(root):
    path = root / "chinese_115_jobs.json.lock"
    require(path == path.resolve(), "redirected admission lock")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        require(stat.S_ISREG(os.fstat(fd).st_mode), "invalid admission lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


class SampleTransaction(cloud.CloudReplacements):
    preserve_folder = staticmethod(preserve_sample_folder)

    def __init__(self, layout, approved, fingerprint, journal):
        self.layout, self.a, self.fingerprint = layout, approved, fingerprint
        lock = journal.with_suffix(".json.lock")
        require(journal == journal.resolve() and lock == lock.resolve(), "redirected sample journal")
        super().__init__(layout.library, journal, self.guard_target, rc.validate_video_file,
                         is_promo=rc.is_promo_video, workspace=layout.work)

    def request_key(self):
        return self.a["request_id"]

    def original(self, code, folder):
        path = self.library / self.a["path"]
        require(code == self.a["code"] and folder == path.parent.name and path == path.resolve()
                and cloud.directory_identity(path.parent) == self.a["directory"]
                and cloud.signature(path)[2] >= main_video.MAIN_VIDEO_MIN_SIZE
                and main_video.has_sufficient_allocation(path.lstat()), "approved target changed")
        return path

    def verify_original(self, path):
        expected = self.a["original"]
        require(cloud.signature(path) == expected and cloud.access_identity(path) == self.a["access"]
                and cloud.digest(path) == self.a["old_sha256"] and cloud.signature(path) == expected
                and cloud.access_identity(path) == self.a["access"] and path.lstat().st_nlink == 1,
                "original differs from approval")

    def check_record(self, job):
        for key in ("request_id", "path", "original", "old_sha256", "code", "info_hash", "access", "directory"):
            require(job[key] == self.a[key], "record does not match approval")
        require(job["workspace"] == str(self.workspace) and job["library"] == str(self.library)
                and job["folder"] == Path(self.a["path"]).parent.name, "record roots changed")

    def records(self):
        if not os.path.lexists(self.journal):
            return {}
        rows = json.loads(read_regular(self.journal, 65536), object_pairs_hook=mapping)
        code = self.a["code"]
        require(type(rows) is dict and rows.keys() == {code}, "unexpected sample registration")
        job = rows[code]
        self.check_record(job)
        require(job["approval_sha256"] == self.fingerprint, "approval changed after reservation")
        return rows

    def save(self, jobs):
        job = jobs[self.a["code"]]
        self.check_record(job)
        job.update(approval_sha256=self.fingerprint, source="approved-sample", magnet_sha256=self.a["magnet_sha256"])
        super().save(jobs)


class FetchTransaction(HandoffPublisher, SampleTransaction):
    handoff_fields = {"approval_sha256"}

    def guard_target(self, code, folder):
        verify_roots(self.layout, self.a)
        self.original(code, folder)
        guard = self.layout.guard
        require(read_regular(guard / "replace-cn.owner", 14) == b"standalone-v1\n", "legacy owner still active")
        for root in (guard, self.layout.state):
            known_empty(root / "chinese_115_jobs.json", (b"{}", b"{}\n"), missing=True)
        target_queue_idle(guard, self.a["code"])

    def check_original_access(self, path, work, expected=None, *, probe=False):
        access = cloud.access_identity(path)
        require(access == self.a["access"] and path.lstat().st_nlink == 1, "original access changed")
        if probe:
            # Preserve the pre-submit capacity gate without a write probe in the library.
            require(shutil.disk_usage(work).free >= self.a["original"][2], "fetch space unavailable")
        return access


def fetch(action, layout, key, fingerprint, provider_factory, approval_owner):
    a = approval(layout, key, fingerprint, approval_owner)
    verify_roots(layout, a)
    require((layout.state / "scheduler.lock").resolve() == layout.state / "scheduler.lock", "redirected job lock")
    with scheduler_lock(layout.state) as held, admission_lock(layout.guard), admission_lock(layout.state):
        require(held, "scheduler busy")
        # Recheck after acquiring the same admission and scheduler locks as the normal jobs.
        require(approval(layout, key, fingerprint, approval_owner) == a, "approval changed")
        tx = FetchTransaction(layout, a, fingerprint, layout.slot / "job.json")
        code, folder = a["code"], Path(a["path"]).parent.name
        tx.guard_target(code, folder)
        rows = tx.records()
        spent = layout.slot / "spent"
        if action == "submit":
            require(not rows and not os.path.lexists(spent), "single submission already reserved")
            for claim in (layout.state / "claims" / key, layout.slot / "claims" / key, layout.work / key):
                require(claim == claim.resolve() and not os.path.lexists(claim), "existing request evidence")
            path = tx.original(code, folder)
            tx.verify_original(path)
            require(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local video tools unavailable")
            # Frozen transaction fsyncs its own job before calling submit. An independent
            # O_EXCL seal also refuses replay if the private job file disappears later.
            class SingleSubmission:
                def submit(self, request_id, info_hash, magnet):
                    require((request_id, info_hash, magnet) == (key, a["info_hash"], a["magnet"]),
                            "unexpected submission")
                    require(approval(layout, key, fingerprint, approval_owner) == a, "approval changed")
                    tx.guard_target(code, folder)
                    tx.verify_original(path)
                    with spent.open("xb") as out:
                        out.write(fingerprint.encode())
                        out.flush()
                        os.fsync(out.fileno())
                    cloud.sync_dir(spent.parent)
                    provider_factory().submit(request_id, info_hash, magnet)
            tx.provider = SingleSubmission()
            tx.start(code, folder, a["magnet"], (str(path), a["original"]))
            return "reserved"
        require(action == "recover" and rows, "matching sample registration required")
        job = rows[code]
        require(job["phase"] in ("awaiting_receipt", "staged", "remote_failed"), "unexpected fetch phase")
        if job["phase"] == "awaiting_receipt":
            tx.verify_original(tx.destination(job))
            require(read_regular(spent, 64) == fingerprint.encode(), "submission seal unavailable")
            tx.provider = provider_factory()
            if tx.stage_receipt(rows, job):
                tx.finish_stage(rows, job)
        if job["phase"] == "staged":
            tx.publish_handoff(job)
        return job["phase"]


@contextmanager
def open_handoff(layout, a, fingerprint, uid, gid):
    def validate(record):
        require(type(record) is dict and record.keys() == HANDOFF_FIELDS | {"approval_sha256"}
                and all(record[k] == a[k] for k in ("request_id", "code", "path"))
                and record["approval_sha256"] == fingerprint, "handoff does not match approval")
        return a["old_sha256"], a["info_hash"]

    with open_transfer(layout.handoff / a["request_id"], uid, gid, validate) as transfer:
        yield transfer


class InstallTransaction(SampleTransaction):
    def guard_target(self, code, folder):
        verify_install_roots(self.layout, self.a)
        self.original(code, folder)

    def import_stage(self, rows, job, stream, item):
        work = self.workspace_for(job)
        if "work_identity" not in job:
            work.mkdir(mode=0o700, exist_ok=True)
            private_directory(work)
            job["work_identity"] = cloud.directory_identity(work)[:2]
            cloud.sync_dir(work.parent)
            self.save(rows)
        private_directory(work)
        cloud.receive(stream, work / "incoming.mp4", item.size, job["received_sha256"], item.sha1)
        require(cloud.stat_signature(os.fstat(stream.fileno())) == job["handoff"]["staged"],
                "staged file changed during import")
        self.verify_original(self.destination(job))
        require(shutil.disk_usage(work).free >= job["original"][2], "backup space unavailable")
        self.prepare_install(rows, job)

    def verify_terminal(self, job):
        path = self.destination(job)
        if job["phase"] == "installed":
            expected = job.get("local_install", job["staged"])
            checksum = job["received_sha256"]
            backup = self.workspace_for(job) / "original"
            require(cloud.signature(backup) == job["backup"] and cloud.digest(backup) == job["old_sha256"]
                    and cloud.access_identity(backup) == job["access"], "retained backup changed")
        else:
            require(job["phase"] == "rolled_back", "sample has no final installation state")
            expected = job.get("local_restore", job["backup"])
            checksum = job["old_sha256"]
        require(cloud.signature(path) == expected and cloud.digest(path) == checksum
                and cloud.access_identity(path) == job["access"], "final target changed")


@contextmanager
def installer_lock(path, *, shared):
    # Lock the already-bound private directory so verify need not open/create any writable file.
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def install(action, layout, key, fingerprint, approval_owner):
    a = approval(layout, key, fingerprint, approval_owner)
    verify_install_roots(layout, a)
    with installer_lock(layout.state, shared=action == "verify"):
        require(approval(layout, key, fingerprint, approval_owner) == a, "approval changed")
        uid, gid = verify_install_roots(layout, a)
        tx = InstallTransaction(layout, a, fingerprint, layout.state / "job.json")
        code, folder = a["code"], Path(a["path"]).parent.name
        rows = tx.records()
        with open_handoff(layout, a, fingerprint, uid, gid) as (record, stream, item):
            if not rows:
                require(action == "install" and not os.path.lexists(layout.work / key),
                        "matching installation registration required")
                job = {k: a[k] for k in ("request_id", "code", "path", "original", "access", "directory",
                                         "old_sha256", "info_hash")}
                job.update(folder=folder, library=str(layout.library), workspace=str(layout.work), transport="115",
                           phase="importing", handoff=record, file=record["file"], task_id=record["task_id"],
                           received_sha256=record["received_sha256"], created_at=datetime.now(timezone.utc).isoformat())
                rows[code] = job
                tx.save(rows)
            else:
                job = rows[code]
                require(job["handoff"] == record, "handoff changed since installation reservation")
            if action == "rollback":
                tx.rollback(key)
                return tx.records()[code]["phase"]
            elif action == "install" and job["phase"] == "importing":
                tx.import_stage(rows, job, stream, item)
            elif action == "install" and job["phase"] == "installing":
                tx.exchange(rows, job)
            else:
                tx.verify_terminal(job)
            return job["phase"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    roles = parser.add_subparsers(dest="role", required=True)
    for role, actions in (("fetch", ("submit", "recover")), ("install", ("install", "rollback", "verify"))):
        commands = roles.add_parser(role, allow_abbrev=False)
        commands.add_argument("action", choices=actions)
        commands.add_argument("--request", required=True)
        commands.add_argument("--approval-sha256", required=True)
    args = parser.parse_args(argv)
    if args.role == "install":
        layout = InstallLayout(Path("/data"), Path("/replace-handoff"), Path("/replace-install-work"),
                               Path("/replace-install-state"), APPROVAL)
        install_identity(layout.handoff)
        print(install(args.action, layout, args.request, args.approval_sha256, 0))
        return
    fetch_identity()
    layout = FetchLayout(Path("/data"), Path("/replace-work"), Path("/replace-state"), Path("/db"), APPROVAL)

    def provider():
        peer = tuple(int(os.environ["PEACH_REPLACEMENT_SERVER_" + k]) for k in ("UID", "GID"))
        return PeachSocketProvider(SOCKET, peer, layout.slot / "claims")

    print(fetch(args.action, layout, args.request, args.approval_sha256, provider, 0))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(str(exc) if isinstance(exc, cloud.Refused) else type(exc).__name__)
        raise SystemExit(1)
