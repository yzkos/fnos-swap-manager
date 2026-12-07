"""Shared helpers for the SwapManager test suite.

The tests use only the standard library and never touch the real ``/swapfile``,
``/etc/fstab`` or any privileged system call, so they run unprivileged on
Linux, macOS and Windows:

    python -m unittest discover -s tests -v
"""

import importlib.util
import os
import socketserver
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT, "app")

# Windows has no UnixStreamServer; the web module only uses it in main(), so a
# harmless alias keeps the import working when the tests run on a dev machine.
if not hasattr(socketserver, "UnixStreamServer"):
    socketserver.UnixStreamServer = socketserver.TCPServer


def load_app(module_name, filename):
    """Import app/<filename> as a fresh module (the app is not a package)."""
    spec = importlib.util.spec_from_file_location(
        module_name, os.path.join(APP_DIR, filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def serve_on_localhost(case, handler):
    """Serve ``handler`` on 127.0.0.1 with an ephemeral port.

    The app normally listens on a Unix socket; HTTP is transport agnostic, so
    the API tests drive the same handler class over TCP for portability.
    Returns (host, port) and registers cleanup on ``case``.
    """
    httpd = _ThreadedTCPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever)
    thread.daemon = True
    thread.start()
    case.addCleanup(httpd.server_close)
    case.addCleanup(httpd.shutdown)
    return "127.0.0.1", httpd.server_address[1]
