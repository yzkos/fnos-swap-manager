"""Regression tests for the web layer (app/server.py).

The handler is served over TCP on localhost; the helper socket and the disk
queries are stubbed, so nothing privileged happens and no real swap state is
read or written.  What is asserted is the request contract:

* no request may carry a ``path`` (the swap location is a server constant),
* the requested size must fit in the free space, and
* exactly the expected payload is forwarded to the root helper.
"""

import http.client
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import support  # noqa: E402

BASE = "/app/SwapManager"


class ServerApiTestCase(unittest.TestCase):
    def setUp(self):
        self.server = support.load_app("swap_server_under_test", "server.py")
        self.tmp = tempfile.mkdtemp(prefix="swapmanager-api-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

        self.server.CONFIG_PATH = os.path.join(self.tmp, "swap.conf")
        self.sent = []
        self.server.call_helper = lambda request: (
            self.sent.append(request), {"ok": True, "message": "stub"})[1]
        # 2 GB free on the root filesystem, no existing swap file.
        self.server.disk_avail_kb = lambda directory: 2048 * 1024
        self.server.existing_swapfile_kb = lambda: 0
        self.host, self.port = support.serve_on_localhost(self, self.server.Handler)

    # -- helpers ---------------------------------------------------------
    def request(self, method, path, body=None):
        connection = http.client.HTTPConnection(self.host, self.port, timeout=10)
        self.addCleanup(connection.close)
        payload = None if body is None else json.dumps(body)
        headers = {} if payload is None else {"Content-Type": "application/json"}
        connection.request(method, path, body=payload, headers=headers)
        response = connection.getresponse()
        raw = response.read().decode("utf-8", "replace")
        return response.status, raw

    def request_json(self, method, path, body=None):
        status, raw = self.request(method, path, body)
        return status, json.loads(raw)

    # -- read-only endpoint ----------------------------------------------
    def test_status_exposes_fixed_path_and_size_limit(self):
        status, data = self.request_json("GET", BASE + "/api/status")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["config"]["path"], "/swapfile")
        self.assertEqual(data["config"]["max_size_mb"], 2048 - 256)
        self.assertEqual(data["config"]["reserve_mb"], 256)

    def test_static_traversal_is_rejected(self):
        status, _ = self.request("GET", BASE + "/../../../../etc/passwd")
        self.assertEqual(status, 404)

    def test_index_is_served(self):
        status, raw = self.request("GET", BASE + "/")
        self.assertEqual(status, 200)
        self.assertIn("<title>Swap 开关</title>", raw)
        self.assertNotIn('id="pathInput"', raw, "the UI must not offer a path input")

    # -- request contract -------------------------------------------------
    def test_enable_forwards_only_size_and_auto_enable(self):
        status, data = self.request_json(
            "POST", BASE + "/api/enable", {"size_mb": 1024, "auto_enable": True})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"], data)
        self.assertEqual(self.sent, [
            {"action": "enable", "size_mb": 1024, "auto_enable": True}])

    def test_enable_rejects_path_field(self):
        for path in ("//etc/cron.d/x", "/etc/fstab", "/swapfile"):
            with self.subTest(path=path):
                status, data = self.request_json(
                    "POST", BASE + "/api/enable", {"size_mb": 512, "path": path})
                self.assertEqual(status, 200)
                self.assertFalse(data["ok"], data)
                self.assertIn("path", data["error"])
                self.assertEqual(self.sent, [], "no path may reach the helper")

    def test_disable_rejects_path_field(self):
        status, data = self.request_json(
            "POST", BASE + "/api/disable", {"path": "/etc/fstab"})
        self.assertFalse(data["ok"], data)
        self.assertIn("path", data["error"])
        self.assertEqual(self.sent, [])

    def test_disable_forwards_no_extra_fields(self):
        status, data = self.request_json("POST", BASE + "/api/disable", {})
        self.assertTrue(data["ok"], data)
        self.assertEqual(self.sent, [{"action": "disable"}])

    def test_rejects_size_out_of_range(self):
        for size in (True, 63, 524289, "1024", 1024.0):
            with self.subTest(size=size):
                status, data = self.request_json(
                    "POST", BASE + "/api/enable", {"size_mb": size})
                self.assertFalse(data["ok"], data)
                self.assertEqual(self.sent, [])

    def test_rejects_size_above_free_space(self):
        status, data = self.request_json(
            "POST", BASE + "/api/enable", {"size_mb": 3000})
        self.assertFalse(data["ok"], data)
        self.assertIn("空间不足", data["error"])
        self.assertIn("1792", data["error"])  # 2048 - 256
        self.assertEqual(self.sent, [], "oversized request must not reach the helper")

    def test_unknown_post_route_is_404(self):
        status, _ = self.request("POST", BASE + "/api/reboot", {})
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
