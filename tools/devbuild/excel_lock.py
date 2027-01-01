#!/usr/bin/env python3
"""Hold the machine-wide lock that lets one Excel job run at a time.

The lock is an operating-system lock on the first byte of a lock file: through
msvcrt on Windows, flock elsewhere. The system releases it when the process
that holds it ends, so a job that is cancelled or crashes never leaves the
lock held, and no lock is ever taken over by guesswork.

Beside the lock file, an owner record (``<lock>.owner.json``) names the
holder: its process, its run, when it took the lock, and, once the Excel run
has started Excel, the process id and start time of that instance. A holder
that ends without releasing leaves the status ``held``, and one whose run
could not end its Excel instance leaves ``leftover``; the next holder reports
either, with that Excel process and whether it still runs, and ends nothing. A person closes a leftover Excel by hand
(docs/repo_governance/RUNNERS.md, "Excel on a self-hosted runner").

Standard library only.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import excel_process  # noqa: E402

# Seconds between two attempts to take a lock another job holds.
POLL = 2.0


class LockTimeout(Exception):
    """Another job held the lock until the wait ran out."""


@dataclass
class Holder:
    """A lock this process holds, and the holder before it that ended without
    releasing, if any."""

    handle: IO[bytes]
    path: Path
    owner_path: Path
    abandoned: dict[str, Any] | None


def owner_path(path: Path) -> Path:
    return path.with_name(path.name + ".owner.json")


def try_lock(handle: IO[bytes]) -> bool:
    """Take the lock without waiting; False when another process holds it."""
    handle.seek(0)
    try:
        if sys.platform == "win32":
            import msvcrt  # noqa: PLC0415 - Windows only

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl  # noqa: PLC0415 - POSIX only

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def unlock(handle: IO[bytes]) -> None:
    handle.seek(0)
    if sys.platform == "win32":
        import msvcrt  # noqa: PLC0415 - Windows only

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl  # noqa: PLC0415 - POSIX only

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def read_owner(path: Path) -> dict[str, Any] | None:
    """The owner record, or None when it is absent or unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_owner(path: Path, record: dict[str, Any]) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def acquire(path: Path, timeout: float, *, run: str = "", poll: float = POLL, clock: Callable[[], float] = time.monotonic,
            sleep: Callable[[float], None] = time.sleep) -> Holder:
    """Take the lock at ``path``, waiting at most ``timeout`` seconds, and record
    this process as its owner. Raises LockTimeout when the wait runs out."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    deadline = clock() + timeout
    while not try_lock(handle):
        remaining = deadline - clock()
        if remaining <= 0:
            handle.close()
            holder = read_owner(owner_path(path)) or {}
            raise LockTimeout(f"another Excel job still holds {path} after {timeout:g} s "
                              f"(run {holder.get('run') or 'unknown'}, process "
                              f"{holder.get('pid', 'unknown')})")
        sleep(min(poll, remaining))
    previous = read_owner(owner_path(path))
    abandoned = previous if previous and previous.get("status") in ("held", "leftover") else None
    write_owner(owner_path(path), {
        "status": "held", "pid": os.getpid(), "run": run, "acquired": now()})
    return Holder(handle, path, owner_path(path), abandoned)


def release(holder: Holder, leftover: bool = False) -> None:
    """Mark the lock released, then release it. With ``leftover``, the run could not
    end the Excel instance it started, and the record says so to the next holder."""
    try:
        record = read_owner(holder.owner_path) or {}
        record.update(status="leftover" if leftover else "released", released=now())
        write_owner(holder.owner_path, record)
    finally:
        try:
            unlock(holder.handle)
        finally:
            holder.handle.close()


def note_excel(holder: Holder, process_id: int, start: int) -> None:
    """Record in the owner record the Excel instance this holder's run started."""
    record = read_owner(holder.owner_path) or {}
    record.update(excel_pid=process_id, excel_start=start)
    write_owner(holder.owner_path, record)


def excel_of(record: dict[str, Any]) -> tuple[int, int] | None:
    """The Excel process id and start time a holder recorded, or None."""
    process_id, start = record.get("excel_pid"), record.get("excel_start")
    if isinstance(process_id, int) and isinstance(start, int) \
            and not isinstance(process_id, bool) and not isinstance(start, bool):
        return process_id, start
    return None


def abandoned_report(record: dict[str, Any],
                     running: Callable[[int, int], bool | None] = excel_process.running
                     ) -> str:
    """What the next holder says about a holder that ended without releasing."""
    found = excel_of(record)
    if found is None:
        excel = ("its Excel process was not recorded: look for an EXCEL.EXE of the runner's "
                 "user and close it by hand")
    else:
        state = {True: "still running: close it by hand", False: "no longer running",
                 None: "in an unknown state: check it by hand"}[running(*found)]
        excel = f"its Excel process {found[0]} (start {found[1]}) is {state}"
    ended = ("could not end the Excel instance it started" if record.get("status") == "leftover"
             else "ended without releasing the lock")
    return (f"excel-lock: the previous Excel job (run {record.get('run') or 'unknown'}, "
            f"process {record.get('pid', 'unknown')}, since {record.get('acquired', 'unknown')}) "
            f"{ended}; {excel}. Nothing was ended.")
