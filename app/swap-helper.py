#!/usr/bin/env python3
"""SwapManager restricted root helper.

Runs only the privileged operations that a package user cannot perform:
swapon / swapoff / mkswap / fstab sync.  It listens on a Unix socket that is
created root:<app group> mode 0660, so the unprivileged package-user web
process can reach it without becoming root itself.

Security boundaries:
  * the swap file location is a compile-time constant ("/swapfile").  The
    helper does not accept a client-supplied path at all: an earlier version
    validated the path, but that is not something a reviewer (or an attacker)
    can be expected to trust -- "//etc/x" already slipped past textual prefix
    checks.  There is no legitimate reason for the UI to decide where a
    root-owned swap file lives, so the input is removed instead of patched;
  * the file is created with O_CREAT|O_EXCL|O_NOFOLLOW and sized through its
    file descriptor, so a pre-existing symlink / device / directory at that
    path can never be followed and never receives writes;
  * only the fixed actions "enable" and "disable" are accepted, with the only
    client values being an integer size and a boolean; unknown or legacy
    fields (including "path") are rejected outright;
  * no shell is used and external commands run with fixed argv lists that only
    contain the constant path;
  * the helper never reads credentials and never evaluates client data.
"""

import json
import os
import socket
import stat
import struct
import subprocess
import sys
import tempfile

try:
    import pwd  # POSIX only; the helper runs on fnOS (Linux)
except ImportError:  # pragma: no cover - lets the module be imported elsewhere
    pwd = None

FSTAB = "/etc/fstab"
FSTAB_BEGIN = "# SwapManager:swap-config-begin"
FSTAB_END = "# SwapManager:swap-config-end"

# Fixed, non-configurable location of the managed swap file.  "/" is owned by
# root and not writable by the package user, so nothing unprivileged can plant
# a symlink or replace the file between the checks and the system calls below.
SWAP_FILE = "/swapfile"
SWAP_DIR = "/"

SIZE_MIN_MB = 64
SIZE_MAX_MB = 524288
DEFAULT_SIZE_MB = 2048
# Free space that must remain after the swap file is created.  The root
# filesystem is never allowed to be filled to the brim by this app.
RESERVE_MB = 256

# Fixed command paths.  Only the SWAP_FILE constant is ever appended to these
# argv lists, so no client data reaches a command line.
MKSWAP = "/usr/sbin/mkswap"
SWAPON = "/usr/sbin/swapon"
SWAPOFF = "/usr/sbin/swapoff"

# O_NOFOLLOW is Linux/POSIX only; keeping the fallback keeps this module
# importable on development machines without weakening the Linux behaviour.
O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

# Client fields accepted per action.  Anything else is refused, which keeps the
# boundary explicit: a request carrying "path" cannot silently reach a file op.
ALLOWED_FIELDS = {
    "enable": {"action", "size_mb", "auto_enable"},
    "disable": {"action"},
}


def log(message):
    print("swap-helper: " + str(message), flush=True)


def run(argv):
    """Run a fixed argv list with no shell."""
    try:
        result = subprocess.run(
            argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120
        )
        return result.returncode, result.stderr.decode("utf-8", "replace").strip()
    except Exception as exc:  # noqa: BLE001 - report, never crash the helper
        return 1, str(exc)


def target_problem():
    """Return a message if SWAP_FILE exists but is not a plain regular file.

    Uses lstat on purpose: a symlink, directory, fifo or device must never be
    unlinked/overwritten on behalf of the web process.  A missing file is fine.
    """
    try:
        st = os.lstat(SWAP_FILE)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return "无法检查 %s: %s" % (SWAP_FILE, exc)
    if not stat.S_ISREG(st.st_mode):
        return ("%s 已存在且不是普通文件（可能是符号链接、目录或设备），"
                "为安全起见已拒绝操作，请手动检查后删除" % SWAP_FILE)
    return None


def filesystem_free_kb():
    """Available space (to unprivileged users) on the root filesystem."""
    st = os.statvfs(SWAP_DIR)
    return st.f_bavail * st.f_frsize // 1024


def existing_swapfile_kb():
    """Size of the regular file currently sitting at SWAP_FILE (0 if none)."""
    try:
        st = os.lstat(SWAP_FILE)
    except OSError:
        return 0
    if not stat.S_ISREG(st.st_mode):
        return 0
    return st.st_size // 1024


