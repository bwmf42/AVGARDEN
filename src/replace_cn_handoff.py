"""File and identity checks shared by approved and daily 115 handoffs."""
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
import json
import os
import re
import stat
import tempfile

import replace_chinese as rc
from src import replace_cn_cloud as cloud
from src.replace_cn_cloud import require
from video_id import normalize_local_video_id, normalize_video_id, title_has_exact_code


GUARD_QUEUE_MAX_BYTES = 8 * 1024 * 1024
HANDOFF_FIELDS = frozenset({"request_id", "code", "path", "task_id", "file", "received_sha256", "staged"})


DAILY_HANDOFF_FIELDS = frozenset({"folder", "original", "access", "directory", "old_sha256",
                                 "info_hash", "source", "magnet_sha256", "companions"})


def verify_companions(companions, code, folder):
    require(type(companions) is list and (not companions or rc.is_bare_original(folder, code)),
            "invalid companions")
    seen = set()
    for row in companions:
        require(type(row) is dict and row.keys() == {"name", "identity"}, "invalid companion record")
        name, identity = row["name"], row["identity"]
        require(isinstance(name, str) and name not in seen and not name.startswith((".", "_"))
                and all(c.isprintable() and c not in "/\\" for c in name)
                and rc.is_u_companion(name, code), "invalid companion name")
        require(type(identity) is list and len(identity) == 5
                and all(type(i) is int and i >= 0 for i in identity) and identity[-1] <= 0o7777,
                "invalid companion identity")
        seen.add(name)


def verify_daily_path(path, code, folder):
    require(isinstance(path, str) and isinstance(code, str), "invalid target identity")
    parts = path.split("/")
    require(len(parts) == 2 and all(p and not p.startswith((".", "_")) and "\\" not in p
            and all(c.isprintable() for c in p) for p in parts), "invalid target relative path")
    dirname, name = parts
    require(dirname == folder and code and normalize_video_id(code) == normalize_local_video_id(folder) == code
            and title_has_exact_code(code, name) and name.lower().endswith(".mp4")
            and not rc.is_promo_video(name), "target identity mismatch")


def read_regular(path, limit, owner=None):
    require(path == path.resolve(), "redirected input")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= limit,
                "unexpected input type or length")
        if owner is not None:
            require(info.st_uid == owner and stat.S_IMODE(info.st_mode) in (0o400, 0o440),
                    "approval permissions unsuitable")
        data = stream.read(limit + 1)
        require(len(data) == info.st_size, "input changed")
        return data


def mapping(pairs):
    result = dict(pairs)
    require(len(pairs) == len(result), "duplicate input field")
    return result


def target_queue_idle(guard, code, *, companions=()):
    companion_names = {name.upper() for name in companions}

    def matches(value):
        return normalize_video_id(value) == code or value.strip().upper() in companion_names

    def read_text(name):
        try:
            return read_regular(guard / name, GUARD_QUEUE_MAX_BYTES).decode("utf-8")
        except FileNotFoundError:
            raise cloud.Refused(f"required guard unavailable: {name}") from None
        except (OSError, UnicodeDecodeError, cloud.Refused):
            raise cloud.Refused(f"unreadable guard: {name}") from None

    def reject_constant(_):
        raise cloud.Refused("invalid JSON constant")

    def read_json(name, error):
        data = read_text(name)
        try:
            return json.loads(data, object_pairs_hook=mapping, parse_constant=reject_constant)
        except (ValueError, RecursionError):
            raise cloud.Refused(error) from None

    queue_error = "queue state unrecognized"
    queue = read_json("queue_state.json", queue_error)
    require(isinstance(queue, list), queue_error)
    for row in queue:
        require(isinstance(row, dict) and isinstance(row.get("code"), str)
                and isinstance(row.get("status"), str), queue_error)
        if matches(row["code"]):
            require(row["status"] in ("done", "failed"), "target active in queue state")

    for name, reason in (("download_queue.txt", "target queued locally"),
                         ("current_download.txt", "target is the current local download")):
        for line in read_text(name).splitlines():
            line = line.strip()
            if line:
                require(not matches(line), reason)

    pending_error = "Chinese pending state unrecognized"
    pending = read_json("chinese_pending.json", pending_error)
    require(isinstance(pending, dict), pending_error)
    for item in pending.values():
        avid = item.get("avid") if isinstance(item, dict) else item
        require(isinstance(avid, str), pending_error)
        require(not matches(avid), "target has a pending Chinese replacement")


@contextmanager
def preserve_sample_folder(path):
    # Snapshot just this directory. The generic date restorer opens a library-wide ledger.
    before = path.stat()
    try:
        yield
    finally:
        after = path.lstat()
        if (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino):
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns), follow_symlinks=False)


