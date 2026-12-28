import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import main_video
import replace_chinese as replace
from src.peach_chinese import PeachClient, PeachReplacement


CODE = "SYN-001"
HASH = "a" * 40
TARGET = "/115open/test/chinese"


class PeachProtocol(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def json_response(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        harness = self.server.harness
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        harness.submissions.append(data)
        harness.task = {**data, "id": 41, "info_hash": HASH, "state": "submitted"}
        if harness.lose_reply:
            self.connection.shutdown(socket.SHUT_RDWR)
        else:
            self.json_response({"ok": True, "outcome": "submitted", "task": harness.task})

    def do_GET(self):
        harness = self.server.harness
        endpoint = urlsplit(self.path)
        if endpoint.path == "/api/downloads":
            self.json_response({"available": True, "providers": [{"key": "115", "configured": True,
                                "target": "/115open/test"}], "tasks": [harness.task] if harness.task else [],
                                "has_more": False, "next_before_id": None})
        elif endpoint.path == "/api/item" and parse_qs(endpoint.query) == {"id": ["42"]}:
            self.json_response(harness.asset)
        elif endpoint.path == "/stream" and parse_qs(endpoint.query) == {"id": ["42"]}:
            harness.downloads += 1
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(harness.video)))
            if not harness.virtual_stream:
                self.send_header("Last-Modified", "Fri, 27 Nov 2026 00:00:00 GMT")
                self.send_header("ETag", '"fixture"')
            self.end_headers()
            self.wfile.write(harness.video[:-3] if harness.truncated else harness.video)
        else:
            self.send_error(404)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires ffmpeg and ffprobe")
class PeachChineseTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "library"
        (self.root / CODE).mkdir(parents=True)
        self.original = self.root / CODE / f"{CODE}.mp4"
        self.nfo = self.original.with_suffix(".nfo")
        self.nfo.write_text("<movie><title>Synthetic fixture</title></movie>")
        fixture = Path(temp.name) / "fixture.mp4"
        for color, file in [("blue", self.original), ("red", fixture)]:
            subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                            f"color={color}:size=32x32:rate=2", "-t", "1", "-c:v", "mpeg4", str(file)], check=True)
        self.old = self.original.read_bytes()
        self.video = fixture.read_bytes()
        self.asset = {"id": 42, "code": CODE, "name": f"{CODE}-CH.mp4", "medium": "video", "size": len(self.video)}
        self.asset["disposal"] = None
        self.task = None
        self.submissions = []
        self.downloads = 0
        self.lose_reply = self.truncated = self.virtual_stream = self.busy = False
        self.logs = []
        self.journal = Path(temp.name) / "db" / "queue.json"
        for ctx in (patch.object(replace, "SAVE_PATH", str(self.root)), patch.object(main_video, "MAIN_VIDEO_MIN_SIZE", 1),
                    patch.dict(os.environ, {"MEDIA_DATES_PATH": str(self.journal.parent / "dates.json")})):
            ctx.start()
            self.addCleanup(ctx.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), PeachProtocol)
        server.harness = self
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.client = PeachClient(f"http://127.0.0.1:{server.server_port}", "", "115", TARGET)

    def bridge(self):
        return PeachReplacement(self.client, self.root, self.journal, replace.peach_original,
                                lambda code, folder: self.busy, replace.validate_video_file,
                                replace.peach_asset_matches, self.logs.append)

    def submit(self):
        return self.bridge().submit(CODE, CODE, f"magnet:?xt=urn:btih:{HASH}", HASH)

    def landing(self):
        self.task.update(state="ingested", postprocess_state="complete", asset_id=42, ledger_path="test")

    def test_download_then_replace_once_with_backup_and_metadata(self):
        self.assertTrue(self.submit())
        self.assertFalse(self.submit())
        self.bridge().settle()
        self.assertEqual(self.original.read_bytes(), self.old)
        self.landing()
        self.bridge().settle()
        self.bridge().settle()
        self.assertEqual(len(self.submissions), 1)
        self.assertEqual(self.submissions[0]["target"], TARGET)
        self.assertEqual(self.downloads, 1)
        self.assertEqual(self.original.read_bytes(), self.video)
        backup = self.root / "__chinese_peach_backups" / HASH / self.original.name
        self.assertEqual(backup.read_bytes(), self.old)
        self.assertEqual(replace.recorded_chinese_main(str(self.original.parent)), str(self.original.resolve()))
        self.assertEqual(self.nfo.read_text(), "<movie><title>Synthetic fixture</title></movie>")

    def test_lost_submission_reply_reconciles_after_restart(self):
        self.lose_reply = True
        with self.assertRaises(OSError):
            self.submit()
        self.landing()
        self.bridge().settle()
        self.assertEqual(len(self.submissions), 1)
        self.assertEqual(self.original.read_bytes(), self.video)

    def test_wrong_edition_and_busy_owner_keep_original(self):
        self.assertTrue(self.submit())
        self.landing()
        self.asset["name"] = f"{CODE}.mp4"
        self.bridge().settle()
        self.assertEqual(self.downloads, 0)
        self.asset["name"] = f"{CODE}-CH.mp4"
        self.busy = True
        self.bridge().settle()
        self.assertEqual(self.downloads, 0)
        self.assertEqual(self.original.read_bytes(), self.old)

    def test_truncated_and_virtual_response_keep_original(self):
        self.assertTrue(self.submit())
        self.landing()
        for mode in ("truncated", "virtual_stream"):
            with self.subTest(mode=mode):
                setattr(self, mode, True)
                self.bridge().settle()
                setattr(self, mode, False)
                self.assertEqual(self.original.read_bytes(), self.old)
                self.assertEqual(list(self.root.glob("__chinese_peach_backups/*/*")), [])

    def test_restart_after_atomic_swap_finishes_without_second_stream(self):
        self.assertTrue(self.submit())
        self.landing()
        candidate = self.bridge()
        with patch.object(candidate, "finish", side_effect=OSError("simulated interruption")):
            candidate.settle()
        self.assertEqual(self.original.read_bytes(), self.video)
        self.bridge().settle()
        self.assertEqual(self.downloads, 1)
        self.assertTrue(self.bridge().load()[HASH]["done"])

    def test_duplicate_library_folders_never_submit(self):
        (self.root / f"{CODE} duplicate").mkdir()
        self.assertFalse(self.submit())
        self.assertFalse(self.submissions)


if __name__ == "__main__":
    unittest.main()
