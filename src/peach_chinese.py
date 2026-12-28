"""Hand exact Chinese-edition magnets to Peach and safely install landed MP4s."""

import json
import os
import re
import stat
import tempfile
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from src.media_dates import preserve_directory
from weekly_store import atomic_write_json, json_update_lock


class ReplacementError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class PeachClient:
    def __init__(self, base, token, provider, target):
        parts = urllib.parse.urlsplit(base)
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                or parts.path not in ("", "/") or parts.query or parts.fragment):
            raise ReplacementError("Set CHINESE_PEACH_URL to a Peach HTTP(S) origin")
        if not target.startswith("/") or any(x in ("", ".", "..") for x in target[1:].split("/")):
            raise ReplacementError("Set CHINESE_PEACH_TARGET to a dedicated existing 115 subdirectory")
        if provider != "115" and not provider.startswith("clouddrive:"):
            raise ReplacementError("Select the 115 provider key from Peach")
        self.base, self.provider, self.target = base.rstrip("/"), provider, target
        self.headers = {"X-Token": token} if token else {}
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def request(self, route, params=None, body=None, timeout=20):
        url = self.base + route + ("?" + urllib.parse.urlencode(params) if params else "")
        headers = dict(self.headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers)
        return self.opener.open(req, timeout=timeout)

    def json(self, route, params=None, body=None):
        with self.request(route, params, body) as response:
            return json.load(response)

    def tasks(self):
        before = None
        for _ in range(100):
            page = self.json("/api/downloads", {"limit": 100, **({"before_id": before} if before else {})})
            if before is None:
                channel = next((x for x in page["providers"] if x["key"] == self.provider), None)
                parent = str((channel or {}).get("target") or "").rstrip("/")
                if not (page["available"] and channel and channel["configured"] and parent
                        and (channel.get("source") == "115" or self.provider == "115")
                        and self.target.startswith(parent + "/")):
                    raise ReplacementError("Peach 115 and the dedicated replacement directory are unavailable")
            yield from page["tasks"]
            if not page["has_more"]:
                return
            cursor = page["next_before_id"]
            if type(cursor) is not int or cursor < 1 or (before and cursor >= before):
                raise ReplacementError("Invalid Peach task cursor")
            before = cursor
        raise ReplacementError("Peach task history exceeds the safe reconciliation limit")

    def submit(self, magnet, row):
        response = self.json("/api/downloads", body={
            "magnet": magnet, "code": row["code"], "provider": self.provider,
            "target": self.target, "origin": row["origin"],
        })
        return response["task"], response["outcome"]

    def copy_asset(self, asset, handle):
        size = asset["size"]
        with self.request("/stream", {"id": asset["id"]}, timeout=90) as response:
            if (response.status != 200 or response.headers.get_content_type() != "video/mp4"
                    or response.headers.get("Content-Length") != str(size)
                    or not response.headers.get("Last-Modified") or not response.headers.get("ETag")
                    or any(response.headers.get(name) for name in (
                        "Content-Range", "Content-Encoding", "X-Peach-Transcoded"))):
                raise ReplacementError("Peach did not serve a complete original MP4")
            remaining = size
            while remaining:
                chunk = response.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ReplacementError("Peach MP4 ended before the expected size")
                handle.write(chunk)
                remaining -= len(chunk)


