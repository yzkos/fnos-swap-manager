#!/usr/bin/env python3
"""SwapManager web process.

Runs as the dedicated package user.  It only reads system state and static
assets; every privileged operation (swapon / swapoff / fstab) is forwarded to
the restricted root helper over a Unix socket.  This process never runs as
root and never touches /etc/fstab or the swap file directly.

The swap file location is a fixed constant shared with the helper.  The web
layer accepts no path from the browser: the only client-controlled values are
an integer size and a boolean, and the helper rejects any other field.
"""

import json
import os
import socket
import stat
import struct
import sys
from http.server import BaseHTTPRequestHandler
from socketserver import ThreadingMixIn, UnixStreamServer

PREFIX = os.environ.get("GATEWAY_PREFIX", "/app/SwapManager")
WWW_DIR = os.environ.get("WWW_DIR", os.path.join(os.path.dirname(__file__), "www"))
SOCKET_PATH = os.environ.get("SOCKET_PATH", "/tmp/swapmanager-web.sock")
PRIV_SOCKET_PATH = os.environ.get("PRIV_SOCKET_PATH", "/tmp/swapmanager-priv.sock")

CONFIG_PATH = os.environ.get("SWAP_CONFIG", "")
if not CONFIG_PATH:
    pkgetc = os.environ.get("TRIM_PKGETC", "")
    CONFIG_PATH = os.path.join(pkgetc, "swap.conf") if pkgetc else ""

FSTAB = "/etc/fstab"
FSTAB_BEGIN = "# SwapManager:swap-config-begin"

# The one and only swap file location.  Kept in sync with app/swap-helper.py;
# it is never read from the request or from the config file, so a stale or
# tampered config cannot redirect a root-owned file operation.
SWAP_FILE = "/swapfile"

# Must stay in sync with app/swap-helper.py: free space that is kept for the
# system after the swap file is created.
RESERVE_MB = 256

# Accepted request fields.  "path" is deliberately absent: any request that
# carries one is refused instead of being silently reinterpreted.
ALLOWED_FIELDS = {
    "/api/enable": {"size_mb", "auto_enable"},
    "/api/disable": set(),
}


def load_config():
    """Load size / auto-enable only.  Any legacy "path=" line is ignored."""
    cfg = {"size_mb": 2048, "auto_enable": 1}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as handle:
            for line in handle:
                if "=" in line:
                    key, value = line.strip().split("=", 1)
                    if key in cfg:
                        try:
                            cfg[key] = int(value)
                        except ValueError:
                            pass
    except OSError:
        pass
    return cfg


def save_config(cfg):
    if not CONFIG_PATH:
        return
    directory = os.path.dirname(CONFIG_PATH)
    if directory:
        os.makedirs(directory, exist_ok=True)
    # Rewritten without "path" so an old config self-heals on the next save.
    with open(CONFIG_PATH, "w", encoding="utf-8") as handle:
        handle.write("size_mb=%s\nauto_enable=%s\n" % (
            cfg["size_mb"], cfg["auto_enable"]
        ))


def file_size_mb(path):
    try:
        return os.stat(path).st_size // 1048576
    except OSError:
        return 0


