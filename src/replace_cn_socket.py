"""Private Linux socket client for the dedicated replacement job."""
from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import secrets
import socket
import struct

from src.replace_cn_cloud import CloudFile, Receipt, require, sync_dir


def frame(stream):
    line = stream.readline(4 * 1024 * 1024 + 1)
    require(len(line) <= 4 * 1024 * 1024 and line.endswith(b"\n"), "incomplete private frame")
    value = json.loads(line)
    require(isinstance(value, dict) and "error" not in value, "private operation unconfirmed")
    return value


class MemberStream:
    def __init__(self, stream, size):
        self.stream, self.remaining = stream, size

    def read(self, size):
        if not self.remaining:
            return b""
        data = self.stream.read(min(size, self.remaining))
        require(data, "short private stream")
        self.remaining -= len(data)
        return data


class PeachSocketProvider:
    def __init__(self, path, peer, claims):
        self.path, self.peer, self.claims = str(path), peer, Path(claims)
        require(hasattr(socket, "SO_PEERCRED") and os.geteuid() != 0
                and min(peer) > 0 and peer[0] != os.geteuid(), "dedicated Linux identity required")
        self.claims.mkdir(mode=0o700, exist_ok=True)
        info = self.claims.lstat()
        require(self.claims == self.claims.resolve() and info.st_uid == os.geteuid()
                and not info.st_mode & 0o077, "private claim storage required")

    def claim_path(self, key):
        require(re.fullmatch("[0-9a-f]{32}", key), "invalid private request")
        return self.claims / key

    @contextmanager
    def call(self, method, key, info_hash, **args):
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(60)
            conn.connect(self.path)
            _, uid, gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            require((uid, gid) == self.peer, "private service identity mismatch")
            with conn.makefile("rwb") as stream:
                require(frame(stream) == {"ready": 1}, "caller identity rejected")
                claim = self.claim_path(key)
                require(claim.is_file(), "legacy or interrupted request needs verified enrollment")
                proof = claim.read_text()
                request = dict(method=method, request_id=key, info_hash=info_hash, proof=proof, **args)
                line = json.dumps(request).encode() + b"\n"
                require(len(line) <= 65536, "request too large")
                stream.write(line)
                stream.flush()
                yield stream

    def create_proof(self, key):
        path = self.claim_path(key)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as out:
            out.write(secrets.token_hex(32))
            out.flush()
            os.fsync(out.fileno())
        sync_dir(self.claims)

    def submit(self, key, info_hash, magnet):
        self.create_proof(key)
        with self.call("submit", key, info_hash, magnet=magnet) as stream:
            require(frame(stream) == {"ok": True}, "submission acknowledgement unavailable")

    def status(self, key, info_hash):
        with self.call("status", key, info_hash) as stream:
            result = frame(stream)["result"]
        if result is None:
            return None
        return Receipt(result["request_id"], result["info_hash"], result["task_id"], result["state"],
                       tuple(CloudFile(**f) for f in result["files"]))

    @contextmanager
    def open_file(self, receipt, item):
        with self.call("open_member", receipt.request_id, receipt.info_hash,
                       task_id=receipt.task_id, file_id=item.file_id) as stream:
            expected = asdict(item)
            del expected["sha256"]
            require(frame(stream) == {"member": expected}, "stream member changed")
            member = MemberStream(stream, item.size)
            yield member
            require(member.remaining == 0 and frame(stream) == {"complete": True}, "private stream unconfirmed")
