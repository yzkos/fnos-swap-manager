"""Regression tests for the restricted root helper (app/swap-helper.py).

Every privileged side effect is stubbed: ``run()`` never executes mkswap /
swapon, ``fstab_sync()`` never touches /etc/fstab and the swap file always
lives in a temporary directory.  What is exercised for real is the input
validation boundary, the free-space guard and the file creation itself.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import support  # noqa: E402


class HelperTestCase(unittest.TestCase):
    def setUp(self):
        self.helper = support.load_app("swap_helper_under_test", "swap-helper.py")
        self.tmp = tempfile.mkdtemp(prefix="swapmanager-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

        # Never let a test touch the real /swapfile or a real filesystem.
        self.helper.SWAP_FILE = os.path.join(self.tmp, "swapfile")
        self.helper.SWAP_DIR = self.tmp
        self.free_kb = 4096 * 1024
        self.existing_kb = 0
        self.helper.filesystem_free_kb = lambda: self.free_kb
        self.helper.existing_swapfile_kb = lambda: self.existing_kb
        self.helper.swap_active = lambda: False

        self.commands = []
        self.helper.run = lambda argv: (self.commands.append(argv), (0, ""))[1]
        self.fstab_calls = []
        self.helper.fstab_sync = lambda enabled: (
            self.fstab_calls.append(enabled), (0, ""))[1]

    # -- helpers ---------------------------------------------------------
    def call(self, payload):
        return self.helper.handle(json.dumps(payload).encode("utf-8"))

    def enable(self, size_mb=64):
        return self.call({"action": "enable", "size_mb": size_mb})

    def disable(self):
        return self.call({"action": "disable"})

    def file_mb(self):
        if not os.path.exists(self.helper.SWAP_FILE):
            return None
        return os.path.getsize(self.helper.SWAP_FILE) // 1048576

    def write_swapfile(self, size_mb=64):
        with open(self.helper.SWAP_FILE, "wb") as handle:
            handle.truncate(size_mb * 1048576)

    # -- path / field boundary -------------------------------------------
    def test_enable_rejects_any_path_field(self):
        for path in ("//etc/cron.d/x", "/etc/fstab", "/swapfile",
                     "/swapfile/../../etc/shadow"):
            with self.subTest(path=path):
                out = self.call({"action": "enable", "size_mb": 64, "path": path})
                self.assertFalse(out["ok"], out)
                self.assertIn("path", out["error"])
                self.assertEqual(self.commands, [], "no command may run")
                self.assertEqual(self.fstab_calls, [], "fstab must not be touched")

    def test_disable_rejects_any_path_field(self):
        out = self.call({"action": "disable", "path": "/etc/fstab"})
        self.assertFalse(out["ok"], out)
        self.assertIn("path", out["error"])
        self.assertEqual(self.commands, [])

    def test_rejects_unknown_action(self):
        for action in ("shell", "", 5, None, ["enable"]):
            with self.subTest(action=action):
                out = self.call({"action": action})
                self.assertFalse(out["ok"], out)
                self.assertIn("unknown action", out["error"])

    def test_rejects_invalid_payloads(self):
        for raw in (b"not json", b"[]", b'{"action": "enable", "size_mb": "64"}'):
            with self.subTest(raw=raw):
                out = self.helper.handle(raw)
                self.assertFalse(out["ok"], out)

    def test_rejects_out_of_range_size(self):
        for size in (True, 63, 524289, -1, 2048.0, "2048"):
            with self.subTest(size=size):
                out = self.enable(size)
                self.assertFalse(out["ok"], out)
                self.assertIn("size", out["error"])
                self.assertEqual(self.commands, [])

    # -- target file guard ------------------------------------------------
    def test_refuses_directory_squatting_on_swapfile(self):
        os.mkdir(self.helper.SWAP_FILE)
        out = self.enable()
        self.assertFalse(out["ok"], out)
        self.assertIn("不是普通文件", out["error"])
        self.assertTrue(os.path.isdir(self.helper.SWAP_FILE), "must not delete it")
        self.assertEqual(self.commands, [])

    def test_refuses_symlink_at_swapfile(self):
        decoy = os.path.join(self.tmp, "decoy")
        with open(decoy, "w", encoding="utf-8") as handle:
            handle.write("do not touch")
        try:
            os.symlink(decoy, self.helper.SWAP_FILE)
        except (AttributeError, NotImplementedError, OSError):
            self.skipTest("symlinks are not available for this user")
        out = self.enable()
        self.assertFalse(out["ok"], out)
        self.assertIn("不是普通文件", out["error"])
        with open(decoy, "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "do not touch")
        self.assertEqual(self.commands, [])

    # -- free-space guard -------------------------------------------------
    def test_rejects_size_larger_than_free_space(self):
        self.free_kb = 300 * 1024          # 300 MB free, 256 MB reserved
        out = self.enable(100)             # needs 356 MB
        self.assertFalse(out["ok"], out)
        self.assertIn("空间不足", out["error"])
        self.assertIsNone(self.file_mb(), "nothing may be created")
        self.assertEqual(self.commands, [])

    def test_exact_boundary_is_allowed(self):
        self.free_kb = (64 + self.helper.RESERVE_MB) * 1024
        out = self.enable(64)
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.file_mb(), 64)

    def test_existing_swapfile_counts_as_reclaimable(self):
        self.write_swapfile(64)            # old file will be deleted first
        self.existing_kb = 64 * 1024
        self.free_kb = 260 * 1024          # + 64 MB old file = 324 MB
        out = self.enable(68)              # needs exactly 324 MB
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.file_mb(), 68)

    def test_limit_message_is_clamped_to_zero(self):
        self.write_swapfile(64)
        self.existing_kb = 64 * 1024
        self.free_kb = 100 * 1024          # 164 MB total, still below the reserve
        out = self.enable(64)
        self.assertFalse(out["ok"], out)
        self.assertIn("最多可设置 0 MB", out["error"])

    # -- happy paths ------------------------------------------------------
    def test_enable_creates_file_and_only_uses_the_constant_path(self):
        out = self.enable(64)
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.file_mb(), 64)
        self.assertEqual(out["config"]["path"], self.helper.SWAP_FILE)
        self.assertEqual([cmd[0] for cmd in self.commands],
                         [self.helper.MKSWAP, self.helper.SWAPON])
        for cmd in self.commands:
            self.assertEqual(cmd[1], self.helper.SWAP_FILE)
        self.assertEqual(self.fstab_calls, [True])
        if os.name == "posix":
            mode = os.stat(self.helper.SWAP_FILE).st_mode & 0o777
            self.assertEqual(mode, 0o600, "swap file must not be world readable")

    def test_disable_removes_file_and_clears_fstab(self):
        self.assertTrue(self.enable(64)["ok"])
        out = self.disable()
        self.assertTrue(out["ok"], out)
        self.assertFalse(os.path.exists(self.helper.SWAP_FILE))
        self.assertTrue(out["deleted"])
        self.assertEqual(self.fstab_calls, [True, False])


class FstabSyncTestCase(unittest.TestCase):
    """fstab handling, exercised against a temporary copy."""

    def setUp(self):
        self.helper = support.load_app("swap_helper_fstab", "swap-helper.py")
        self.tmp = tempfile.mkdtemp(prefix="swapmanager-fstab-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.fstab = os.path.join(self.tmp, "fstab")
        self.helper.FSTAB = self.fstab
        with open(self.fstab, "w", encoding="utf-8") as handle:
            handle.write("UUID=abcd / ext4 defaults 0 1\n")

    def read(self):
        with open(self.fstab, "r", encoding="utf-8") as handle:
            return handle.read()

    def test_adds_and_removes_the_managed_block(self):
        code, err = self.helper.fstab_sync(True)
        self.assertEqual(code, 0, err)
        text = self.read()
        self.assertIn(self.helper.FSTAB_BEGIN, text)
        self.assertIn(self.helper.SWAP_FILE + " none swap sw 0 0", text)
        self.assertIn(self.helper.FSTAB_END, text)
        self.assertIn("UUID=abcd", text)
        self.assertTrue(os.path.exists(self.fstab + ".swap-backup"))

        code, err = self.helper.fstab_sync(False)
        self.assertEqual(code, 0, err)
        text = self.read()
        self.assertNotIn(self.helper.FSTAB_BEGIN, text)
        self.assertNotIn("swap sw 0 0", text)
        self.assertIn("UUID=abcd", text)

    def test_is_idempotent(self):
        self.helper.fstab_sync(True)
        self.helper.fstab_sync(True)
        text = self.read()
        self.assertEqual(text.count(self.helper.FSTAB_BEGIN), 1)
        self.assertEqual(text.count(self.helper.SWAP_FILE), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