def signature(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ReplacementError("Expected a regular media file")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


class PeachReplacement:
    def __init__(self, client, root, journal, locate, busy, validate, asset_matches, log):
        self.client, self.root = client, Path(root).resolve()
        self.journal = os.path.abspath(journal)
        self.locate, self.busy = locate, busy
        self.validate, self.asset_matches, self.log = validate, asset_matches, log

    def load(self):
        try:
            with open(self.journal, encoding="utf-8") as file:
                rows = json.load(file)
        except FileNotFoundError:
            return {}
        if not isinstance(rows, dict) or any(not re.fullmatch(r"[a-f0-9]{40}", key) for key in rows):
            raise ReplacementError("Invalid Peach replacement journal")
        return rows

    def save(self, rows):
        atomic_write_json(self.journal, rows)

    def owns(self, task, row, info_hash):
        return (task.get("info_hash") == info_hash and task.get("provider") == self.client.provider
                and task.get("target") == self.client.target == row["target"] and task.get("origin") == row["origin"]
                and task.get("code") == row["code"] and type(task.get("id")) is int and task["id"] > 0
                and row.get("task_id", task["id"]) == task["id"])

    def submit(self, code, folder, magnet, info_hash):
        if not re.fullmatch(r"[a-f0-9]{40}", info_hash):
            raise ReplacementError("Expected a valid magnet info hash")
        with json_update_lock(self.journal):
            rows = self.load()
            if info_hash in rows or any(row["code"] == code for row in rows.values() if not row.get("done")):
                return False
            original = self.locate(code, folder)
            if original is None or self.busy(code, folder):
                return False
            if any(task.get("info_hash") == info_hash for task in self.client.tasks()):
                raise ReplacementError("The same magnet already belongs to another Peach task")
            row = {"code": code, "path": str(original.relative_to(self.root)), "original": signature(original),
                   "target": self.client.target, "origin": "avgarden:chinese-replace:" + uuid.uuid4().hex}
            rows[info_hash] = row
            self.save(rows)  # Reconcile this intent after a lost reply; never spend quota twice.
            task, outcome = self.client.submit(magnet, row)
            if not self.owns(task, row, info_hash):
                raise ReplacementError("Peach returned a task outside this replacement")
            row["task_id"] = task["id"]
            self.save(rows)
            if outcome not in ("submitted", "adopted_remote", "deferred"):
                raise ReplacementError("Peach did not accept this 115 submission")
            return True

    def settle(self):
        if not os.path.isfile(self.journal):
            return
        with json_update_lock(self.journal):
            rows = self.load()
            active = {key: row for key, row in rows.items() if not row.get("done")}
            if not active:
                return
            tasks = {task["info_hash"]: task for task in self.client.tasks() if task.get("info_hash") in active}
            for info_hash, row in active.items():
                try:
                    task = tasks.get(info_hash)
                    if task is not None and self.owns(task, row, info_hash):
                        self.settle_task(info_hash, row, rows, task)
                except (OSError, ValueError, ReplacementError) as exc:
                    error = str(exc) if isinstance(exc, ReplacementError) else type(exc).__name__
                    self.log(f"Peach 中文替换 {row['code']} 等待处理 ({error})")

    def settle_task(self, info_hash, row, rows, task):
        row["task_id"] = task["id"]
        asset_id = task.get("asset_id")
        if task.get("state") != "ingested" or task.get("postprocess_state") != "complete":
            return
        if not task.get("ledger_path") or type(asset_id) is not int or asset_id < 1:
            return
        if row.get("asset_id", asset_id) != asset_id:
            raise ReplacementError("Peach rebound the landed asset")
        relative = Path(row["path"])
        if (relative.is_absolute() or len(relative.parts) != 2
                or any(part.startswith(("_", ".")) for part in relative.parts)):
            raise ReplacementError("Invalid original library path")
        original = self.root / relative
        if original.parent.is_symlink():
            raise ReplacementError("Original library folder was replaced")
        if row.get("prepared") == signature(original):
            self.finish(original, info_hash, row, rows)
            return
        if signature(original) != row["original"] or self.locate(row["code"], relative.parts[0]) != original:
            raise ReplacementError("Original media changed while Peach was downloading")
        if self.busy(row["code"], relative.parts[0]):
            return

        backup_root = self.root / "__chinese_peach_backups"
        backup_dir = backup_root / info_hash
        for directory in (backup_root, backup_dir):
            directory.mkdir(mode=0o700, exist_ok=True)
            if directory.is_symlink() or not directory.is_dir():
                raise ReplacementError("Invalid replacement backup directory")
        backup = backup_dir / original.name
        asset = self.client.json("/api/item", {"id": asset_id})
        if (asset.get("id") != asset_id or asset.get("medium") != "video" or asset.get("disposal") is not None
                or asset.get("part_group") or type(asset.get("size")) is not int or asset["size"] <= 0
                or not self.asset_matches(asset, row["code"])):
            raise ReplacementError("Landed asset is not an unambiguous Chinese-edition MP4")
        disk = os.statvfs(backup_dir)
        if disk.f_bavail * disk.f_frsize < asset["size"]:
            raise ReplacementError("Not enough space to stage the Peach MP4")
        fd, temp = tempfile.mkstemp(prefix=".incoming-", suffix=".mp4", dir=backup_dir)
        try:
            with os.fdopen(fd, "wb") as handle:
                self.client.copy_asset(asset, handle)
                os.fchmod(handle.fileno(), stat.S_IMODE(original.stat().st_mode) & 0o777)
                handle.flush()
                os.fsync(handle.fileno())
            if (not self.validate(temp) or signature(Path(temp))[2] != asset["size"]
                    or signature(original) != row["original"]
                    or self.locate(row["code"], relative.parts[0]) != original
                    or self.busy(row["code"], relative.parts[0])):
                raise ReplacementError("Video validation or final original-file check failed")
            try:
                os.link(original, backup, follow_symlinks=False)
            except FileExistsError:
                pass
            if signature(backup) != row["original"] or signature(original) != row["original"]:
                raise ReplacementError("Original backup identity could not be verified")
            row.update(asset_id=asset_id, prepared=signature(Path(temp)))
            self.save(rows)
            with preserve_directory(original.parent):
                os.replace(temp, original)
            self.finish(original, info_hash, row, rows)
        finally:
            Path(temp).unlink(missing_ok=True)

    def finish(self, original, info_hash, row, rows):
        with preserve_directory(original.parent):
            atomic_write_json(str(original.parent / ".av_garden_media.json"), {"version": 1, "chineseMain": {
                "videoId": row["code"], "size": original.stat().st_size, "path": original.name,
                "source": "forum-103", "provider": "peach-115", "torrentHash": info_hash,
                "peachTaskId": row["task_id"], "peachAssetId": row["asset_id"],
            }})
        row["done"] = True
        self.save(rows)
        self.log(f"Peach 中文替换完成 {row['code']}，原版已保留")
