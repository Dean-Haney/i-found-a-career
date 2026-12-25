"""Resource policy for local-model calls: quiet hours, free RAM, one-call-at-a-time lock.

Fail closed: if the policy cannot be evaluated the call is refused. No silent fallback to another model or provider.
Quiet hours use the same window shape as the HQ config ({"timezone","start","end","weekdays_only"}).
"""
from __future__ import annotations

import contextlib
import ctypes
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path


class PolicyRefusal(RuntimeError):
    """The call must not run now. The message is shown to the user as-is."""


class ModelBusy(PolicyRefusal):
    pass


def _local_now(tz_name: str, now_utc: datetime | None = None) -> datetime:
    utc = now_utc or datetime.now(timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        return utc.astimezone(ZoneInfo(tz_name))
    except Exception:
        if tz_name != "America/Los_Angeles":
            raise PolicyRefusal(f"no time-zone database for {tz_name}; quiet hours cannot be checked, so the model call is refused")

    def nth_sunday(year, month, n):
        first = datetime(year, month, 1, tzinfo=timezone.utc)
        return 1 + ((6 - first.weekday()) % 7) + 7 * (n - 1)
    y = utc.year
    start = datetime(y, 3, nth_sunday(y, 3, 2), 10, tzinfo=timezone.utc)
    end = datetime(y, 11, nth_sunday(y, 11, 1), 9, tzinfo=timezone.utc)
    return (utc + timedelta(hours=-7 if start <= utc < end else -8)).replace(tzinfo=None)


def quiet_hours_reason(quiet: dict | None, now_utc: datetime | None = None) -> str:
    """'' when the call may run; otherwise why not. None/empty config is NOT 'no quiet hours': it is a refusal to guess."""
    if not quiet:
        raise PolicyRefusal("no quiet-hours policy is configured, so the model call is refused (set model_access.quiet_hours "
                            "or model_access.quiet_hours_from; an empty policy must be written as an explicit window)")
    now = _local_now(quiet["timezone"], now_utc)
    if quiet.get("weekdays_only", True) and now.weekday() >= 5:
        return ""
    hhmm = now.strftime("%H:%M")
    if quiet["start"] <= hhmm < quiet["end"]:
        return (f"Quiet hours: local models are off {quiet['start']}-{quiet['end']} {quiet['timezone']} on weekdays "
                f"(now {hhmm}). Use the manual GPT handoff now, or build after {quiet['end']}. Nothing is queued.")
    return ""


def load_quiet_hours(access: dict) -> dict:
    if isinstance(access.get("quiet_hours"), dict):
        return access["quiet_hours"]
    source = access.get("quiet_hours_from")
    if source:
        try:
            quiet = json.loads(Path(source).read_text(encoding="utf-8-sig")).get("quiet_hours")
        except (OSError, ValueError) as exc:
            raise PolicyRefusal(f"quiet-hours source {source} is unreadable ({type(exc).__name__}); the model call is refused") from None
        if isinstance(quiet, dict):
            return quiet
    raise PolicyRefusal("no quiet-hours policy is configured, so the model call is refused")


class _MemStatus(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong), ("sullAvailExtendedVirtual", ctypes.c_ulonglong)]


def free_ram_gb() -> float:
    if os.name != "nt":
        raise PolicyRefusal("free-RAM check is only implemented for Windows; the model call is refused")
    status = _MemStatus()
    status.dwLength = ctypes.sizeof(status)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    return status.ullAvailPhys / 2**30


def default_lock_path() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "thinking_cap" / "ollama_model.lock"


def _try_lock(handle) -> None:
    import msvcrt
    handle.seek(0)
    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)


def _unlock(handle) -> None:
    import msvcrt
    handle.seek(0)
    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def settled_free_ram_gb(read, floor: float, settle_seconds: float, *, sleep=time.sleep, clock=time.monotonic) -> float:
    """Free RAM, allowing a bounded wait for memory to come back. After a model unloads Windows returns its memory over several seconds, so a reading
    taken right after the previous call is pessimistic (measured: 1.7-1.9 GB, recovering to about 3 GB). Returns as soon as the floor is met,
    otherwise the best reading seen after `settle_seconds`. Never waits when the floor is already met, and never lowers the floor."""
    latest = best = read()
    deadline = clock() + max(0.0, settle_seconds)
    while latest < floor and clock() < deadline:
        sleep(3.0)
        latest = read()
        best = max(best, latest)
    return latest if latest >= floor else best


@contextlib.contextmanager
def model_lock(path: str | Path | None, wait_seconds: float):
    """Same lock file the HQ gateway uses when providers.ollama.serialize is true, so Career and HQ callers take turns."""
    lock = Path(path) if path else default_lock_path()
    lock.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock, "a+b")
    deadline = time.monotonic() + max(0.0, wait_seconds)
    acquired = False
    try:
        while True:
            try:
                _try_lock(handle)
                acquired = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise ModelBusy(f"Another local-model call is running (waited {wait_seconds:.0f}s). Try again when it finishes.") from None
                time.sleep(0.5)
        yield
    finally:
        if acquired:
            _unlock(handle)
        handle.close()
