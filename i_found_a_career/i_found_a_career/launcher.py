"""Single-instance launcher for the I Found a Career web app (standard library only).

    python -m i_found_a_career.launcher ensure --root <root> [--port 8766] [--timeout 30]

Prints exactly one JSON line. Exit code 0 = ok, 3 = a foreign process holds the port, 1 = failed.

Port policy: a configured port (default 8766). The caller (Thinking Cap) reads the port from its
machine contract and passes it in; nothing about the port is hard-coded in the department code.
A fixed port keeps the app's origin, cookies and iframe URL stable and lets the web app check
Host/Origin against an exact value; the one downside (another program already using the port)
is detected by the identity check and refused, never worked around.

The launcher never kills anything; it only asks its own outdated server to close itself. Loopback only (127.0.0.1).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_PORT = 8766
DEFAULT_TIMEOUT = 30.0
HOST = "127.0.0.1"
APP_NAME = "i_found_a_career"


def root_id(root: Path) -> str:
    return hashlib.sha256(str(Path(root).resolve()).lower().encode("utf-8")).hexdigest()[:16]


def code_version() -> str:
    """A short fingerprint of the installed app's code, so a server still running older code can be told apart."""
    package, digest = Path(__file__).resolve().parent, hashlib.sha256()
    for path in sorted(package.rglob("*")):
        if path.suffix in (".py", ".html", ".css", ".js") and "__pycache__" not in path.parts:
            digest.update(path.name.encode("utf-8") + path.read_bytes())
    return digest.hexdigest()[:16]


def _ask_to_stop(port: int) -> bool:
    """Ask our own older server to close. It refuses while it is busy; nothing is ever force-stopped."""
    request = urllib.request.Request(f"http://{HOST}:{port}/_shutdown", data=b"", method="POST",
                                     headers={"Origin": f"http://{HOST}:{port}"})
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            if response.status != 200:
                return False
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return False
    until = time.monotonic() + 10
    while time.monotonic() < until:
        if not _port_listening(port):
            return True
        time.sleep(0.2)
    return False


def _lock(handle, deadline: float) -> bool:
    """Take an exclusive OS lock on one byte, retrying until the deadline."""
    while True:
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)


def _unlock(handle) -> None:
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


def _port_listening(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.5)
        try:
            probe.connect((HOST, port))
            return True
        except OSError:
            return False


def probe_identity(port: int, timeout: float = 1.0) -> dict | None:
    """Return the parsed /_identity JSON, or None if the port does not answer as an identity route."""
    try:
        with urllib.request.urlopen(f"http://{HOST}:{port}/_identity", timeout=timeout) as response:
            if response.status != 200:
                return None
            data = json.loads(response.read(4096).decode("utf-8", "replace"))
            return data if isinstance(data, dict) else None
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return None


def port_owner(port: int) -> dict:
    """Best-effort owning pid and process name for a listener on the port (read-only)."""
    info: dict = {}
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=10).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[3].upper() == "LISTENING" and parts[1].endswith(f":{port}"):
                info["pid"] = int(parts[4])
                break
        if "pid" in info:
            task = subprocess.run(["tasklist", "/FI", f"PID eq {info['pid']}", "/FO", "CSV", "/NH"],
                                  capture_output=True, text=True, timeout=10).stdout.strip()
            if task.startswith('"'):
                info["process"] = task.split('","')[0].strip('"')
    except Exception:
        pass
    return info


def _matches(identity: dict | None, root: Path) -> bool:
    return bool(identity) and identity.get("app") == APP_NAME and identity.get("root_id") == root_id(root)


def ensure(root: Path, port: int = DEFAULT_PORT, timeout: float = DEFAULT_TIMEOUT) -> tuple[int, dict]:
    root = Path(root).resolve()
    url = f"http://{HOST}:{port}/"
    runtime = root / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    log_path = runtime / "career_server.log"
    handle = open(runtime / "launcher.lock", "a+b")
    deadline = time.monotonic() + timeout + 5
    if not _lock(handle, deadline):
        handle.close()
        return 1, {"ok": False, "status": "failed", "detail": "Another start is in progress and did not finish in time.", "log": str(log_path)}
    try:
        identity = probe_identity(port)
        outdated = _matches(identity, root) and identity.get("code") != code_version()
        if _matches(identity, root) and not (outdated and identity.get("code") and _ask_to_stop(port)):
            result = {"ok": True, "status": "already_running", "url": url, "pid": identity.get("pid"), "port": port}
            if outdated:
                result.update(restart_needed=True, detail="The app is still running an older version. Run Stop-I-Found-A-Career.cmd, "
                                                          "then Start-I-Found-A-Career.cmd.")
            return 0, result
        if not _matches(identity, root) and (identity is not None or _port_listening(port)):
            result = {"ok": False, "status": "foreign_port", "port": port,
                      "detail": f"Port {port} is held by a program that is not I Found a Career for this folder. Nothing was started or stopped."}
            result.update({f"owner_{k}": v for k, v in port_owner(port).items()})
            return 3, result

        env = dict(os.environ, IFAC_CODE_ROOT=str(root))
        # Make the package importable even when <root> is a data-only copy (rehearsals, tests).
        code_parent = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = code_parent + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        flags = 0
        if os.name == "nt":
            # No DETACHED_PROCESS: it makes Windows ignore CREATE_NO_WINDOW, and the venv's python.exe then starts the real
            # interpreter with no console, so Windows opens a Windows Terminal window for it (error 0x800700e8 seen 2026-12-13).
            flags = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                     | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        try:
            with open(log_path, "ab") as log:
                child = subprocess.Popen(
                    [sys.executable, "-m", "i_found_a_career.webapp", "--root", str(root), "--port", str(port), "--no-browser"],
                    cwd=str(root), env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, creationflags=flags, close_fds=True)
        except Exception as exc:
            return 1, {"ok": False, "status": "failed", "detail": f"Could not start the app: {exc}", "log": str(log_path)}

        wait_until = time.monotonic() + timeout
        while time.monotonic() < wait_until:
            identity = probe_identity(port)
            if _matches(identity, root):
                return 0, {"ok": True, "status": "started", "url": url, "pid": identity.get("pid"), "port": port}
            if child.poll() is not None:
                return 1, {"ok": False, "status": "failed", "detail": f"The app exited with code {child.returncode} while starting.", "log": str(log_path)}
            time.sleep(0.25)
        return 1, {"ok": False, "status": "failed", "detail": f"The app did not answer within {timeout:g} seconds.", "log": str(log_path)}
    finally:
        _unlock(handle)
        handle.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="i_found_a_career.launcher")
    sub = parser.add_subparsers(dest="command", required=True)
    e = sub.add_parser("ensure", help="start the app if it is not running, then report its URL")
    e.add_argument("--root", required=True)
    e.add_argument("--port", type=int, default=DEFAULT_PORT)
    e.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    args = parser.parse_args(argv)
    try:
        code, result = ensure(Path(args.root), args.port, args.timeout)
    except Exception as exc:  # never leave the caller without a JSON line
        code, result = 1, {"ok": False, "status": "failed", "detail": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(result))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
