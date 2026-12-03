"""Exclusive run ownership, observed status, and explicit stale-state recovery."""

from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import socket
import uuid

from .core import save_json

GUARD = ".run.guard"


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def _try_guard(stream):
    """Use an OS lock whose ownership ends even after a hard process exit."""
    if os.name == "nt":
        import msvcrt
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _busy(exc):
    return exc.errno in {errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK}


@contextmanager
def _guard(output):
    # Keep this inode: unlinking an advisory-lock file permits concurrent owners.
    with (output / GUARD).open("a+b") as stream:
        try:
            _try_guard(stream)
        except OSError as exc:
            if _busy(exc):
                raise ValueError("Run directory is locked by another operation") from exc
            raise
        yield


def _guard_state(output):
    try:
        stream = (output / GUARD).open("rb")
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unknown"
    with stream:
        try:
            _try_guard(stream)
        except OSError as exc:
            return "busy" if _busy(exc) else "unknown"
    return "free"


def inspect_lock(output: Path, *, guard_held=False):
    """Read legacy PID locks and new owner records; uncertainty never authorizes removal."""
    path = output / ".run.lock"
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return {"state": "absent"}
    try:
        value = json.loads(raw)
        owner = {"pid": value} if type(value) is int else value
        if not isinstance(owner, dict) or type(owner.get("pid")) is not int or owner["pid"] <= 0:
            raise ValueError("Invalid lock owner")
    except (ValueError, TypeError):
        return {"state": "unknown", "reason": "Unreadable lock owner"}
    result = {"owner": owner}
    if owner.get("hostname", socket.gethostname()) != socket.gethostname():
        return {**result, "state": "unknown", "reason": "Lock belongs to another host"}
    if owner.get("format_version") == 1:
        guard = "free" if guard_held else _guard_state(output)
        if guard == "free":
            return {**result, "state": "stale", "reason": "The recorded OS lock is no longer held"}
        if guard == "busy":
            return {**result, "state": "active", "reason": "The OS lock is held"}
    if os.name == "nt":
        # os.kill(pid, 0) is not a harmless existence probe on Windows.
        return {**result, "state": "unknown", "reason": "Legacy PID liveness needs manual inspection on Windows"}
    try:
        os.kill(owner["pid"], 0)
    except ProcessLookupError:
        return {**result, "state": "stale", "reason": "The recorded process does not exist"}
    except OSError:
        return {**result, "state": "unknown", "reason": "Process liveness could not be verified"}
    return {**result, "state": "active", "reason": "The recorded process exists"}


def run_status(output: Path):
    if not (output / "run.json").is_file():
        raise ValueError("Status requires an existing run.json")
    path = output / "execution.json"
    execution = json.loads(path.read_text()) if path.exists() else {}
    lock = inspect_lock(output)
    status = execution.get("status", "unknown")
    if lock["state"] == "active" and lock.get("owner", {}).get("operation", "run") == "run":
        status = "running"
    elif status == "running":
        status = "interrupted" if lock["state"] in {"stale", "absent"} else "unknown"
    return {"status": status, "recorded_execution": execution, "lock": lock,
            "needs_recovery": lock["state"] == "stale" or
            (execution.get("status") == "running" and lock["state"] == "absent"),
            "observed_at_utc": utc_now()}


@contextmanager
def run_lock(output: Path, *, operation="run"):
    with _guard(output):
        path = output / ".run.lock"
        owner = {"format_version": 1, "pid": os.getpid(), "hostname": socket.gethostname(),
                 "operation": operation, "token": uuid.uuid4().hex, "acquired_at_utc": utc_now()}
        try:
            stream = path.open("x")
        except FileExistsError as exc:
            raise ValueError("Run directory is locked; inspect status and use status --recover-stale "
                             "only after its owner has stopped") from exc
        try:
            with stream:
                stream.write(json.dumps(owner) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            yield owner
        finally:
            # Do not remove metadata replaced by an external actor.
            try:
                if json.loads(path.read_text()).get("token") == owner["token"]:
                    path.unlink()
            except (FileNotFoundError, ValueError, AttributeError):
                pass


def recover_stale_run(output: Path):
    """Record the prior state, reconcile it, and release only a verified stale lock."""
    if not (output / "run.json").is_file():
        raise ValueError("Recovery requires an existing run.json")
    with _guard(output):
        lock = inspect_lock(output, guard_held=True)
        if lock["state"] not in {"stale", "absent"}:
            raise ValueError("Cannot recover an active or unverified lock owner")
        path = output / "execution.json"
        execution = json.loads(path.read_text()) if path.exists() else {}
        if lock["state"] == "stale" or execution.get("status") == "running":
            lock_path = output / ".run.lock"
            raw_lock = lock_path.read_text() if lock_path.exists() else None
            snapshot = Path("recovery") / ("state-" + uuid.uuid4().hex + ".json")
            now = utc_now()
            save_json(output / snapshot, {"observed_at_utc": now, "lock": lock,
                      "original_lock_text": raw_lock, "original_execution": execution})
            if execution.get("status") == "running" or not execution:
                save_json(path, {**execution, "status": "interrupted", "reconciled_at_utc": now,
                          "recovery_record": snapshot.as_posix(),
                          "stop_reason": "The previous writer is no longer active; completion was not recorded."})
            if lock["state"] == "stale":
                lock_path.unlink()
    return run_status(output)