def swap_table():
    swaps = []
    total = used = 0
    try:
        with open("/proc/swaps", "r", encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        for line in lines[1:]:
            fields = line.split()
            if len(fields) >= 5:
                swaps.append({
                    "name": fields[0], "type": fields[1],
                    "size_kb": int(fields[2]), "used_kb": int(fields[3]),
                    "prio": int(fields[4]),
                })
                total += int(fields[2])
                used += int(fields[3])
    except (OSError, ValueError):
        pass
    return swaps, total, used


def meminfo():
    result = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as handle:
            for line in handle:
                if ":" in line:
                    key, value = line.split(":", 1)
                    try:
                        result[key] = int(value.strip().split()[0])
                    except (ValueError, IndexError):
                        pass
    except OSError:
        pass
    return result


def swapon_active():
    swaps, _, _ = swap_table()
    return any(item["name"] == SWAP_FILE for item in swaps)


def existing_swapfile_kb():
    """Blocks that will be reclaimed when the old swap file is removed."""
    try:
        st = os.lstat(SWAP_FILE)
    except OSError:
        return 0
    if not stat.S_ISREG(st.st_mode):
        return 0
    return st.st_size // 1024


def size_limit_mb():
    """Largest size the current free space allows, keeping RESERVE_MB free.

    The existing swap file counts as available because the helper deletes it
    before creating the replacement.  May be negative on a nearly full disk.
    """
    available_kb = disk_avail_kb(os.path.dirname(SWAP_FILE) or "/") + existing_swapfile_kb()
    return available_kb // 1024 - RESERVE_MB


def disk_avail_kb(directory):
    try:
        st = os.statvfs(directory)
        return st.f_bavail * st.f_frsize // 1024
    except (OSError, AttributeError):
        return 0


def actual_size_mb(cfg):
    swaps, _, _ = swap_table()
    for item in swaps:
        if item["name"] == SWAP_FILE:
            return item["size_kb"] // 1024
    for item in swaps:
        if item["name"].startswith("/") and not item["name"].startswith("/dev"):
            return item["size_kb"] // 1024
    on_disk = file_size_mb(SWAP_FILE)
    return on_disk if on_disk > 0 else cfg["size_mb"]


def status():
    cfg = load_config()
    swaps, total, used = swap_table()
    mem = meminfo()
    try:
        with open("/proc/sys/vm/swappiness", "r", encoding="utf-8") as handle:
            swappiness = handle.read().strip()
    except OSError:
        swappiness = "-"
    try:
        with open(FSTAB, "r", encoding="utf-8") as handle:
            fstab_managed = FSTAB_BEGIN in handle.read()
    except OSError:
        fstab_managed = False
    return {
        "ok": True,
        "root": False,
        "our_active": swapon_active(),
        "total_swap_kb": total,
        "used_swap_kb": used,
        "total_mem_kb": mem.get("MemTotal", 0),
        "avail_mem_kb": mem.get("MemAvailable", 0),
        "swappiness": swappiness,
        "disk_avail_kb": disk_avail_kb(os.path.dirname(SWAP_FILE) or "/"),
        "config": {
            "size_mb": actual_size_mb(cfg),
            "path": SWAP_FILE,
            "auto_enable": cfg["auto_enable"],
            "file_exists": os.path.isfile(SWAP_FILE),
            "max_size_mb": max(0, size_limit_mb()),
            "reserve_mb": RESERVE_MB,
        },
        "fstab": {"managed": fstab_managed},
        "swaps": swaps,
    }


def call_helper(request):
    """Send one length-prefixed JSON request to the restricted root helper."""
    payload = json.dumps(request).encode("utf-8")
    client = None
    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(150)
        client.connect(PRIV_SOCKET_PATH)
        client.sendall(struct.pack("!I", len(payload)) + payload)
        size_bytes = client.recv(4)
        if len(size_bytes) < 4:
            return {"ok": False, "error": "root 助手无响应"}
        size = struct.unpack("!I", size_bytes)[0]
        chunks = []
        remaining = size
        while remaining > 0:
            chunk = client.recv(remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return json.loads(b"".join(chunks).decode("utf-8"))
    except FileNotFoundError:
        return {"ok": False, "error": "root 助手不可用，请确认服务已启动"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "root 助手调用失败: " + str(exc)}
    finally:
        if client is not None:
            client.close()


class Handler(BaseHTTPRequestHandler):
    server_version = "SwapManager/1.0"

    def log_message(self, fmt, *args):
        # Keep the log readable; access logs are noise for a tiny UI.
        pass

    def _path(self):
        return self.path.split("?", 1)[0].split("#", 1)[0]

    def _reply(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._reply(code, json.dumps(obj).encode("utf-8"),
                    "application/json; charset=utf-8")

    def _read_body(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = 0
        return self.rfile.read(size) if size > 0 else b""

    def _subpath(self):
        path = self._path()
        if path.startswith(PREFIX):
            path = path[len(PREFIX):]
        return path or "/"

    def do_GET(self):
        raw = self._path()
        # Canonicalise the app root to a trailing slash so the browser resolves
        # relative asset URLs correctly (the mobile WebView relies on this).
        if raw == PREFIX:
            self.send_response(301)
            self.send_header("Location", PREFIX + "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        sub = self._subpath()
        if sub == "/api/status":
            self._json(status())
            return
        rel = sub.lstrip("/")
        if not rel or rel.endswith("/"):
            rel += "index.html"
        target = os.path.normpath(os.path.join(WWW_DIR, rel))
        if not target.startswith(os.path.abspath(WWW_DIR) + os.sep):
            self._reply(404, b"404 Not Found", "text/plain; charset=utf-8")
            return
        if not os.path.isfile(target):
            self._reply(404, b"404 Not Found", "text/plain; charset=utf-8")
            return
        ext = os.path.splitext(target)[1].lower()
        types = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".png": "image/png", ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
        }
        with open(target, "rb") as handle:
            self._reply(200, handle.read(), types.get(ext, "application/octet-stream"))

    def do_POST(self):
        sub = self._subpath()
        if sub not in ("/api/enable", "/api/disable"):
            self._reply(404, b"404 Not Found", "text/plain; charset=utf-8")
            return
        try:
            data = json.loads(self._read_body().decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            self._json({"ok": False, "error": "invalid json"}, 400)
            return
        if not isinstance(data, dict):
            self._json({"ok": False, "error": "invalid request"}, 400)
            return

        unexpected = sorted(set(data) - ALLOWED_FIELDS[sub])
        if unexpected:
            self._json({"ok": False, "error": "不支持的请求字段: " + ", ".join(unexpected)})
            return

        cfg = load_config()
        if sub == "/api/enable":
            size = data.get("size_mb", cfg["size_mb"])
            if not isinstance(size, int) or isinstance(size, bool) or not (64 <= size <= 524288):
                self._json({"ok": False, "error": "大小必须在 64 ~ 524288 MB 之间"})
                return
            limit = size_limit_mb()
            if size > limit:
                self._json({"ok": False, "error": (
                    "空间不足：%d MB 超出当前可用容量，最多可设置 %d MB"
                    "（会为系统保留 %d MB 可用空间）"
                ) % (size, max(0, limit), RESERVE_MB)})
                return
            auto = bool(data.get("auto_enable", cfg["auto_enable"]))
            # No path is forwarded: the helper owns the fixed /swapfile target.
            result = call_helper({
                "action": "enable", "size_mb": size, "auto_enable": auto,
            })
            if result.get("ok"):
                cfg.update({"size_mb": size, "auto_enable": 1 if auto else 0})
                save_config(cfg)
        else:
            result = call_helper({"action": "disable"})

        self._json(result)


class Server(ThreadingMixIn, UnixStreamServer):
    """Unix-socket server (the fnOS unified gateway forwards over app.sock)."""
    daemon_threads = True


def main():
    if os.path.exists(SOCKET_PATH):
        os.unlink(SOCKET_PATH)
    server = Server(SOCKET_PATH, Handler)
    os.chmod(SOCKET_PATH, 0o666)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        if os.path.exists(SOCKET_PATH):
            os.unlink(SOCKET_PATH)


if __name__ == "__main__":
    sys.exit(main())
