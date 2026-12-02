"""The CloudDrive2 operations used by A/GARDEN's 115 replacement."""

from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException, HTTPSConnection
import io
import json
import posixpath
import re
import struct
import time
from urllib.parse import parse_qs, urlsplit

from qb_file_selection import magnet_info_hash
from src.replace_cn_cloud import CloudFile, Receipt, Refused, require, sync_dir
from weekly_store import atomic_write_json


SERVICE = "/clouddrive.CloudDriveFileSrv/"
MAX_RESPONSE = 8 * 1024 * 1024
CHECK_FOLDER_AFTER_SECS = 10
DOWNLOAD_BYTES_PER_SECOND = 24 * 1024 * 1024
HEALTH_INTERVAL = 15
DEFAULT_HEALTH_URL = "http://server:31471/api/version"


class ServerUnhealthy(Refused):
    pass


class DownloadHealth:
    def __init__(self, url, timeout):
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            raise Refused("invalid direct 115 Server health URL") from None
        require(parts.scheme in ("http", "https") and parts.hostname and parts.username is None
                and not parts.fragment, "invalid direct 115 Server health URL")
        self.connect = HTTPSConnection if parts.scheme == "https" else HTTPConnection
        self.host, self.port, self.timeout = parts.hostname, port, timeout
        self.route = parts.path or "/"
        if parts.query:
            self.route += "?" + parts.query

    def check(self):
        # One direct GET, with no redirects, proxies or automatic retries.
        connection = self.connect(self.host, self.port, timeout=self.timeout)
        try:
            connection.request("GET", self.route)
            with connection.getresponse() as response:
                healthy = response.status == 200
        except (OSError, HTTPException):
            healthy = False
        finally:
            connection.close()
        if not healthy:
            raise ServerUnhealthy("paused direct 115 transfer: Server health probe failed")


class PacedDownload:
    def __init__(self, stream, health, last_probe):
        self.stream, self.health, self.last_probe = stream, health, last_probe

    def read(self, count):
        if self.health is not None and time.monotonic() - self.last_probe >= HEALTH_INTERVAL:
            self.health.check()
            self.last_probe = time.monotonic()
        start = time.monotonic()
        block = self.stream.read(count)
        delay = len(block) / DOWNLOAD_BYTES_PER_SECOND - (time.monotonic() - start)
        if delay > 0:
            time.sleep(delay)
        return block


def varint(value):
    require(isinstance(value, int) and not isinstance(value, bool) and 0 <= value < (1 << 64),
            "invalid CloudDrive2 protobuf integer")
    encoded = bytearray()
    while value > 127:
        encoded.append((value & 127) | 128)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def varint_field(number, value):
    return varint(number << 3) + varint(value)


def text_field(number, value):
    encoded = value.encode("utf-8")
    return varint(number << 3 | 2) + varint(len(encoded)) + encoded


class Fields(dict):
    """Decode the fields needed from the published CloudDrive2 protobuf schema."""

    def __init__(self, encoded):
        super().__init__()
        stream = io.BytesIO(encoded)

        def read_varint(first=None):
            value = 0
            for shift in range(0, 70, 7):
                octet = first if shift == 0 and first is not None else stream.read(1)
                require(octet and (shift < 63 or octet[0] < 2), "invalid CloudDrive2 protobuf integer")
                value |= (octet[0] & 127) << shift
                if octet[0] < 128:
                    return value

        while first := stream.read(1):
            key = read_varint(first)
            number, wire = key >> 3, key & 7
            require(number and wire in (0, 1, 2, 5), "invalid CloudDrive2 protobuf field")
            if wire == 0:
                value = read_varint()
            else:
                size = read_varint() if wire == 2 else (8 if wire == 1 else 4)
                require(size <= len(encoded) - stream.tell(), "incomplete CloudDrive2 protobuf field")
                value = stream.read(size)
            self.setdefault(number, []).append(value)

    def one(self, number, default):
        values = self.get(number, ())
        if not values:
            return default
        require(len(values) == 1 and type(values[0]) is type(default), "invalid CloudDrive2 response field")
        return values[0]

    def text(self, number):
        return self.one(number, b"").decode("utf-8")

    def message(self, number):
        return Fields(self.one(number, b""))

    def messages(self, number):
        for value in self.get(number, ()):
            require(isinstance(value, bytes), "invalid CloudDrive2 response message")
            yield Fields(value)


