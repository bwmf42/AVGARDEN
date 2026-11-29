import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import heal_runner
import queue_store


class GuardModeTest(unittest.TestCase):
    def test_chown_requires_group_read_root_and_positive_gid(self):
        cases = (
            (True, 0, "1000", True),
            (True, 501, "1000", False),
            (True, 0, None, False),
            (True, 0, "0", False),
            (True, 0, "invalid", False),
            (False, 0, "1000", False),
        )
        for group_read, euid, gid, expect_chown in cases:
            with self.subTest(group_read=group_read, euid=euid, gid=gid), \
                    patch.dict(os.environ), patch("os.geteuid", return_value=euid), \
                    patch("os.fchmod") as chmod, patch("os.fchown") as chown:
                if gid is None:
                    os.environ.pop("REPLACE_CN_GUARD_GID", None)
                else:
                    os.environ["REPLACE_CN_GUARD_GID"] = gid

                queue_store.apply_guard_mode(3, group_read)

                if group_read:
                    chmod.assert_called_once_with(3, 0o640)
                else:
                    chmod.assert_not_called()
                if expect_chown:
                    chown.assert_called_once_with(3, -1, 1000)
                else:
                    chown.assert_not_called()

    def test_heal_propagates_chown_error_without_replacing_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue_state.json"
            path.write_text("[]", encoding="utf-8")
            with patch.dict(os.environ, {"REPLACE_CN_GUARD_GID": "1000"}), \
                    patch.object(heal_runner, "STATE_PATH", str(path)), \
                    patch("os.geteuid", return_value=0), \
                    patch("os.fchown", side_effect=PermissionError("chown denied")):
                with self.assertRaisesRegex(PermissionError, "chown denied"):
                    heal_runner.save_json(str(path), [{"code": "DEMO-036"}])
            self.assertEqual(path.read_text(encoding="utf-8"), "[]")
            self.assertEqual(list(path.parent.glob("*.tmp")), [])
