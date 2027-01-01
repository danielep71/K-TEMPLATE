"""Tests for the machine-wide Excel lock (tools/devbuild/excel_lock.py)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "devbuild"))

import excel_lock  # noqa: E402
import excel_process  # noqa: E402

HOLD = textwrap.dedent("""
    import sys, time
    sys.path.insert(0, {tools!r})
    import excel_lock
    from pathlib import Path
    holder = excel_lock.acquire(Path(sys.argv[1]), 5, run="child-run")
    excel_lock.note_excel(holder, 4242, 133000000000000000)
    print("held", flush=True)
    time.sleep(60)
""").format(tools=str(ROOT / "tools" / "devbuild"))


class LockTest(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "machine" / "excel.lock"

    def test_a_lock_is_recorded_and_released(self) -> None:
        holder = excel_lock.acquire(self.path, 1, run="run-1")
        record = excel_lock.read_owner(excel_lock.owner_path(self.path))
        assert record is not None
        self.assertEqual((record["status"], record["pid"], record["run"]),
                         ("held", os.getpid(), "run-1"))
        self.assertIsNone(holder.abandoned)
        excel_lock.release(holder)
        record = excel_lock.read_owner(excel_lock.owner_path(self.path))
        assert record is not None
        self.assertEqual(record["status"], "released")
        again = excel_lock.acquire(self.path, 1, run="run-2")
        self.assertIsNone(again.abandoned)
        excel_lock.release(again, leftover=True)
        # A run that could not end its Excel tells the next holder.
        third = excel_lock.acquire(self.path, 1, run="run-3")
        assert third.abandoned is not None
        self.assertEqual((third.abandoned["run"], third.abandoned["status"]), ("run-2", "leftover"))
        excel_lock.release(third)

    def child(self) -> subprocess.Popen[str]:
        process = subprocess.Popen([sys.executable, "-c", HOLD, str(self.path)],
                                   stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.kill)
        assert process.stdout is not None
        self.assertEqual(process.stdout.readline().strip(), "held")
        return process

    @unittest.skipIf(sys.platform == "win32", "signals differ on Windows")
    def test_one_holder_at_a_time_and_a_killed_holder_is_reported_not_taken_over(self) -> None:
        process = self.child()
        with self.assertRaises(excel_lock.LockTimeout) as caught:
            excel_lock.acquire(self.path, 0.3, poll=0.05)
        self.assertIn("child-run", str(caught.exception))
        # The system releases the lock of a process that ends without releasing it.
        process.send_signal(signal.SIGKILL)
        process.wait(10)
        holder = excel_lock.acquire(self.path, 5, poll=0.05, run="next-run")
        try:
            assert holder.abandoned is not None
            self.assertEqual(holder.abandoned["run"], "child-run")
            report = excel_lock.abandoned_report(holder.abandoned, lambda *_: True)
            self.assertIn("process 4242 (start 133000000000000000) is still running", report)
            self.assertIn("Nothing was ended.", report)
        finally:
            excel_lock.release(holder)

    def test_the_wait_is_bounded_by_its_timeout(self) -> None:
        slept: list[float] = []
        with mock.patch.object(excel_lock, "try_lock", return_value=False), \
                self.assertRaises(excel_lock.LockTimeout):
            excel_lock.acquire(self.path, 3, poll=2, clock=lambda: sum(slept),
                               sleep=slept.append)
        self.assertEqual(slept, [2, 1])
        self.assertLessEqual(sum(slept), 3)

    def test_the_owner_record_names_the_excel_instance(self) -> None:
        holder = excel_lock.acquire(self.path, 1)
        try:
            excel_lock.note_excel(holder, 12, 34)
            record = json.loads(excel_lock.owner_path(self.path).read_text(encoding="utf-8"))
            self.assertEqual((record["excel_pid"], record["excel_start"], record["status"]),
                             (12, 34, "held"))
        finally:
            excel_lock.release(holder)


class ReportTest(unittest.TestCase):
    def test_the_report_says_what_it_knows_of_the_leftover_excel(self) -> None:
        record: dict[str, object] = {"run": "7", "pid": 11, "acquired": "t"}
        self.assertIn("was not recorded", excel_lock.abandoned_report(record))
        record.update(excel_pid=12, excel_start=34)
        for running, text in ((True, "still running: close it by hand"),
                              (False, "no longer running"),
                              (None, "in an unknown state")):
            with self.subTest(running=running):
                report = excel_lock.abandoned_report(record, lambda *_, r=running: r)
                self.assertIn(f"process 12 (start 34) is {text}", report)
                self.assertIn("run 7", report)
                self.assertIn("Nothing was ended.", report)
        for wrong in ("12", True, None):
            with self.subTest(wrong=wrong):
                self.assertIn("was not recorded", excel_lock.abandoned_report(
                    {**record, "excel_pid": wrong}))
        self.assertIn("was not recorded", excel_lock.abandoned_report({}))
        self.assertIn("ended without releasing the lock", excel_lock.abandoned_report(record))
        self.assertIn("could not end the Excel instance it started",
                      excel_lock.abandoned_report({**record, "status": "leftover"}))

    def test_the_process_state_is_unknown_off_windows(self) -> None:
        with mock.patch.object(excel_process, "WINDOWS", False):
            self.assertIsNone(excel_process.running(os.getpid(), 0))
            self.assertEqual(excel_process.end(os.getpid(), 0, 1), "UNKNOWN")
            self.assertIsNone(excel_process.dialogs(os.getpid()))

    def test_the_dialog_check_is_described(self) -> None:
        self.assertEqual(excel_process.describe_dialogs(None),
                         "whether a dialog was open is not known")
        self.assertEqual(excel_process.describe_dialogs([]), "no dialog was open")
        self.assertEqual(excel_process.describe_dialogs(["Microsoft Visual Basic"]),
                         "a dialog was open: 'Microsoft Visual Basic'")

    def test_no_process_is_looked_up_or_ended_by_name(self) -> None:
        for name in ("excel_process.py", "excel_lock.py"):
            text = (ROOT / "tools" / "devbuild" / name).read_text(encoding="utf-8")
            for call in ("taskkill", "psutil", "process_iter", ".kill(",
                         "CreateToolhelp32Snapshot"):
                with self.subTest(name=name, call=call):
                    self.assertNotIn(call, text)

    def test_an_unreadable_owner_record_is_none(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "owner.json"
            self.assertIsNone(excel_lock.read_owner(path))
            path.write_text("[]", encoding="utf-8")
            self.assertIsNone(excel_lock.read_owner(path))
            path.write_text("{", encoding="utf-8")
            self.assertIsNone(excel_lock.read_owner(path))


class FakeKernel32:
    """The kernel32 calls excel_process.end makes, with the start time of the process
    that holds the id set by the test."""

    def __init__(self, start: int, exits: bool = True, opens: bool = True) -> None:
        self.start, self.exits, self.opens = start, exits, opens
        self.terminated: list[int] = []
        self.closed: list[int] = []

    def OpenProcess(self, access: int, inherit: bool, process_id: int) -> int:  # noqa: N802
        return 99 if self.opens else 0

    def GetProcessTimes(self, handle: int, created: object, *_: object) -> int:  # noqa: N802
        time = created._obj  # type: ignore[attr-defined]
        time.dwHighDateTime, time.dwLowDateTime = self.start >> 32, self.start & 0xFFFFFFFF
        return 1

    def TerminateProcess(self, handle: int, code: int) -> int:  # noqa: N802
        self.terminated.append(handle)
        return 1

    def WaitForSingleObject(self, handle: int, milliseconds: int) -> int:  # noqa: N802
        return 0 if self.exits else 258

    def CloseHandle(self, handle: int) -> int:  # noqa: N802
        self.closed.append(handle)
        return 1


class EndTest(unittest.TestCase):
    START = 133_000_000_000_000_123

    def end(self, kernel32: FakeKernel32, error: int = 0) -> str:
        with mock.patch.object(excel_process, "WINDOWS", True), \
                mock.patch.object(excel_process, "_kernel32", return_value=kernel32), \
                mock.patch.object(excel_process, "_last_error", return_value=error):
            return excel_process.end(4242, self.START, 1)

    def test_only_the_process_with_the_recorded_start_time_is_ended(self) -> None:
        recorded = FakeKernel32(self.START)
        self.assertEqual(self.end(recorded), "STOPPED")
        self.assertEqual((recorded.terminated, recorded.closed), ([99], [99]))
        # Same id, another start time: another process, maybe another Excel. Left alone.
        other = FakeKernel32(self.START + 1)
        self.assertEqual(self.end(other), "EXITED")
        self.assertEqual((other.terminated, other.closed), ([], [99]))

    def test_a_process_that_cannot_be_opened_is_gone_only_when_no_process_has_the_id(
            self) -> None:
        access_denied = 5
        for error, ended, running in ((excel_process.ERROR_INVALID_PARAMETER, "EXITED", False),
                                      (access_denied, "UNKNOWN", None), (0, "UNKNOWN", None)):
            with self.subTest(error=error):
                kernel32 = FakeKernel32(self.START, opens=False)
                self.assertEqual(self.end(kernel32, error), ended)
                self.assertEqual(kernel32.terminated, [])
                with mock.patch.object(excel_process, "WINDOWS", True), \
                        mock.patch.object(excel_process, "_kernel32", return_value=kernel32), \
                        mock.patch.object(excel_process, "_last_error", return_value=error):
                    self.assertIs(excel_process.running(4242, self.START), running)

    def test_a_process_that_does_not_exit_is_reported(self) -> None:
        self.assertEqual(self.end(FakeKernel32(self.START, exits=False)), "SURVIVED")


if __name__ == "__main__":
    unittest.main()