def grpc_frames(data):
    while data:
        require(len(data) >= 5 and data[0] == 0, "invalid CloudDrive2 gRPC frame")
        length, = struct.unpack_from(">I", data, 1)
        require(length <= len(data) - 5, "incomplete CloudDrive2 gRPC frame")
        yield Fields(data[5:5 + length])
        data = data[5 + length:]


class CloudDriveClient:
    def __init__(self, url, token):
        parts = urlsplit(url)
        require(parts.scheme in ("http", "https") and parts.hostname and parts.port
                and parts.username is None and parts.path in ("", "/") and not parts.query
                and not parts.fragment, "CloudDrive2 must be an HTTP(S) origin with a port")
        require(token and token.isascii() and token.isprintable() and not any(c.isspace() for c in token),
                "invalid CloudDrive2 credential")
        self.scheme, self.origin = parts.scheme, parts.netloc
        self.url = f"{self.scheme}://{self.origin}"
        self.token = token

    def rpc(self, name, payload, *, missing=False):
        from curl_cffi import Curl, CurlHttpVersion, CurlInfo, CurlOpt

        body, headers = io.BytesIO(), io.BytesIO()

        def write(data):
            if body.tell() + len(data) > MAX_RESPONSE:
                return 0
            return body.write(data)

        curl = Curl()
        frame = struct.pack(">BI", 0, len(payload)) + payload
        try:
            for option, value in (
                (CurlOpt.URL, self.url + SERVICE + name),
                (CurlOpt.HTTP_VERSION, CurlHttpVersion.V2_PRIOR_KNOWLEDGE),
                (CurlOpt.PROXY, ""),
                (CurlOpt.TIMEOUT, 30),
                (CurlOpt.POST, 1),
                (CurlOpt.POSTFIELDS, frame),
                (CurlOpt.POSTFIELDSIZE, len(frame)),
                (CurlOpt.HTTPHEADER, [b"content-type: application/grpc", b"te: trailers",
                                      ("authorization: Bearer " + self.token).encode("ascii")]),
                (CurlOpt.WRITEFUNCTION, write),
                (CurlOpt.HEADERDATA, headers),
            ):
                curl.setopt(option, value)
            curl.perform()
            status = curl.getinfo(CurlInfo.RESPONSE_CODE)
        except Exception:
            raise Refused("CloudDrive2 RPC transport failed") from None
        finally:
            curl.close()
        trailers = [line.split(b":", 1)[1].strip() for line in headers.getvalue().splitlines()
                    if line.lower().startswith(b"grpc-status:")]
        if missing and status == 200 and trailers == [b"5"]:
            return []
        require(status == 200 and trailers == [b"0"], "CloudDrive2 RPC rejected or incomplete")
        return list(grpc_frames(body.getvalue()))

    def unary(self, name, payload, *, missing=False):
        rows = self.rpc(name, payload, missing=missing)
        if missing and not rows:
            return None
        require(len(rows) == 1, "invalid CloudDrive2 unary result")
        return rows[0]

    def find(self, path):
        parent, name = posixpath.split(path)
        row = self.unary("FindFileByPath", text_field(1, parent) + text_field(2, name), missing=True)
        return None if row is None or not row.text(1) else Entry.from_fields(row)

    def children(self, path):
        replies = self.rpc("GetSubFiles", text_field(1, path) + b"\x10\x01")
        return [Entry.from_fields(row) for reply in replies for row in reply.messages(1)]

    def tasks(self, path):
        return list(self.unary("ListOfflineFilesByPath", text_field(1, path) + b"\x10\x01").messages(1))

    def create(self, parent, name):
        row = self.unary("CreateFolder", text_field(1, parent) + text_field(2, name))
        result = row.message(2)
        require(result.one(1, 0) == 1 and not result.text(2), "CloudDrive2 could not reserve the 115 folder")
        return row.message(1).text(1)

    def delete(self, path):
        result = self.unary("DeleteFile", text_field(1, path))
        require(result.one(1, 0) == 1 and not result.text(2), "CloudDrive2 deletion unconfirmed")

    def add_offline(self, magnet, path):
        require(isinstance(magnet, str) and magnet.lower().startswith("magnet:?")
                and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in magnet),
                "invalid CloudDrive2 offline magnet")
        require(isinstance(path, str) and path.startswith("/") and len(path.split("/")) >= 3
                and all(part not in ("", ".", "..") for part in path[1:].split("/"))
                and "\\" not in path and all(ord(c) >= 32 and ord(c) != 127 for c in path),
                "invalid CloudDrive2 offline destination")
        payload = text_field(1, magnet) + text_field(2, path) + varint_field(3, CHECK_FOLDER_AFTER_SECS)
        row = self.unary("AddOfflineFiles", payload)
        require(row.one(1, 0) == 1 and not row.text(2), "CloudDrive2 115 submission unconfirmed")

    @contextmanager
    def open_file(self, path, size):
        row = self.unary("GetDownloadUrlPath", text_field(1, path))
        raw = row.text(1)
        require(raw.startswith("/static/") and "\\" not in raw and "#" not in raw
                and all(ord(c) >= 32 for c in raw), "invalid CloudDrive2 file route")
        route = raw.replace("{SCHEME}", self.scheme).replace("{HOST}", self.origin).replace("{PREVIEW}", "false")
        require("{" not in route and "}" not in route, "unsupported CloudDrive2 file route")
        connection = (HTTPSConnection if self.scheme == "https" else HTTPConnection)(self.origin, timeout=30)
        try:
            connection.request("GET", route, headers={"Accept-Encoding": "identity"})
            with connection.getresponse() as response:
                require(response.status == 200 and response.getheader("Content-Length") == str(size)
                        and response.getheader("Content-Encoding", "identity") == "identity"
                        and response.getheader("Content-Range") is None, "incomplete CloudDrive2 file response")
                yield response
        finally:
            connection.close()


