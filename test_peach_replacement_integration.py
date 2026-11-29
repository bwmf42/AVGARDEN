"""Opt-in cross-check against the isolated Peach checkout; no network-facing bridge."""
import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def serve_fixture(root):
    from dataclasses import asdict
    from test_downloads_replacement import LoopbackCloud

    with LoopbackCloud(root, (root / "cloud-object").read_bytes()) as harness:
        for line in sys.stdin:
            command, args = json.loads(line)
            try:
                if command == "complete":
                    harness.cloud.finish()
                    value = None
                elif command == "audit":
                    value = harness.cloud.submits
                elif command == "submit":
                    value = harness.provider.submit(*args)
                elif command == "status":
                    receipt = harness.provider.status(*args)
                    value = asdict(receipt) if receipt else None
                elif command == "open":
                    with harness.provider.open_member(*args) as body:
                        value = base64.b64encode(body.read()).decode("ascii")
                else:
                    raise ValueError("unknown fixture command")
                print(json.dumps({"value": value}), flush=True)
            except Exception as exc:
                print(json.dumps({"error": type(exc).__name__}), flush=True)


class PipeFixture:
    """A test-only child process; only sanitized receipts and synthetic media cross its pipes."""
    def __init__(self, process):
        self.process = process

    def call(self, command, *args):
        self.process.stdin.write(json.dumps([command, args]) + "\n")
        self.process.stdin.flush()
        reply = self.process.stdout.readline()
        if not reply:
            raise RuntimeError("fixture process closed")
        if "sign=" in reply or "Bearer " in reply or "authorization" in reply:
            raise AssertionError("cloud transport details escaped")
        result = json.loads(reply)
        if "error" in result:
            raise RuntimeError(result["error"])
        return result["value"]

    def submit(self, *args):
        self.call("submit", *args)

    def status(self, *args):
        result = self.call("status", *args)
        if result is None:
            return None
        result["files"] = tuple(SimpleNamespace(**item) for item in result["files"])
        return SimpleNamespace(**result)

    def open_member(self, *args):
        return closing(io.BytesIO(base64.b64decode(self.call("open", *args), validate=True)))


@unittest.skipUnless(os.environ.get("PEACH_REPLACEMENT_TEST_TREE"), "requires revised Peach checkout")
class DailyPeachTest(unittest.TestCase):
    def test_real_scheduler_cloud_transport_and_peach_history(self):
        import launcher
        import main_video
        import replace_chinese as rc
        import test_replace_cn_cloud as first
        from src.replace_cn_cloud import digest

        peach = Path(os.environ["PEACH_REPLACEMENT_TEST_TREE"]).resolve()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for folder in ("media/" + first.CODE, "db", "work", "service"):
                (root / folder).mkdir(parents=True)
            original = root / "media" / first.CODE / (first.CODE + ".mp4")
            obj = root / "service" / "cloud-object"
            for path, color in ((original, "red"), (obj, "green")):
                subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                                f"color=c={color}:s=48x32:r=2", "-t", "1", "-c:v", "mpeg4",
                                "-f", "mp4", str(path)], check=True)
            old, new = digest(original), digest(obj)
            self.assertNotEqual(old, new)
            env = {"HOME": tmp, "TMPDIR": tmp, "PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1",
                   "PYTHONPATH": os.pathsep.join(str(peach / name) for name in ("src", "tests"))}
            python = str(peach / ".venv/bin/python")
            def scan(phase):
                result = subprocess.run([python, "-B", "-c", first.PEACH_SCAN, tmp, phase],
                                        env=env, cwd=root, capture_output=True, text=True, timeout=90, check=True)
                return json.loads(result.stdout.splitlines()[-1])
            history = scan("before")
            with subprocess.Popen([python, "-B", str(Path(__file__).resolve()), "--serve", str(obj.parent)],
                                  cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  text=True) as process:
                try:
                    endpoint = PipeFixture(process)
                    with first.fixture_settings(root), patch.object(main_video, "MAIN_VIDEO_MIN_SIZE", 100):
                        def daily(day):
                            import replace_cn_job
                            cloud = rc.peach_cloud_replacements(endpoint, root / "work")
                            with patch.object(rc, "dedicated_owner", return_value=True):
                                self.assertEqual(replace_cn_job.tick(cloud, root, once=True), 0)
                            return cloud.records()[first.CODE]
                        key = daily(10)["request_id"]
                        daily(11)
                        self.assertEqual(digest(original), old)
                        endpoint.call("complete")
                        installed = daily(12)
                        self.assertEqual((installed["phase"], installed["received_sha256"]), ("installed", new))
                        self.assertEqual(digest(original), new)
                        self.assertEqual(scan("installed"), history)
                        self.assertEqual(rc.cli(["--rollback-115", key]), 0)
                        self.assertEqual(digest(original), old)
                        self.assertEqual(scan("restored"), history)
                        self.assertEqual(daily(13)["phase"], "rolled_back")
                        self.assertEqual(endpoint.call("audit"), [["/saved/replace-" + key, first.MAGNET]])
                finally:
                    process.stdin.close()
                    process.wait(timeout=15)
                    self.assertEqual(process.returncode, 0)


if __name__ == "__main__" and sys.argv[1:2] == ["--serve"]:
    serve_fixture(Path(sys.argv[2]))
