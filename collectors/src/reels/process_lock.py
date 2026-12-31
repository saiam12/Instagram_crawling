"""Process ownership locks shared by collector, Android and analysis writers."""
from __future__ import annotations

import ctypes
import json
import os
import sys
import tempfile
import threading
import time
import uuid
import weakref
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from .reel_records import isoformat_utc

if os.name == "nt":
    import msvcrt
else:
    import fcntl


CORRUPT_LOCK_GRACE_SECONDS = 5.0
PID_CREATION_SKEW_SECONDS = 10.0


def _parse_iso_epoch(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _win32_process_created_epoch(pid: int) -> tuple[bool | None, float | None]:
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4

    process = kernel32.OpenProcess(0x1000, False, pid)
    if not process:
        return (None if ctypes.get_last_error() == 5 else False), None
    try:
        exit_code = wintypes.DWORD()
        if kernel32.GetExitCodeProcess(process, ctypes.byref(exit_code)) and exit_code.value != 259:
            return False, None
        created, ended, system, user = (wintypes.FILETIME() for _ in range(4))
        created_epoch: float | None = None
        if kernel32.GetProcessTimes(process, ctypes.byref(created), ctypes.byref(ended), ctypes.byref(system), ctypes.byref(user)):
            raw = (created.dwHighDateTime << 32) + created.dwLowDateTime
            if raw > 0:
                created_epoch = raw / 10_000_000 - 11644473600
        return True, created_epoch
    finally:
        kernel32.CloseHandle(process)


def _owner_pid_was_recycled(owner_pid: int, started_at: object) -> bool:
    if os.name != "nt":
        return False
    started_epoch = _parse_iso_epoch(started_at)
    if started_epoch is None:
        return False
    alive, created_epoch = _win32_process_created_epoch(owner_pid)
    if alive is False:
        return True
    if alive is None:
        return (time.time() - started_epoch) > PID_CREATION_SKEW_SECONDS
    return created_epoch is not None and created_epoch > started_epoch + PID_CREATION_SKEW_SECONDS


@contextmanager
def _kernel_guard_lock(lock_path: Path):
    guard_path = lock_path.with_name(f".{lock_path.name}.guard")
    fd = os.open(str(guard_path), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        locked = True
        yield True
    except OSError:
        yield False
    finally:
        if locked:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def process_is_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        process = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not process:
            # Access denied means the process exists but cannot be queried.
            return ctypes.get_last_error() == 5
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(process, ctypes.byref(exit_code)):
                return True
            return exit_code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(process)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


class AtomicProcessLock:
    """A small cross-process lock for one JSON/CSV writer at a time."""

    _ownership_guard = threading.RLock()
    _active_owners: weakref.WeakValueDictionary[tuple[int, str], AtomicProcessLock] = weakref.WeakValueDictionary()

    def __init__(self, path: Path, *, wait_seconds: float = 0.0, stale_after_seconds: float | None = None) -> None:
        self.path = path.resolve()
        self.wait_seconds = max(0.0, wait_seconds)
        self.stale_after_seconds = stale_after_seconds
        self.acquired = False
        self._token = ""

    @property
    def _ownership_key(self) -> tuple[int, str]:
        return os.getpid(), os.path.normcase(str(self.path))

    def _remove_observed_owner(self, observed: bytes) -> bool:
        # Another process may have replaced an expired owner since our read.
        try:
            if self.path.read_bytes() != observed:
                return False
            self.path.unlink()
            return True
        except FileNotFoundError:
            return True

    def acquire(self) -> bool:
        deadline = time.monotonic() + self.wait_seconds
        self.path.parent.mkdir(parents=True, exist_ok=True)
        while True:
            with self._ownership_guard:
                if self.acquired:
                    raise RuntimeError(f"Lock is already acquired by this object: {self.path}")
                if self._ownership_key not in self._active_owners:
                    with _kernel_guard_lock(self.path) as guard_acquired:
                        if guard_acquired:
                            try:
                                observed = self.path.read_bytes()
                                owner = json.loads(observed)
                                if not isinstance(owner, dict):
                                    raise ValueError("Lock record must be a JSON object")
                                owner_pid = int(owner.get("pid", 0))
                                if owner_pid <= 0:
                                    raise ValueError("Lock record has no valid owner PID")
                            except FileNotFoundError:
                                self._token = uuid.uuid4().hex
                                descriptor, temporary = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
                                try:
                                    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                                        json.dump({"pid": os.getpid(), "started_at": isoformat_utc(), "token": self._token}, file)
                                        file.write("\n")
                                        file.flush()
                                        os.fsync(file.fileno())
                                    if os.name == "nt":
                                        os.rename(temporary, self.path)
                                    else:
                                        os.link(temporary, self.path)
                                    self._active_owners[self._ownership_key] = self
                                    self.acquired = True
                                    return True
                                except FileExistsError:
                                    pass
                                except BaseException:
                                    self.release()
                                    raise
                                finally:
                                    try:
                                        Path(temporary).unlink(missing_ok=True)
                                    except OSError as error:
                                        print(f"Could not remove temporary lock record {temporary}: {error}", file=sys.stderr)
                            except (OSError, AttributeError, TypeError, ValueError):
                                try:
                                    age = time.time() - self.path.stat().st_mtime
                                except OSError:
                                    age = 0.0
                                if age > CORRUPT_LOCK_GRACE_SECONDS:
                                    try:
                                        self.path.unlink(missing_ok=True)
                                        continue
                                    except OSError:
                                        pass
                            else:
                                orphaned = owner_pid == os.getpid()
                                expired = False
                                if self.stale_after_seconds is not None:
                                    try:
                                        expired = time.time() - self.path.stat().st_mtime > self.stale_after_seconds
                                    except FileNotFoundError:
                                        continue
                                dead_or_recycled = (not process_is_alive(owner_pid)) or (
                                    not orphaned and _owner_pid_was_recycled(owner_pid, owner.get("started_at"))
                                )
                                if orphaned or expired or dead_or_recycled:
                                    if self._remove_observed_owner(observed):
                                        continue
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)

    def release(self) -> None:
        with self._ownership_guard:
            try:
                if not self._token:
                    return
                with _kernel_guard_lock(self.path):
                    observed = self.path.read_bytes()
                    owner = json.loads(observed)
                    if owner.get("token") == self._token and int(owner.get("pid", 0)) == os.getpid():
                        self._remove_observed_owner(observed)
            except FileNotFoundError:
                pass
            except (OSError, AttributeError, TypeError, ValueError) as error:
                print(f"Could not release collector lock {self.path}: {error}", file=sys.stderr)
            finally:
                if self._active_owners.get(self._ownership_key) is self:
                    self._active_owners.pop(self._ownership_key, None)
                self.acquired = False
                self._token = ""