@dataclass(frozen=True)
class Entry:
    id: str
    name: str
    path: str
    size: int
    account: tuple
    is_directory: bool
    sha1: str
    can_offline_download: bool = False
    can_manage_offline: bool = False

    @classmethod
    def from_fields(cls, row):
        account = row.message(9)
        hashes = {item.one(1, 0): item.text(2) for item in row.messages(70)}
        return cls(row.text(1), row.text(2), row.text(3), row.one(4, 0),
                   (account.text(1).casefold(), account.text(2)), bool(row.one(30, 0)),
                   hashes.get(2, "").lower(), bool(row.one(66, 0)), bool(row.one(75, 0)))

    def verify(self, location, account):
        require(self.id and self.path == location and self.name == posixpath.basename(location)
                and self.account == account, "CloudDrive2 object identity changed")


class Direct115Provider:
    def __init__(self, client, parent, workspace, *, health_url=DEFAULT_HEALTH_URL, health_timeout=10):
        self.client, self.parent, self.workspace = client, parent, workspace
        self.health = DownloadHealth(health_url, health_timeout)
        require(parent.startswith("/") and len(parent.split("/")) >= 3 and
                all(part not in ("", ".", "..") for part in parent[1:].split("/"))
                and "\\" not in parent and all(ord(c) >= 32 and ord(c) != 127 for c in parent),
                "configure a dedicated CloudDrive2 115 directory")

    def paths(self, key):
        require(re.fullmatch(r"[0-9a-f]{32}", key), "invalid direct 115 request")
        name = "replace-" + key
        return self.parent + "/" + name, self.workspace / key / "cloud-folder.json"

    def submit(self, key, info_hash, magnet):
        path, evidence = self.paths(key)
        require(isinstance(info_hash, str) and re.fullmatch(r"[0-9a-f]{40}", info_hash),
                "invalid direct 115 magnet")
        require(isinstance(magnet, str) and magnet.lower().startswith("magnet:?")
                and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in magnet),
                "invalid direct 115 magnet")
        topics = parse_qs(urlsplit(magnet).query).get("xt", ())
        hashes = [xt for xt in topics if xt.lower().startswith("urn:btih:")]
        require(len(hashes) == 1 and magnet_info_hash(magnet) == info_hash, "invalid direct 115 magnet")
        require(not evidence.exists(), "115 request folder already exists")
        parent = self.client.find(self.parent)
        require(parent and parent.id and parent.is_directory and parent.path == self.parent
                and parent.name == posixpath.basename(self.parent)
                and parent.account[0] in ("115", "115open") and parent.account[1]
                and parent.can_offline_download and parent.can_manage_offline,
                "CloudDrive2 115 parent unavailable")
        name = posixpath.basename(path)
        conflicts = [item for item in self.client.children(self.parent)
                     if item.name.casefold() == name.casefold()]
        require(not conflicts and self.client.find(path) is None, "115 request folder already exists")
        folder_id = self.client.create(self.parent, name)
        folder = self.client.find(path)
        require(folder and folder.is_directory and folder.id == folder_id
                and folder.id.isascii() and folder.id.isdecimal()
                and folder.can_offline_download and folder.can_manage_offline,
                "115 request folder not confirmed")
        folder.verify(path, parent.account)
        require(not self.client.children(path) and not self.client.tasks(path), "115 request folder not empty")
        require(not evidence.exists(), "115 request folder already exists")
        atomic_write_json(str(evidence), {"folder": folder.id, "parent_id": parent.id, "path": path, "account": list(parent.account),
                                         "info_hash": info_hash})
        sync_dir(evidence.parent)
        self.client.add_offline(magnet, path)

    def status(self, key, info_hash):
        path, evidence = self.paths(key)
        try:
            record = json.loads(evidence.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        require(record["path"] == path and record["info_hash"] == info_hash, "115 request directory binding changed")
        folder = self.client.find(path)
        account = tuple(record["account"])
        require(folder and folder.is_directory and folder.id == record["folder"], "115 request folder changed")
        folder.verify(path, account)
        rows = self.client.tasks(path)
        if not rows:
            return None
        require(len(rows) == 1, "ambiguous 115 task receipt")
        task = rows[0]
        identifiers = [task.text(5).lower()] if task.text(5) else []
        if task.text(3):
            identifiers.append(magnet_info_hash(task.text(3)))
        require(identifiers and all(h == info_hash for h in identifiers)
                and task.text(8) == folder.id, "115 receipt belongs to another task")
        remote_status = task.one(4, 0)
        states = {0: "running", 1: "running", 2: "complete", 3: "failed"}
        require(remote_status in states, "unknown 115 task status")
        state = states[remote_status]
        # The private folder and info hash are stable even before 115 assigns its downloaded file ID.
        task_id = f"{folder.id}:{info_hash}"
        files, directories = (), ()
        if state == "complete":
            members = self.members(path, account, folder.id)
            roots = [rel for rel in members if "/" not in rel]
            require(len(roots) == 1 and members[roots[0]][0] == task.text(6), "115 completed root not confirmed")
            files = tuple(CloudFile(fid, rel, size, sha1=sha1) for rel, (fid, size, sha1) in sorted(members.items())
                          if size is not None)
            directories = tuple((rel, fid) for rel, (fid, size, _) in sorted(members.items()) if size is None)
            require(files and sum(item.size for item in files) == task.one(2, 0), "115 completed manifest size changed")
        return Receipt(key, info_hash, task_id, state, files, directories)

    def members(self, root, account, root_id):
        pending = [(root, item) for item in self.client.children(root)]
        members, seen, names = {}, {root_id}, set()
        while pending:
            parent, item = pending.pop()
            require(item.name not in ("", ".", "..") and "/" not in item.name and "\\" not in item.name
                    and all(ord(c) >= 32 and ord(c) != 127 for c in item.name)
                    and item.id and item.id not in seen and len(seen) < 1000, "ambiguous 115 member identity")
            item.verify(parent + "/" + item.name, account)
            seen.add(item.id)
            rel = item.path[len(root) + 1:]
            require(rel.casefold() not in names, "ambiguous 115 member path")
            names.add(rel.casefold())
            members[rel] = [item.id, None if item.is_directory else item.size, "" if item.is_directory else item.sha1]
            if item.is_directory:
                pending.extend((item.path, child) for child in self.client.children(item.path))
        return members

    def cleanup(self, job, checkpoint):
        root, _ = self.paths(job["request_id"])
        binding = job["cloud_folder"]
        account = tuple(binding["account"])
        require(root == binding["path"] and binding["info_hash"] == job["info_hash"]
                and job["task_id"] == binding["folder"] + ":" + job["info_hash"], "115 cleanup binding changed")
        parent = self.client.find(self.parent)
        require(parent and parent.is_directory and parent.id == binding["parent_id"], "115 cleanup parent changed")
        parent.verify(self.parent, account)
        root_identity = [binding["folder"], None, ""]
        remaining = job["cloud_remaining"]
        require(not remaining or remaining.get("") == root_identity, "115 cleanup root evidence missing")
        folder = self.client.find(root)
        actual = {}
        if folder is not None:
            require(folder.is_directory and folder.id == binding["folder"], "115 cleanup folder changed")
            folder.verify(root, account)
            actual = self.members(root, account, folder.id)
            actual[""] = root_identity
        intent = job.get("cloud_deleting")
        if folder is not None:
            self.check_cleanup_task(job, root, allow_absent=(intent is not None or
                                    len(remaining) <= job["cloud_member_count"]))
        # Only the object of a durable in-flight delete may already be absent.
        if intent in remaining and intent not in actual:
            require(actual == {p: v for p, v in remaining.items() if p != intent},
                    "115 cleanup contents changed")
            self.confirm_absent(root if not intent else root + "/" + intent)
            del remaining[intent]
            del job["cloud_deleting"]
            checkpoint()
        require(actual == remaining, "115 cleanup contents changed")
        for rel in sorted(remaining, key=lambda r: (r.count("/") + 1 if r else 0, r), reverse=True):
            item_id, size, sha1 = remaining[rel]
            path = root + "/" + rel if rel else root
            # CloudDrive2 deletes by path. Check the enclosing request and the exact object immediately beforehand.
            container = self.client.find(root)
            require(container and container.is_directory and container.id == binding["folder"],
                    "115 cleanup folder changed")
            container.verify(root, account)
            entry = self.client.find(path)
            require(entry and entry.id == item_id and entry.is_directory == (size is None),
                    "115 cleanup object changed")
            entry.verify(path, account)
            if entry.is_directory:
                if not rel:
                    self.check_cleanup_task(job, root, allow_absent=True)
                require(not self.client.children(path), "115 cleanup directory contains additional objects")
            else:
                require(entry.size == size and entry.sha1 == sha1, "115 cleanup file changed")
            job["cloud_deleting"] = rel
            checkpoint()
            self.client.delete(path)
            self.confirm_absent(path)
            del remaining[rel]
            del job["cloud_deleting"]
            checkpoint()
        job["cloud_cleanup"] = "done"
        checkpoint()

    def check_cleanup_task(self, job, root, *, allow_absent):
        rows = self.client.tasks(root)
        if allow_absent and not rows:
            return
        require(len(rows) == 1, "115 cleanup task changed")
        task = rows[0]
        hashes = [task.text(5).lower()] if task.text(5) else []
        if task.text(3):
            hashes.append(magnet_info_hash(task.text(3)))
        require(hashes and all(h == job["info_hash"] for h in hashes)
                and task.text(6) == job["cloud_root_member_id"] and task.text(8) == job["cloud_folder"]["folder"]
                and task.one(4, 0) == 2, "115 cleanup task binding changed")

    def confirm_absent(self, path):
        require(self.client.find(path) is None and
                not any(item.name.casefold() == posixpath.basename(path).casefold()
                        for item in self.client.children(posixpath.dirname(path))),
                "115 deletion not confirmed")

    @contextmanager
    def open_file(self, receipt, item):
        root, _ = self.paths(receipt.request_id)
        path = root + "/" + item.path
        self.health.check()
        last_probe = time.monotonic()
        with self.client.open_file(path, item.size) as response:
            yield PacedDownload(response, self.health, last_probe)
        require(self.status(receipt.request_id, receipt.info_hash) == receipt, "115 completed receipt changed during read")
