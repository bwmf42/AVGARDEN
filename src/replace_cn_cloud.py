"""Task-bound 115 contract and durable ReplaceCN transaction.

Only an explicitly supplied adapter may submit. status() must resolve our request
in its own fresh destination; the provider must never adopt a historical task.
open_file() opens the immutable object identified by the entire receipt.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import BinaryIO, ContextManager, Optional, Protocol, Tuple
from urllib.parse import parse_qs, urlsplit

import main_video
from qb_file_selection import magnet_info_hash
from src.media_dates import preserve_directory
from video_id import normalize_local_video_id, normalize_video_id, title_has_exact_code
from weekly_store import atomic_write_json, json_update_lock


@dataclass(frozen=True)
class CloudFile:
    file_id: str
    path: str
    size: int
    sha256: str = ""
    sha1: str = ""


@dataclass(frozen=True)
class Receipt:
    request_id: str
    info_hash: str
    task_id: str
    state: str
    files: Tuple[CloudFile, ...] = ()
    directories: tuple = ()


class ReplacementProvider(Protocol):
    def submit(self, request_id: str, info_hash: str, magnet: str) -> None: ...
    def status(self, request_id: str, info_hash: str) -> Optional[Receipt]: ...
    def open_file(self, receipt: Receipt, item: CloudFile) -> ContextManager[BinaryIO]: ...


class PeachReplacementProvider:
    """Adapter for an explicitly supplied, trusted Peach replacement service."""
    def __init__(self, service):
        self.service = service

    def submit(self, request_id, info_hash, magnet):
        self.service.submit(request_id, info_hash, magnet)

    def status(self, request_id, info_hash):
        result = self.service.status(request_id, info_hash)
        if result is None:
            return None
        files = tuple(CloudFile(f.file_id, f.path, f.size, sha1=f.sha1) for f in result.files)
        return Receipt(result.request_id, result.info_hash, result.task_id, result.state, files)

    def open_file(self, receipt, item):
        return self.service.open_member(receipt.request_id, receipt.info_hash, receipt.task_id, item.file_id)


class Refused(ValueError):
    """A local safety condition, safe to display without provider information."""


def require(condition, reason):
    if not condition:
        raise Refused(reason)


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_file(path):
    with path.open("rb") as handle:
        os.fsync(handle.fileno())


def access_identity(path):
    info = path.lstat()
    return [info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)]


def preserve_access(original, copy):
    uid, gid, mode = access_identity(original)
    require(access_identity(copy)[:2] == [uid, gid] and mode <= 0o777,
            "cannot preserve file owner or mode")
    os.chmod(copy, mode)
    require(access_identity(copy) == [uid, gid, mode], "mode not preserved")


def directory_identity(path):
    return stat_directory_identity(path.lstat())


def stat_directory_identity(info):
    return [info.st_dev, info.st_ino, info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)]


# ZSpace-managed metadata observed on the NAS on 2026-11-29.
ZFUSE_XATTRS = frozenset({
    "user.prjid", "user.labels", "user.nshare", "user.duration", "user.height",
    "user.width", "user.ori", "user.transcode", "user.brtime", "user.crtime",
})


def filesystem_type(fd):
    fdinfo = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
    mount_id = next((line.split()[1] for line in fdinfo if line.startswith("mnt_id:")), None)
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        if line.split()[0] == mount_id:
            return line.split(" - ", 1)[1].split()[0]
    raise Refused("filesystem mount identity unavailable")


def check_linux_metadata(path):
    import array
    import fcntl
    import struct

    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        fs = None
        attrs = set(os.listxattr(fd))
        if attrs:
            fs = filesystem_type(fd)
            require(fs == "zfuse.zfsv3" and attrs <= ZFUSE_XATTRS,
                    "extended access or attributes require review")
        # FS_IOC_GETFLAGS, with a native long as the ioctl ABI specifies.
        request = 0x80006601 | (struct.calcsize("l") << 16)
        flags = array.array("l", [0])
        try:
            fcntl.ioctl(fd, request, flags, True)
        except OSError as exc:
            if exc.errno == errno.ENOTTY:
                # Older Linux tmpfs has no inode flag ioctl.
                require((fs or filesystem_type(fd)) == "tmpfs", "filesystem flags unavailable")
            elif not (exc.errno == errno.EIO and stat.S_ISREG(os.fstat(fd).st_mode)
                      and (fs or filesystem_type(fd)) == "zfuse.zfsv3"):
                raise
        require(not flags[0] & 0x30, "immutable or append-only object")
    finally:
        os.close(fd)


def check_access(path, work, expected=None, *, probe=False):
    access = access_identity(path)
    uid, gid, mode = access
    # zfuse may report nlink=1 even after a hard link was created. The sample
    # approval must independently confirm that qB does not hold this file.
    writable_by_others = 0o002 if uid == gid == 0 else 0o022
    require(uid == os.geteuid() and mode <= 0o777 and not mode & writable_by_others
            and path.lstat().st_nlink == 1,
            "original owner, mode or link count unsupported")
    require(expected is None or expected == access, "recorded access changed")
    for directory in (path.parent, work):
        info = directory.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == uid
                and not info.st_mode & 0o022 and os.access(directory, os.W_OK | os.X_OK),
                "directory ownership or access unsuitable")
        inherited = info.st_gid if info.st_mode & stat.S_ISGID else os.getegid()
        require(inherited == gid, "cannot preserve group")
    if os.name == "posix" and hasattr(os, "uname") and os.uname().sysname == "Linux":
        for entry in (path, path.parent, work):
            check_linux_metadata(entry)
    elif hasattr(os, "listxattr"):
        require(not os.listxattr(path) and not os.listxattr(path.parent)
                and not os.listxattr(work), "extended access or attributes require review")
    if probe:
        require(shutil.disk_usage(work).free >= path.stat().st_size, "backup space unavailable")
        for directory in (work, path.parent):
            # The caller must be able to create, sync, rename and remove an owned
            # file on both filesystems before spending a remote submission.
            with tempfile.TemporaryDirectory(prefix=".replace-check-", dir=directory) as tmp:
                first = Path(tmp) / "probe"
                first.touch()
                preserve_access(path, first)
                sync_file(first)
                os.replace(first, first.with_name("renamed"))
                sync_dir(tmp)
            sync_dir(directory)
    return access


def signature(path):
    return stat_signature(path.lstat())


def stat_signature(info):
    require(stat.S_ISREG(info.st_mode), "expected a regular file")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def digest_stream(source):
    result = hashlib.sha256()
    for block in iter(lambda: source.read(1024 * 1024), b""):
        result.update(block)
    return result.hexdigest()


def digest(path):
    with path.open("rb") as source:
        return digest_stream(source)


def installed_main(job, library, candidates):
    if not job or job["phase"] != "installed" or job["library"] != str(Path(library).resolve()):
        return False
    for candidate in candidates:
        path = Path(candidate["path"])
        if path == Path(job["library"]) / job["path"] and signature(path) == job.get("local_install", job["staged"]):
            return True
    return False


def copy_verified(source, output, size, checksum, sha1=""):
    """Copy the expected byte count. None selects a length-only local copy."""
    received = 0
    actual = hashlib.sha256() if checksum is not None or sha1 else None
    remote = hashlib.sha1() if sha1 else None
    for block in iter(lambda: source.read(1024 * 1024), b""):
        received += len(block)
        require(received <= size, "received too many bytes")
        if actual is not None:
            actual.update(block)
        if remote is not None:
            remote.update(block)
        output.write(block)
    require(received == size, "incomplete or wrong file")
    result = actual.hexdigest() if actual is not None else ""
    if actual is not None:
        require((checksum or sha1) and (not checksum or result == checksum)
                and (remote is None or remote.hexdigest() == sha1), "incomplete or wrong file")
    output.flush()
    os.fsync(output.fileno())
    return result


def receive(source, path, size, checksum, sha1=""):
    # Only truncate our own private partial. The published stage/backup can
    # never be followed through a stale link while recovering an interrupted copy.
    partial = path.parent / ".copying"
    partial.unlink(missing_ok=True)  # private scratch slot, serialized by the journal lock
    try:
        with partial.open("xb") as output:
            received_hash = copy_verified(source, output, size, checksum, sha1)
        os.replace(partial, path)
        return received_hash
    finally:
        partial.unlink(missing_ok=True)


def verify_full_decode(path):
    check = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-f", "mov",
                            "-i", str(path), "-map", "0:v:0", "-map", "0:a?", "-f", "null", "-"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    require(check.returncode == 0, "full video decode failed")


def select_file(receipt, code, is_promo):
    files = receipt.files
    require(files and len({f.file_id for f in files}) == len(files), "ambiguous remote file IDs")
    names = set()
    videos = []
    for item in files:
        parts = item.path.split("/")
        require(item.file_id and item.path.casefold() not in names and
                not any(p in ("", ".", "..") for p in parts) and "\\" not in item.path and
                type(item.size) is int and item.size >= 0, "invalid remote manifest")
        names.add(item.path.casefold())
        if PurePosixPath(item.path).suffix.lower() in VIDEO_EXTENSIONS and item.size >= main_video.MAIN_VIDEO_MIN_SIZE:
            videos.append(item)
    require(len(videos) == 1, "expected one remote main video")
    item = videos[0]
    name = PurePosixPath(item.path).name
    require(name.lower().endswith(".mp4") and title_has_exact_code(code, name) and not is_promo(item.path)
            and (re.fullmatch(r"[0-9a-f]{64}", item.sha256) or re.fullmatch(r"[0-9a-f]{40}", item.sha1)),
            "unverified remote main identity")
    return item


VIDEO_EXTENSIONS = {
    ".mp4", ".m4v", ".mkv", ".avi", ".mov", ".wmv", ".ts", ".m2ts", ".webm",
    ".mpg", ".mpeg", ".vob", ".flv", ".rmvb", ".iso", ".strm",
}


class CloudReplacements:
    supports_companions = False
    verify_media_contents = True
    probe_staged_video = False

    def __init__(self, library, journal, guard, validate, *, is_promo, provider=None, workspace=None):
        self.library = Path(library).resolve()
        self.journal = Path(journal).resolve()
        self.guard = guard
        self.validate = validate
        self.is_promo = is_promo
        self.provider = provider
        self.workspace = Path(workspace).resolve() if workspace is not None else None
        require(self.library not in self.journal.parents, "journal must be outside the library")

    preserve_folder = staticmethod(preserve_directory)

    def request_key(self):
        return uuid.uuid4().hex

    def check_original_access(self, path, work, expected=None, *, probe=False):
        if probe:
            with self.preserve_folder(path.parent):
                return check_access(path, work, expected, probe=True)
        return check_access(path, work, expected)

    def records(self):
        try:
            with self.journal.open() as handle:
                jobs = json.load(handle)
        except FileNotFoundError:
            return {}
        require(isinstance(jobs, dict) and all(isinstance(j, dict) and j["code"] == c
                for c, j in jobs.items()), "invalid replacement journal")
        return jobs

    def save(self, jobs):
        atomic_write_json(str(self.journal), jobs)
        sync_dir(self.journal.parent)

    def original(self, code, folder, *, companions=()):
        require(normalize_video_id(code) == code and normalize_local_video_id(folder) == code
                and Path(folder).name == folder and not folder.startswith((".", "_")),
                "invalid library identity")
        target = self.library / folder
        matches = {d.name for d in self.library.iterdir() if d.is_dir() and
                   not d.name.startswith((".", "_")) and normalize_local_video_id(d.name) == code}
        require(folder in matches and matches <= {folder, *companions} and not target.is_symlink(),
                "ambiguous library directory")
        candidates = main_video.collect_main_video_candidates(str(target))
        require(len(candidates) == 1, "expected one local main MP4")
        path = Path(candidates[0]["path"])
        require(title_has_exact_code(code, path.name) and not self.is_promo(path.name),
                "local main filename does not confirm the work")
        for other in target.rglob("*"):
            if other.suffix.lower() in VIDEO_EXTENSIONS and other != path:
                require(not other.is_symlink() and other.stat().st_size < main_video.MAIN_VIDEO_MIN_SIZE,
                        "ambiguous local video")
        require(path == path.resolve(), "redirected original")
        return path

    def workspace_for(self, job):
        base = Path(job["workspace"])
        require(base.is_absolute() and base == base.resolve() and base.is_dir() and
                self.library != base and self.library not in base.parents and base not in self.library.parents,
                "a separate private work directory is required")
        require(re.fullmatch(r"[0-9a-f]{32}", job["request_id"]), "invalid request ID")
        work = base / job["request_id"]
        require(not work.is_symlink(), "redirected task workspace")
        if "work_identity" in job:
            info = work.stat()
            require(stat.S_ISDIR(info.st_mode) and [info.st_dev, info.st_ino] == job["work_identity"],
                    "task workspace changed")
        return work

    def admit_request(self, jobs):
        return True

    def describe_request(self, job, magnet):
        pass

    def matches_media_digest(self, path, checksum):
        return not self.verify_media_contents or digest(path) == checksum

    def check_target(self, code, folder, companions):
        self.guard(code, folder)

    def job_original(self, job):
        companions = [row["name"] for row in job.get("companions", ())]
        options = {"companions": companions} if companions else {}
        return self.original(job["code"], job["folder"], **options)

    def start(self, code, folder, magnet, scanned_original, *, companions=()):
        require(self.provider is not None and self.workspace is not None, "115 adapter required")
        require(not companions or self.supports_companions, "companions require daily handoff")
        with json_update_lock(str(self.journal)):
            jobs = self.records()
            if code in jobs or not self.admit_request(jobs):
                return False
            info_hash = magnet_info_hash(magnet)
            topics = parse_qs(urlsplit(magnet).query).get("xt", ())
            hashes = [xt for xt in topics if xt.lower().startswith("urn:btih:")]
            require(magnet.lower().startswith("magnet:?") and info_hash, "invalid selected magnet")
            require(len(hashes) == 1, "ambiguous selected magnet")
            options = {"companions": companions} if companions else {}
            path = self.original(code, folder, **options)
            companion_records = []
            for name in companions:
                require(Path(name).name == name and not name.startswith((".", "_")), "invalid companion name")
                info = (self.library / name).lstat()
                require(stat.S_ISDIR(info.st_mode), "companion is not a directory")
                companion_records.append({"name": name, "identity": stat_directory_identity(info)})
            self.check_target(code, folder, companion_records)
            before = signature(path)
            require(scanned_original == (str(path), before), "original changed since the library scan")
            request_id = self.request_key()
            work = self.workspace_for(dict(workspace=str(self.workspace), request_id=request_id))
            directory = directory_identity(path.parent)
            access = self.check_original_access(path, work.parent, probe=True)
            original_hash = digest(path) if self.verify_media_contents else ""
            require(before == signature(path), "original changed during identification")
            self.check_original_access(path, self.workspace, access)
            job = dict(code=code, folder=folder, path=str(path.relative_to(self.library)),
                       library=str(self.library), workspace=str(self.workspace), request_id=request_id,
                       source="forum-103", transport="115", info_hash=info_hash, original=before, access=access, directory=directory, old_sha256=original_hash,
                       created_at=datetime.now(timezone.utc).isoformat(),
                       phase="awaiting_receipt")
            if companion_records:
                job["companions"] = companion_records
            self.describe_request(job, magnet)
            work.mkdir(mode=0o700)
            info = work.stat()
            job["work_identity"] = [info.st_dev, info.st_ino]
            sync_dir(work.parent)
            require(directory_identity(path.parent) == directory and signature(path) == before,
                    "target changed before reservation")
            self.check_original_access(path, work, access)
            self.check_target(code, folder, companion_records)
            jobs[code] = job
            self.save(jobs)  # A crash on either side of submit permits only status lookup.
            self.provider.submit(job["request_id"], info_hash, magnet)
            return True

    terminal_phases = ("installed", "rolled_back", "remote_failed")

    def reconcile(self, log):
        failed = 0
        with json_update_lock(str(self.journal)):
            jobs = self.records()
            for job in jobs.values():
                if job["phase"] in self.terminal_phases:
                    continue
                try:
                    self.advance(jobs, job)
                except Exception as exc:
                    # Provider errors can contain credentials or signed URLs.
                    reason = str(exc) if isinstance(exc, Refused) else type(exc).__name__
                    log(f"115 {job['code']} {job['request_id']} {job['phase']}: {reason}")
                    failed += 1
        return failed

    def destination(self, job):
        require(job["library"] == str(self.library), "library root changed")
        path = self.job_original(job)
        require(str(path.relative_to(self.library)) == job["path"], "original path changed")
        require("directory" not in job or directory_identity(path.parent) == job["directory"],
                "recorded directory changed")
        return path

    def advance(self, jobs, job):
        phase = job["phase"]
        if phase in ("installing", "rolling_back"):
            return self.exchange(jobs, job)
        require(phase == "awaiting_receipt", "unknown replacement state")
        if self.stage_receipt(jobs, job):
            self.prepare_install(jobs, job)

    def stage_receipt(self, jobs, job):
        """Return None for no receipt, False while running, or True after staging."""
        receipt = self.provider.status(job["request_id"], job["info_hash"])
        if receipt is None:
            return None
        require(receipt.request_id == job["request_id"] and receipt.info_hash == job["info_hash"]
                and receipt.task_id and receipt.task_id == job.get("task_id", receipt.task_id),
                "receipt belongs to another task")
        if "task_id" not in job:
            job["task_id"] = receipt.task_id
            self.save(jobs)
        if receipt.state == "failed":
            job["phase"] = "remote_failed"
            self.save(jobs)
            raise Refused("remote task failed")
        if receipt.state == "running":
            return False
        require(receipt.state == "complete", "unconfirmed completion")
        item = select_file(receipt, job["code"], self.is_promo)
        old_sha256 = job["old_sha256"]
        require(not old_sha256 or item.sha256 != old_sha256, "remote file matches original")
        identity = asdict(item)
        if not item.sha1:
            identity.pop("sha1")  # existing SHA-256-only job journals
        require(identity == job.get("file", identity), "remote file identity changed")
        job["file"] = identity
        self.save(jobs)
        path = self.destination(job)
        original_info = path.lstat()
        require(stat_signature(original_info) == job["original"], "original identity changed")
        self.check_target(job["code"], job["folder"], job.get("companions", ()))
        work = self.workspace_for(job)
        access = self.check_original_access(path, work, job.get("access"))
        if "access" not in job:
            require(self.matches_media_digest(path, job["old_sha256"]), "legacy original content changed")
            job["access"] = access
            job["directory"] = directory_identity(path.parent)
            self.save(jobs)
        stage = work / "incoming.mp4"
        with self.provider.open_file(receipt, item) as stream:
            new_hash = receive(stream, stage, item.size, item.sha256, item.sha1)
        job["received_sha256"] = new_hash
        self.finish_download(jobs, job, stage, original_info, receipt)
        return True

    def finish_download(self, jobs, job, stage, original_info, receipt):
        self.validate_download(job, stage)

    def validate_download(self, job, stage):
        require(not job["old_sha256"] or job["received_sha256"] != job["old_sha256"],
                "remote file matches original")
        if self.verify_media_contents or self.probe_staged_video:
            require(self.validate(str(stage)), "local main video validation failed")
        if self.verify_media_contents:
            verify_full_decode(stage)

    def backup_reader(self, source):
        return source

    def swap_reader(self, source, *, restore=False):
        return source

    def verify_backup(self, job, path, backup):
        pass

    def verify_installed(self, jobs, job, path):
        pass

    def prepare_install(self, jobs, job, *, expected_stage=None):
        path = self.destination(job)
        work = self.workspace_for(job)
        stage, backup = work / "incoming.mp4", work / "original"
        self.check_original_access(path, work, job["access"])
        original_info = path.lstat()
        checksum = job["old_sha256"] if self.verify_media_contents else None
        with path.open("rb") as old:
            receive(self.backup_reader(old), backup, job["original"][2], checksum)
            require(stat_signature(os.fstat(old.fileno())) == job["original"], "original changed during backup")
        preserve_access(path, backup)
        os.utime(backup, ns=(original_info.st_atime_ns, original_info.st_mtime_ns))
        staged = signature(stage)
        require(expected_stage is None or staged == expected_stage, "downloaded file identity changed")
        preserve_access(path, stage)
        sync_file(backup)
        sync_file(stage)
        sync_dir(work)
        self.verify_backup(job, path, backup)
        job.update(phase="installing", staged=staged, backup=signature(backup))
        self.save(jobs)
        self.exchange(jobs, job)

    def local_swap_copy(self, jobs, job, source, target, checksum, field):
        # Cross-mount rename cannot be atomic. Reserve one job-specific non-media
        # sibling, then persist its exact inode before allowing the final rename.
        slot = target.with_name(f"._avgarden-{job['request_id']}-{field}.part")
        if field in job:
            require(signature(slot) == job[field] and self.matches_media_digest(slot, checksum),
                    "local swap copy changed")
            return slot
        intent = field + "_reserved"
        if not job.get(intent):
            require(not os.path.lexists(slot), "local swap slot already occupied")
            job[intent] = True
            self.save(jobs)
        if os.path.lexists(slot):
            info = slot.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid(),
                    "local swap slot identity unclear")
            slot.unlink()  # interrupted copy in our reserved slot, never follow a link
        source_info = source.lstat()
        with source.open("rb") as handle:
            expected = stat_signature(source_info)
            require(stat_signature(os.fstat(handle.fileno())) == expected, "swap source changed")
            reader = self.swap_reader(handle, restore=field == "local_restore")
            fd = os.open(slot, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                with os.fdopen(fd, "wb") as output:
                    fd = -1
                    copy_verified(reader, output, source_info.st_size,
                                  checksum if self.verify_media_contents else None)
                require(stat_signature(os.fstat(handle.fileno())) == expected, "swap source changed")
                preserve_access(source, slot)
                os.utime(slot, ns=(source_info.st_atime_ns, source_info.st_mtime_ns))
                sync_file(slot)
                sync_dir(slot.parent)
            except BaseException:
                if fd >= 0:
                    os.close(fd)
                slot.unlink(missing_ok=True)
                try:
                    sync_dir(slot.parent)
                except OSError:
                    pass
                raise
        job[field] = signature(slot)
        self.save(jobs)
        return slot

    keep_rollback_copy = False

    def exchange_finished(self, jobs, job, restore):
        job["phase"] = "rolled_back" if restore else "installed"
        job[job["phase"] + "_at"] = datetime.now(timezone.utc).isoformat()
        self.save(jobs)

    def exchange(self, jobs, job):
        restore = job["phase"] == "rolling_back"
        work = self.workspace_for(job)
        path = self.destination(job)
        before = job.get("local_install", job["staged"]) if restore else job["original"]
        field = "local_restore" if restore else "local_install"
        private_identity = job["backup"] if restore else job["staged"]
        after = job.get(field, private_identity)
        old_hash, new_hash = job["old_sha256"], job.get("received_sha256") or job["file"]["sha256"]
        before_hash, after_hash = (new_hash, old_hash) if restore else (old_hash, new_hash)
        if restore and self.keep_rollback_copy and "rollback_from" in job:
            before, before_hash = job["rollback_from"]
        source = work / ("original" if restore else "incoming.mp4")
        # Older prepared jobs must still agree with the retained original copy.
        witness = work / "original"
        if "access" not in job:
            require(witness.is_file() and signature(witness) == job["backup"]
                    and self.matches_media_digest(witness, old_hash), "legacy access evidence unavailable")
            job["access"] = access_identity(witness)
            job["directory"] = directory_identity(path.parent)
            self.save(jobs)
        check_access(path, work, job["access"])
        if not restore:
            require(access_identity(witness) == job["access"], "backup access changed")
            require(signature(witness) == job["backup"] and self.matches_media_digest(witness, old_hash), "backup changed")
        if signature(path) != after:
            require(signature(path) == before and self.matches_media_digest(path, before_hash),
                    "destination changed before exchange")
            require(signature(source) == private_identity and self.matches_media_digest(source, after_hash),
                    "source changed before exchange")
            with self.preserve_folder(self.library / job["folder"]):
                self.guard(job["code"], job["folder"])
                require(self.destination(job) == path and signature(path) == before and
                        signature(source) == private_identity, "exchange identity changed")
                check_access(path, work, job["access"])
                require(access_identity(source) == job["access"], "swap source access changed")
                if field + "_reserved" not in job and not (restore and self.keep_rollback_copy):
                    try:
                        os.replace(source, path)
                    except OSError as exc:
                        if exc.errno != errno.EXDEV:
                            raise
                    else:
                        source = None
                if source is not None:
                    slot = self.local_swap_copy(jobs, job, source, path, after_hash, field)
                    self.guard(job["code"], job["folder"])
                    require(self.destination(job) == path and signature(path) == before and
                            signature(slot) == job[field], "local exchange identity changed")
                    check_access(path, work, job["access"])
                    require(access_identity(slot) == job["access"], "local copy access changed")
                    os.replace(slot, path)
                    after = job[field]
        require(signature(path) == after and self.matches_media_digest(path, after_hash), "exchange not confirmed")
        check_access(path, work, job["access"])
        sync_dir(path.parent)
        if not restore:
            self.verify_installed(jobs, job, path)
        if not restore and field in job and (work / "incoming.mp4").exists():
            require(signature(work / "incoming.mp4") == private_identity, "private stage changed")
            (work / "incoming.mp4").unlink()
        sync_dir(work)
        self.exchange_finished(jobs, job, restore)

    def rollback(self, request_id, *, workflow=None):
        with json_update_lock(str(self.journal)):
            jobs = self.records()
            matches = [j for j in jobs.values() if j["request_id"] == request_id]
            require(len(matches) == 1, "unknown replacement request")
            job = matches[0]
            require(workflow is None or job.get("workflow") == workflow, "replacement workflow mismatch")
            require(not job.get("local_cleanup_complete") and job["phase"] != "cleaning",
                    "verified installation committed; rollback backup released")
            if job["phase"] == "rolled_back":
                path = self.destination(job)
                require(signature(path) == job.get("local_restore", job["backup"])
                        and self.matches_media_digest(path, job["old_sha256"]),
                        "restored original changed")
                return
            if job["phase"] == "installing":
                # Never initiate a forward swap in response to rollback.
                require(signature(self.destination(job)) == job.get("local_install", job["staged"]),
                        "installation has not occurred")
            else:
                require(job["phase"] in ("installed", "rolling_back"), "job cannot be rolled back")
            job["phase"] = "rolling_back"
            self.save(jobs)
            self.exchange(jobs, job)