class HandoffPublisher:
    def handoff_keys(self, job):
        return HANDOFF_FIELDS | self.handoff_fields

    def finish_stage(self, rows, job):
        work = self.workspace_for(job)
        stage = work / "incoming.mp4"
        os.chmod(stage, 0o640)
        os.chmod(work, 0o750)
        cloud.sync_file(stage)
        cloud.sync_dir(work)
        job.update(phase="staged", staged=cloud.signature(stage))
        self.save(rows)

    def publish_handoff(self, job):
        work = self.workspace_for(job)
        handoff = work / "handoff.json"
        record = {key: job[key] for key in self.handoff_keys(job)}
        require(cloud.signature(work / "incoming.mp4") == record["staged"], "staged file changed")
        if os.path.lexists(handoff):
            require(json.loads(read_regular(handoff, 65536), object_pairs_hook=mapping) == record,
                    "handoff changed")
            cloud.sync_dir(work)  # also seals a rename interrupted before fsync
            return
        require(self.matches_media_digest(work / "incoming.mp4", record["received_sha256"]),
                "staged digest changed")
        publish_json(handoff, record, 0o640)


def publish_json(path, record, mode):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".publish-", delete=False) as out:
        pending = Path(out.name)
        try:
            json.dump(record, out)
            out.flush()
            os.fchmod(out.fileno(), mode)
            os.fsync(out.fileno())
            os.replace(pending, path)
            cloud.sync_dir(path.parent)
        finally:
            pending.unlink(missing_ok=True)


def env_positive(name, default=""):
    value = os.environ.get(name, default)
    require(re.fullmatch(r"[0-9]+", value) and int(value) > 0, f"{name} must be a positive integer")
    return int(value)


def local_day(value):
    moment = datetime.fromisoformat(value)
    require(moment.tzinfo is not None, "journal timestamp must include time zone")
    return moment.astimezone().date()


DONE_FIELDS = frozenset({"request_id", "code", "sha256", "installed_at"})


def read_completion(path, job):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (0, 0, 0o644),
                "invalid completion file permissions")
        raw = stream.read(65537)
        require(len(raw) == info.st_size <= 65536, "invalid completion file length")
    record = json.loads(raw, object_pairs_hook=mapping)
    allowed = {row["name"] for row in job.get("companions", ())}
    require(type(record) is dict and (record.keys() == DONE_FIELDS | {"companions_deleted"}
            or (not allowed and record.keys() == DONE_FIELDS))
            and record["request_id"] == job["request_id"] and record["code"] == job["code"]
            and record["sha256"] == job["received_sha256"], "completion does not match handoff")
    deleted = record.get("companions_deleted", [])
    require(type(deleted) is list and all(isinstance(name, str) and name in allowed for name in deleted)
            and len(deleted) == len(set(deleted))
            and deleted == job.get("companions_deleted", deleted), "invalid companion completion")
    local_day(record["installed_at"])
    return record


@contextmanager
def handoff_file(directory_fd, name, uid, gid):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == uid
                and info.st_gid == gid and stat.S_IMODE(info.st_mode) == 0o640,
                "invalid handoff file permissions")
        yield stream, info


@contextmanager
def open_transfer(path, uid, gid, validate):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        require(info.st_uid == uid and info.st_gid == gid and stat.S_IMODE(info.st_mode) == 0o750,
                "invalid handoff directory permissions")
        with handoff_file(fd, "handoff.json", uid, gid) as (stream, info):
            raw = stream.read(65537)
            require(len(raw) == info.st_size <= 65536, "invalid handoff length")
        record = json.loads(raw, object_pairs_hook=mapping)
        old_sha256, info_hash = validate(record)
        checksum = record["received_sha256"]
        require(isinstance(checksum, str) and re.fullmatch(r"[0-9a-f]{64}", checksum) and checksum != old_sha256
                and isinstance(record["task_id"], str) and record["task_id"], "invalid handoff digest or task")
        item = cloud.CloudFile(**record["file"])
        receipt = cloud.Receipt(record["request_id"], info_hash, record["task_id"], "complete", (item,))
        cloud.select_file(receipt, record["code"], rc.is_promo_video)
        require(not item.sha256 or item.sha256 == checksum, "handoff file digest differs from receipt")
        with handoff_file(fd, "incoming.mp4", uid, gid) as (stream, info):
            require(cloud.stat_signature(info) == record["staged"] and info.st_size == item.size,
                    "staged file identity changed")
            yield record, stream, item
    finally:
        os.close(fd)