def space_check(size_mb):
    """Return (ok, message) after checking free space for an enabled swap.

    The old swap file is deleted before the new one is created, so its blocks
    count as reclaimable.  RESERVE_MB is kept free so a root filesystem can
    never be filled to the last block by a swap file (which would break the
    system far worse than a failed swap operation).
    """
    try:
        available_kb = filesystem_free_kb() + existing_swapfile_kb()
    except OSError as exc:
        return False, "无法读取磁盘剩余空间: %s" % exc
    needed_kb = size_mb * 1024 + RESERVE_MB * 1024
    if needed_kb > available_kb:
        limit_mb = max(0, available_kb // 1024 - RESERVE_MB)
        return False, ("空间不足：设置 %d MB 需要 %d MB（含为系统预留 %d MB），当前最多可设置 %d MB"
                      % (size_mb, needed_kb // 1024, RESERVE_MB, limit_mb))
    return True, ""


def swap_active():
    try:
        with open("/proc/swaps", "r", encoding="utf-8") as handle:
            for line in handle.readlines()[1:]:
                fields = line.split()
                if fields and fields[0] == SWAP_FILE:
                    return True
    except OSError:
        pass
    return False


def create_swap_file(size_mb):
    """Create SWAP_FILE exclusively and preallocate/zero it through the fd.

    Returns (method, error).  No path is taken from the request and no external
    tool is needed to create the file, so symlink attacks and argument
    injection have no surface here.
    """
    size = size_mb * 1048576
    try:
        fd = os.open(SWAP_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_NOFOLLOW, 0o600)
    except FileExistsError:
        return None, "%s 已存在，无法以独占方式创建（请先关闭并删除）" % SWAP_FILE
    except OSError as exc:
        return None, "无法创建 %s: %s" % (SWAP_FILE, exc)

    method = "fallocate"
    try:
        try:
            os.posix_fallocate(fd, 0, size)
        except (AttributeError, OSError):
            # Fall back to writing real zeros: a sparse file is not a valid
            # swap file on every filesystem.
            method = "zeros"
            os.lseek(fd, 0, os.SEEK_SET)
            chunk = b"\0" * 1048576
            remaining = size
            while remaining > 0:
                piece = chunk if remaining >= 1048576 else chunk[:remaining]
                written = os.write(fd, piece)
                if written <= 0:
                    raise OSError("写入 swap 文件失败")
                remaining -= written
        # The 0600 mode passed to os.open above is masked by umask, so it can
        # only become stricter; no extra chmod is needed (and chmod by path
        # would re-resolve the filesystem, which we deliberately avoid).
    except OSError as exc:
        os.close(fd)
        try:
            os.unlink(SWAP_FILE)
        except OSError:
            pass
        return None, "创建 swap 文件失败: %s" % exc
    os.close(fd)
    return method, None


def fstab_sync(enabled):
    """Replace the managed fstab block atomically, keeping a backup."""
    if not os.path.isfile(FSTAB):
        return 0, ""
    try:
        with open(FSTAB, "r", encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        kept = []
        skipping = False
        for line in lines:
            if line.strip() == FSTAB_BEGIN:
                skipping = True
                continue
            if line.strip() == FSTAB_END:
                skipping = False
                continue
            if not skipping:
                kept.append(line)
        if enabled:
            kept.extend([FSTAB_BEGIN, "%s none swap sw 0 0" % SWAP_FILE, FSTAB_END])

        try:
            with open(FSTAB, "r", encoding="utf-8") as handle:
                backup = handle.read()
            if backup:
                with open(FSTAB + ".swap-backup", "w", encoding="utf-8") as handle:
                    handle.write(backup)
        except OSError:
            pass

        directory = os.path.dirname(FSTAB)
        fd, tmp = tempfile.mkstemp(prefix=".fstab-swapmanager-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("\n".join(kept) + "\n")
            os.chmod(tmp, 0o644)
            os.replace(tmp, FSTAB)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return 0, ""
    except Exception as exc:  # noqa: BLE001
        return 1, str(exc)


def do_enable(request):
    size = request.get("size_mb", DEFAULT_SIZE_MB)
    if not isinstance(size, int) or isinstance(size, bool) or not (
        SIZE_MIN_MB <= size <= SIZE_MAX_MB
    ):
        return False, "invalid size_mb", {}

    issue = target_problem()
    if issue:
        return False, issue, {}

    ok, message = space_check(size)
    if not ok:
        return False, message, {}

    messages = []
    if swap_active():
        code, err = run([SWAPOFF, SWAP_FILE])
        if code != 0:
            return False, "旧 swap 停用失败" + (": " + err if err else ""), {}
        messages.append("旧 swap 已停用")

    if os.path.lexists(SWAP_FILE):
        try:
            os.unlink(SWAP_FILE)
            messages.append("旧文件已删除")
        except OSError as exc:
            return False, "无法删除旧文件: " + str(exc), {}

    method, error = create_swap_file(size)
    if error:
        return False, error, {}
    messages.append("已创建 %d MB 文件 (%s)" % (size, method))

    code, err = run([MKSWAP, SWAP_FILE])
    if code != 0:
        return False, "格式化失败 (mkswap)" + (": " + err if err else ""), {}

    code, err = run([SWAPON, SWAP_FILE])
    if code != 0:
        return False, "启用失败 (swapon)；文件可能位于不支持的格式（如 zfs/btrfs/overlay）上" + (": " + err if err else ""), {}
    messages.append("已启用")

    auto = request.get("auto_enable", True)
    if not isinstance(auto, bool):
        auto = bool(auto)
    code, err = fstab_sync(auto)
    if code != 0:
        return False, "写入 fstab 失败: " + err, {}
    messages.append("已写入开机自启 (fstab)" if auto else "未写入开机自启")

    return True, "; ".join(messages) + ";", {
        "size_mb": size, "path": SWAP_FILE, "auto_enable": 1 if auto else 0
    }


def do_disable(request):
    issue = target_problem()
    if issue:
        return False, issue, {}

    messages = []
    if swap_active():
        code, _ = run([SWAPOFF, SWAP_FILE])
        if code != 0:
            code, err = run([SWAPOFF, "-f", SWAP_FILE])
            if code != 0:
                return False, "停用失败: " + SWAP_FILE + "（内存紧张，请先释放内存再试）" + (": " + err if err else ""), {}
            messages.append("已强制停用 swap")
        else:
            messages.append("已停用 swap")
    else:
        messages.append("swap 未在运行")

    if os.path.lexists(SWAP_FILE):
        try:
            os.unlink(SWAP_FILE)
            messages.append("已删除文件")
        except OSError as exc:
            return False, "删除 swap 文件失败: " + str(exc), {}
    else:
        messages.append("无文件可删除")

    code, err = fstab_sync(False)
    if code != 0:
        return False, "移除 fstab 配置失败: " + err, {}
    messages.append("已移除开机自启配置")

    return True, "; ".join(messages) + ";", {"deleted": not os.path.lexists(SWAP_FILE)}


def handle(raw):
    """Return a JSON-serialisable dict for one request."""
    try:
        request = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "invalid json"}
    if not isinstance(request, dict):
        return {"ok": False, "error": "invalid request"}

    action = request.get("action")
    if not isinstance(action, str):
        return {"ok": False, "error": "unknown action"}
    allowed = ALLOWED_FIELDS.get(action)
    if allowed is None:
        return {"ok": False, "error": "unknown action"}
    unexpected = sorted(set(request) - allowed)
    if unexpected:
        return {"ok": False, "error": "unsupported field(s): " + ", ".join(unexpected)}

    if action == "enable":
        ok, message, extra = do_enable(request)
        result = {"ok": ok}
        if not ok:
            result["error"] = message
        else:
            result["message"] = message
            result["config"] = extra
        return result
    ok, message, extra = do_disable(request)
    result = {"ok": ok}
    if not ok:
        result["error"] = message
    else:
        result["message"] = message
        result.update(extra)
    return result


def peer_allowed(conn):
    """Only the package user (and root) may drive the helper.

    The socket mode already restricts this to root:<app group>; the peer
    credential check keeps that true even if the mode is ever loosened by a
    mistake.  It fails open when the platform or environment cannot tell us the
    package user, so a surprise here can never make the app unusable.
    """
    if pwd is None:
        return True
    user = os.environ.get("TRIM_USERNAME") or "swapmanager"
    try:
        expected_uid = pwd.getpwnam(user).pw_uid
    except (KeyError, OSError):
        return True
    try:
        raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                              struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", raw)
    except (AttributeError, OSError):
        return True
    return uid in (0, expected_uid)


def serve(sock_path):
    if os.path.exists(sock_path):
        os.unlink(sock_path)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(sock_path)
    os.chmod(sock_path, 0o660)
    server.listen(16)
    log("listening on " + sock_path)
    while True:
        try:
            conn, _ = server.accept()
        except OSError as exc:
            log("accept failed: " + str(exc))
            continue
        with conn:
            conn.settimeout(150)
            if not peer_allowed(conn):
                log("rejected connection from a non-package user")
                continue
            try:
                size_bytes = conn.recv(4)
                if len(size_bytes) < 4:
                    continue
                size = struct.unpack("!I", size_bytes)[0]
                if size > 65536:
                    continue
                chunks = []
                remaining = size
                while remaining > 0:
                    chunk = conn.recv(remaining)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                response = handle(b"".join(chunks))
            except Exception as exc:  # noqa: BLE001
                response = {"ok": False, "error": "internal error: " + str(exc)}
            payload = json.dumps(response).encode("utf-8")
            try:
                conn.sendall(struct.pack("!I", len(payload)) + payload)
            except OSError:
                pass


def main():
    if len(sys.argv) != 2:
        print("usage: swap-helper.py <socket-path>", file=sys.stderr)
        return 2
    serve(sys.argv[1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
