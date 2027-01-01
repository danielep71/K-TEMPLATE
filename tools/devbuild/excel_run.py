#!/usr/bin/env python3
"""Record an Excel run of the harness certification with one command, on Windows.

Usage: python tools/devbuild/excel_run.py [--evidence FOLDER] [--timeout SECONDS]
                                         [--enable-timeout SECONDS] [--operator NAME]
                                         [--unattended --lock FILE]
                                         [--lock-timeout SECONDS]
                                         [--macro-timeout SECONDS]
       python tools/devbuild/excel_run.py --check-cleanup [--evidence FOLDER]

Run it in a clean checkout of the candidate commit, on Windows with Excel
installed. It replaces the steps of a run by hand
(docs/repo_governance/EXCEL_RUN.md), and never needs Trust access to the VBA
project object model:

1. builds the development workbook with build_workbook.py, and stops if the
   build is not evidence-grade (a change in the checkout);
2. empties the evidence folder (default test-results/excel-run, which Git
   ignores; a folder under test-results/ is emptied, any other must be empty
   or absent);
3. opens the workbook read-only in a visible Excel through COM, from
   PowerShell started with -NoProfile and -EncodedCommand. It changes no
   macro setting: where Excel opens it with macros disabled, as under a
   policy that makes programs follow the user's macro setting
   (VALIDATION_PLAN.md, HB-02), you click Enable Content once, which enables
   them without reopening the workbook (HB-04), and the command waits for
   that, up to --enable-timeout seconds. Then it runs the certification entry
   point of the example suite and of each project suite the policy lists, in
   order, qualified with the workbook's name so that Application.Run reaches
   an Option Private Module module (HB-03), with the evidence folder and
   tests/fixtures, closes the workbook without saving and quits Excel. It
   records the process id and start time of the Excel instance it started,
   and if that instance is still running QUIT_WAIT seconds after it quits,
   it ends that process, never another one: a process whose name or start
   time differs is left alone. It prints how Excel ended (excel-quit:), and
   the report records it;
4. writes host.txt, the host record of docs/methodology/TEST_HARNESS.md:
   the operator (--operator, by default the Windows user), when the run
   started and finished, Windows from the registry, the Excel build, its
   bitness (from the EXCEL.EXE header), AutomationSecurity as Excel reports
   it (read, never set), the Trust access to the VBA project as the registry
   holds it, the references the build gives the project, compile=ON_DEMAND,
   because no automated run can compile the whole project without Trust
   access, so VBA compiled only the modules the run called (check_excel_run.py
   accepts it only with identity by rebuild, as step 5 checks it), and the
   outcome. It writes the record also when the run stops early: Excel
   unavailable, macros not enabled in time, a timeout, or a run that stopped
   before its end;
5. runs tools/check_excel_run.py with --workbook and --require-binding: with
   no exported folder it proves identity by rebuilding the commit and
   comparing the workbook's parts. It prints the report, and saves it
   beside the evidence folder as <folder>-report.txt, with how Excel ended.

While Excel runs, a watchdog reads the script's output: past --timeout
seconds for the whole run, or --macro-timeout seconds for one entry point,
it records which dialog that instance showed, ends that instance, and only
that one, by its process id and start time, and the run ends
EXECUTION_TIMEOUT. The script also counts the Excel processes it did not
start, and leaves them alone (excel-others:).

The cleanup result is kept apart from the test result: the command writes
it to <folder>-cleanup.txt, and --check-cleanup reads it and fails when the
Excel instance of the run may still be running, whatever the tests found.

On a self-hosted runner (docs/repo_governance/RUNNERS.md, "Excel on a
self-hosted runner"), --unattended does not wait for Enable Content: the
macros run at once from a trusted location, or the run fails. It needs
--lock, a file every Excel job on the computer names: the command holds an
operating-system lock on it while Excel runs, waiting up to --lock-timeout
seconds for another job, and reports a previous job that left its Excel
running (excel_lock.py).

It exits 0 when the check passes, 1 when it fails or the run could not
complete, and 2 for an invalid option, or when it is not run on Windows.
--check-cleanup exits 0 when the cleanup passed and 1 otherwise, on any
system. Standard library only.
It reads the macro setting and the Trust access only; it changes neither.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "tools"))

import build_workbook  # noqa: E402
import check_excel_run  # noqa: E402
import excel_lock  # noqa: E402
import excel_process  # noqa: E402
import vba_project  # noqa: E402

DEFAULT_EVIDENCE = Path("test-results") / "excel-run"
WORKBOOK = Path("test-results") / "build" / "Workbook-development.xlsm"
FIXTURES = Path("tests") / "fixtures"
# References every VBA project in Excel has, besides those the build writes.
IMPLICIT_REFERENCES = ("Visual Basic For Applications", "Microsoft Excel 16.0 Object Library")
WINDOWS_KEY = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
# Windows 11 keeps "Windows 10" in ProductName; its builds start at 22000.
WINDOWS_11_BUILD = 22000
# Seconds to wait, after Quit, for the Excel instance the run started to exit
# before its process is ended; then seconds to wait for it to end.
QUIT_WAIT = 30
STOP_WAIT = 10
# How the Excel instance the run started ended, as the script prints it
# (EXCEL-QUIT=): what the command then tells you.
QUIT_RESULTS = {
    "EXITED": "Excel exited after Quit",
    "STOPPED": (f"Excel was still running {QUIT_WAIT} s after Quit, so the run ended the "
                "process of the instance it started, and no other"),
    "SURVIVED": ("the Excel instance this run started is still running and could not be "
                 "ended: close it yourself"),
    "UNKNOWN": ("whether the Excel instance this run started has exited is not known: if "
                "an Excel window of this run is left open, close it"),
}


# Seconds the script has, once the watchdog has ended its Excel, to finish its own
# cleanup and print how Excel ended, before PowerShell itself is ended.
WATCHDOG_GRACE = 15
# Seconds an unattended run waits for the workbook's macros to run: nobody clicks
# Enable Content, so they run at once from a trusted location or never.
UNATTENDED_ENABLE_WAIT = 10
# How Excel ended when the cleanup passed: it exited, the run ended it, or it was
# never started.
CLEANUP_PASSES = ("EXITED", "STOPPED", "NOT-STARTED")
UNATTENDED_HINT = ("the workbook's macros did not run, and nobody can click Enable Content "
                   "in an unattended run: on the runner, trust the folder the job builds the "
                   "workbook in (docs/repo_governance/RUNNERS.md, \"Excel on a self-hosted "
                   "runner\"), then run the job again")


@dataclass
class Watch:
    """What the watchdog of run_excel saw: the Excel process the script started (id
    and start time), the entry point running, and, if it stepped in, why, what the
    dialog check found and how ending Excel went (a key of QUIT_RESULTS)."""

    owned: tuple[int, int] | None = None
    macro: str | None = None
    fired: str | None = None
    dialogs: str | None = None
    ended: str | None = None


class RunError(Exception):
    """The run could not be recorded."""


class ExcelStopped(RunError):
    """The run stopped before PowerShell returned: its outcome and what it printed."""

    def __init__(self, message: str, outcome: str, output: str = "") -> None:
        super().__init__(message)
        self.outcome = outcome
        self.output = output


def built_references() -> list[str]:
    """The references of the project build_workbook.py writes, by their names in Excel."""
    return [*IMPLICIT_REFERENCES,
            *(libid.rsplit("#", 1)[1] for _, libid in vba_project.REFERENCES)]


def describe_windows(values: Mapping[str, object]) -> str:
    """The text winver shows, from the CurrentVersion registry values."""
    build = str(values.get("CurrentBuild", "")).strip()
    product = str(values.get("ProductName", "Windows")).strip()
    if build.isdigit() and int(build) >= WINDOWS_11_BUILD:
        product = product.replace("Windows 10", "Windows 11")
    version = str(values.get("DisplayVersion", "")).strip()
    patch = values.get("UBR")
    full = f"{build}.{patch}" if build and patch is not None else build
    return ", ".join(part for part in (product, f"version {version}" if version else "",
                                       f"OS build {full}" if full else "") if part)


def windows_version() -> str:
    """The Windows description; a value that is absent is left out, and a read
    that fails otherwise raises OSError, so that it is not mistaken for one."""
    import winreg  # Windows only

    values: dict[str, object] = {}
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, WINDOWS_KEY) as key:  # type: ignore[attr-defined]
        for name in ("ProductName", "DisplayVersion", "CurrentBuild", "UBR"):
            try:
                values[name] = winreg.QueryValueEx(key, name)[0]  # type: ignore[attr-defined]
            except FileNotFoundError:
                continue
    return describe_windows(values)


def host_record(fields: Mapping[str, str]) -> str:
    """The host record: one key=value line per field of check_excel_run.HOST_FIELDS,
    UNKNOWN for a value the run could not read."""
    return "".join(f"{key}={fields.get(key) or check_excel_run.UNKNOWN}\n"
                   for key in check_excel_run.HOST_FIELDS)


def now() -> str:
    """The local time with its UTC offset, to the second."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


# The Machine field of a PE header, for the bitness of EXCEL.EXE.
PE_MACHINES = {0x8664: "64-bit", 0x014C: "32-bit"}


def executable_bitness(path: Path) -> str:
    """The bitness of a Windows executable, from its PE header; UNKNOWN when it
    cannot be read."""
    try:
        with path.open("rb") as file:
            header = file.read(64)
            file.seek(int.from_bytes(header[0x3C:0x40], "little"))
            signature = file.read(6)
    except (OSError, ValueError):
        return check_excel_run.UNKNOWN
    if header[:2] != b"MZ" or signature[:4] != b"PE\0\0":
        return check_excel_run.UNKNOWN
    return PE_MACHINES.get(int.from_bytes(signature[4:6], "little"), check_excel_run.UNKNOWN)


def registry_value(hive: str, key: str, name: str) -> object | None:
    """A registry value, read only; None when the key or the value is absent
    (FileNotFoundError). Any other failure, such as a denied read, raises
    OSError: an unread value is not an absent one."""
    import winreg  # Windows only

    try:
        with winreg.OpenKey(getattr(winreg, hive), key) as handle:  # type: ignore[attr-defined]
            value: object = winreg.QueryValueEx(handle, name)[0]  # type: ignore[attr-defined]
    except FileNotFoundError:
        return None
    return value


def vba_project_access(version: str,
                       read: Callable[[str, str, str], object | None] = registry_value) -> str:
    """Trust access to the VBA project object model, as the AccessVBOM value
    holds it: a policy value before the user's own setting, off when none is set.
    UNKNOWN when a location could not be read, rather than a setting of lower
    precedence."""
    security = rf"Microsoft\Office\{version}\Excel\Security"
    for hive, key in (("HKEY_CURRENT_USER", rf"Software\Policies\{security}"),
                      ("HKEY_LOCAL_MACHINE", rf"SOFTWARE\Policies\{security}"),
                      ("HKEY_CURRENT_USER", rf"Software\{security}")):
        try:
            value = read(hive, key, "AccessVBOM")
        except OSError:
            return check_excel_run.UNKNOWN
        if value is not None:
            return "TRUSTED" if value == 1 else "NOT_TRUSTED"
    return "NOT_TRUSTED"


def excel_host(output: str) -> dict[str, str]:
    """The Excel fields of the host record, from the EXCEL-<NAME>= lines the
    script prints once Excel has started."""
    found = {}
    for line in output.splitlines():
        name, separator, value = line.strip().partition("=")
        if separator and name.startswith("EXCEL-"):
            found[name.removeprefix("EXCEL-")] = value.strip()
    version, build, path = (found.get(name, "") for name in ("VERSION", "BUILD", "PATH"))
    security = found.get("AUTOMATION-SECURITY", "")
    names = check_excel_run.AUTOMATION_SECURITY
    fields = {"excel": f"{version} build {build}" if version and build else "",
              "bitness": executable_bitness(Path(path) / "EXCEL.EXE") if path else "",
              "automation_security": names[int(security) - 1]
              if security.isdigit() and 1 <= int(security) <= len(names) else ""}
    if version:
        try:
            fields["vba_project_access"] = vba_project_access(version)
        except ImportError:
            pass
    return fields


def excel_quit(output: str) -> str:
    """How the Excel instance the run started ended, from the EXCEL-QUIT= line the
    script prints: a key of QUIT_RESULTS, UNKNOWN when the line is absent (Excel did
    not start, or PowerShell stopped first) or holds another value."""
    result = check_excel_run.UNKNOWN
    for line in output.splitlines():
        name, separator, value = line.strip().partition("=")
        if separator and name == "EXCEL-QUIT":
            result = value.strip()
    return result if result in QUIT_RESULTS else check_excel_run.UNKNOWN


def quit_line(result: str) -> str:
    """The line that says how Excel ended, for the output and the report."""
    return f"excel-quit: {result} ({QUIT_RESULTS[result]})"


def with_quit(report: str, result: str) -> str:
    """The report, with how Excel ended after its Outcome line."""
    lines = report.splitlines()
    at = next((index + 1 for index, line in enumerate(lines) if line.startswith("Outcome: ")),
              len(lines))
    return "\n".join([*lines[:at], quit_line(result), *lines[at:]])


def windows_found() -> str:
    try:
        return windows_version()
    except (OSError, ImportError):
        return check_excel_run.UNKNOWN


def prepare(folder: Path, root: Path) -> None:
    """An empty evidence folder. Only a folder under test-results/ is emptied."""
    scratch = (root / "test-results").resolve()
    folder = folder.resolve()
    if folder.exists() and any(folder.iterdir()):
        if scratch not in folder.parents:
            raise RunError(f"{folder} is not empty, and only a folder under {scratch} is "
                           "emptied: choose an empty or new folder")
        shutil.rmtree(folder)
    folder.mkdir(parents=True, exist_ok=True)


def quoted(text: str) -> str:
    """A PowerShell single-quoted literal."""
    return "'" + text.replace("'", "''") + "'"


def powershell_script(workbook: Path, folder: Path, fixtures: Path,
                      entry_points: Sequence[str], probe: str, enable_timeout: int,
                      quit_wait: int = QUIT_WAIT) -> str:
    """Open the workbook read-only, wait until its macros run, run each certification
    entry point (``Module.Procedure``) in order, close without saving, quit. Every
    entry point runs even when an earlier one fails, so each suite leaves its logs; the
    first failure is reported. Each name is qualified with the workbook's name (``$prefix``),
    which lets Application.Run reach an Option Private Module module (HB-03). It never
    changes a macro setting: when the workbook opens with macros disabled (HB-02), a
    person enables them with Enable Content, without reopening it (HB-04). Once Excel
    has started it prints its version, build, folder and AutomationSecurity, which it
    only reads, for the host record. It records the process id of that instance, from
    its window, and the process start time. After Quit it waits up to ``quit_wait``
    seconds for that process to exit, then ends it, but only while its name is EXCEL
    and its start time is the one recorded, so that a process that reuses the id is
    never touched; it prints EXCEL-QUIT= with the result (QUIT_RESULTS). For the
    watchdog of run_excel, it prints EXCEL-PROCESS= with that id and start time,
    and EXCEL-MACRO= and EXCEL-MACRO-DONE= around each entry point. Last, it prints
    EXCEL-OTHERS= with how many other Excel processes run, which it leaves alone.
    Its exit code says how the run ended (OUTCOME_BY_EXIT)."""
    calls = "\n".join(
        f"""        Write-Output ("EXCEL-MACRO=" + {quoted(entry)})
        try {{
            [void]$excel.Run($prefix + {quoted(entry)}, $evidence, $fixtures)
        }} catch {{
            if (-not $failure) {{ $failure = {quoted(entry + ": ")} + $_.Exception.Message }}
        }}
        Write-Output ("EXCEL-MACRO-DONE=" + {quoted(entry)})""" for entry in entry_points)
    return f"""$ErrorActionPreference = 'Stop'
# Progress records would reach the caller as CLIXML on standard error.
$ProgressPreference = 'SilentlyContinue'
$workbookPath = {quoted(str(workbook))}
$evidence = {quoted(str(folder))}
$fixtures = {quoted(str(fixtures))}
$excel = $null
$book = $null
$failure = $null
$stopped = $null
$excelId = $null
$excelStart = $null
try {{
    $excel = New-Object -ComObject Excel.Application
    # The process of this instance, from its window, and when it started: after
    # Quit, only a process with this id, name and start time is ever ended.
    try {{
        if (-not ('ExcelRunWindow' -as [type])) {{
            Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class ExcelRunWindow {{
    [DllImport("user32.dll")]
    public static extern uint GetWindowThreadProcessId(IntPtr window, out uint processId);
}}
'@
        }}
        [uint32]$windowProcess = 0
        $window = [IntPtr][int64]$excel.Hwnd
        [void][ExcelRunWindow]::GetWindowThreadProcessId($window, [ref]$windowProcess)
        if ($windowProcess -ne 0) {{
            $excelStart = (Get-Process -Id ([int]$windowProcess)).StartTime
            $excelId = [int]$windowProcess
        }}
    }} catch {{
        $excelId = $null
        $excelStart = $null
    }}
    # For the watchdog and the machine lock: the id and start time, as a FILETIME.
    if ($null -ne $excelId) {{
        Write-Output ("EXCEL-PROCESS=" + $excelId + ";" + $excelStart.ToUniversalTime().ToFileTimeUtc())
    }}
    # Read only, for the host record: the macro policy is recorded, never set.
    Write-Output ("EXCEL-VERSION=" + $excel.Version)
    Write-Output ("EXCEL-BUILD=" + $excel.Build)
    Write-Output ("EXCEL-PATH=" + $excel.Path)
    Write-Output ("EXCEL-AUTOMATION-SECURITY=" + [int]$excel.AutomationSecurity)
    $excel.Visible = $true
    $excel.DisplayAlerts = $false
    # UpdateLinks 0, ReadOnly: the workbook on disk stays the build.
    $book = $excel.Workbooks.Open($workbookPath, 0, $true)
    [void]$book.Activate()
    $prefix = "'" + $book.Name.Replace("'", "''") + "'!"
    # Wait until the workbook's macros run: at once where Excel enables them, or
    # after a person clicks Enable Content. The probe only reads harness state.
    $deadline = (Get-Date).AddSeconds({enable_timeout})
    $enabled = $false
    while (-not $enabled) {{
        try {{
            [void]$excel.Run($prefix + {quoted(probe)})
            $enabled = $true
        }} catch {{
            if ((Get-Date) -gt $deadline) {{ break }}
            Start-Sleep -Seconds 2
        }}
    }}
    if (-not $enabled) {{
        $failure = "NOT-ENABLED"
    }} else {{
{calls}
    }}
}} catch {{
    # Excel did not start, or the run stopped before the certification ended.
    $stopped = if ($null -eq $excel) {{ "UNAVAILABLE" }} else {{ "INCOMPLETE" }}
    $failure = $_.Exception.Message
}} finally {{
    $started = $null -ne $excel
    try {{
        if ($null -ne $book) {{
            $book.Close($false)
            [void][System.Runtime.InteropServices.Marshal]::FinalReleaseComObject($book)
            $book = $null
        }}
        if ($null -ne $excel) {{
            $excel.Quit()
            [void][System.Runtime.InteropServices.Marshal]::FinalReleaseComObject($excel)
            $excel = $null
        }}
        [GC]::Collect()
        [GC]::WaitForPendingFinalizers()
        [GC]::Collect()
    }} finally {{
        # Runs even when closing failed. The instance this script started has
        # {quit_wait} s to exit; past that its process is ended, but only while the
        # process with its id still has its name and its start time.
        $quit = "UNKNOWN"
        if ($null -ne $excelId -and $null -ne $excelStart) {{
            try {{
                $process = Get-Process -Id $excelId -ErrorAction SilentlyContinue
                if ($null -eq $process -or $process.WaitForExit({quit_wait * 1000})) {{
                    $quit = "EXITED"
                }} else {{
                    $process.Refresh()
                    if ($process.ProcessName -ne 'EXCEL' -or $process.StartTime -ne $excelStart) {{
                        # Another process has the id now: this instance exited.
                        $quit = "EXITED"
                    }} else {{
                        try {{ Stop-Process -InputObject $process -Force }} catch {{ }}
                        $ended = $process.WaitForExit({STOP_WAIT * 1000})
                        $quit = if ($ended) {{ "STOPPED" }} else {{ "SURVIVED" }}
                    }}
                }}
            }} catch {{
                $quit = "UNKNOWN"
            }}
        }}
        if ($started) {{ Write-Output ("EXCEL-QUIT=" + $quit) }}
        # Reported, never ended: the Excel processes this script did not start.
        try {{
            $others = @(Get-Process -Name EXCEL -ErrorAction SilentlyContinue |
                Where-Object {{ $_.Id -ne $excelId }}).Count
            Write-Output ("EXCEL-OTHERS=" + $others)
        }} catch {{
            Write-Output "EXCEL-OTHERS=UNKNOWN"
        }}
    }}
}}
if ($failure -eq "NOT-ENABLED") {{
    Write-Output "EXCEL-RUN=NOT-ENABLED"
    exit 4
}}
if ($stopped -eq "UNAVAILABLE") {{
    Write-Output "EXCEL-RUN=UNAVAILABLE; $failure"
    exit 5
}}
if ($stopped) {{
    Write-Output "EXCEL-RUN=INCOMPLETE; $failure"
    exit 6
}}
if ($failure) {{
    Write-Output "EXCEL-RUN=ERROR; $failure"
    exit 3
}}
Write-Output "EXCEL-RUN=DONE"
"""


def entry_points(policy: check_excel_run.Policy) -> list[str]:
    """The certification entry point of the example suite, then of each project suite,
    as ``Module.Procedure``."""
    return [f"{Path(policy.suite_source).stem}.{policy.entry_point}",
            *(f"{Path(item.source).stem}.{item.entry_point}" for item in policy.project_suites)]


def encoded(script: str) -> str:
    """The script as -EncodedCommand takes it: Base64 of UTF-16LE."""
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def powershell_command(script: str) -> list[str]:
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand",
            encoded(script)]


def process_line(line: str) -> tuple[int, int] | None:
    """The id and start time of an EXCEL-PROCESS= line, or None."""
    name, separator, value = line.strip().partition("=")
    if not separator or name != "EXCEL-PROCESS":
        return None
    process_id, _, start = value.partition(";")
    try:
        return int(process_id), int(start)
    except ValueError:
        return None


def step_in(process: subprocess.Popen[str], watch: Watch, reason: str) -> None:
    """End the Excel the script started, and only that one, then let the script
    finish its cleanup; past WATCHDOG_GRACE, end PowerShell, the run's own child."""
    watch.fired = reason
    if watch.owned is not None:
        watch.dialogs = excel_process.describe_dialogs(excel_process.dialogs(watch.owned[0]))
        watch.ended = excel_process.end(*watch.owned, STOP_WAIT)
    else:
        watch.dialogs = excel_process.describe_dialogs(None)
        watch.ended = check_excel_run.UNKNOWN
    try:
        process.wait(WATCHDOG_GRACE)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def observe(line: str, watch: Watch, on_process: Callable[[int, int], None] | None) -> str:
    """Note in ``watch`` what a line of the script says; return MACRO when an entry
    point starts, DONE when it returns, and an empty string otherwise."""
    found = process_line(line)
    if found is not None:
        watch.owned = found
        if on_process is not None:
            on_process(*found)
        return ""
    name, _, value = line.strip().partition("=")
    if name == "EXCEL-MACRO":
        watch.macro = value
        return "MACRO"
    if name == "EXCEL-MACRO-DONE":
        watch.macro = None
        return "DONE"
    return ""


def run_excel(script: str, timeout: int, macro_timeout: int = 0, watch: Watch | None = None,
              on_process: Callable[[int, int], None] | None = None,
              command: Sequence[str] | None = None,
              clock: Callable[[], float] = time.monotonic) -> tuple[int, str]:
    """Run the script and return its exit code and output. A watchdog reads the output
    as it comes: when the run lasts ``timeout`` seconds, or one entry point
    ``macro_timeout`` seconds (0: no limit), it ends the Excel process the script
    started, by its id and start time, records why in ``watch`` and raises
    ExcelStopped (EXECUTION_TIMEOUT)."""
    watch = watch if watch is not None else Watch()
    try:
        process = subprocess.Popen(list(command or powershell_command(script)),
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, errors="replace")
    except OSError as error:
        raise ExcelStopped(f"PowerShell could not be started: {error}", "UNAVAILABLE") \
            from error
    lines: queue.Queue[str | None] = queue.Queue()

    def read() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            lines.put(line)
        lines.put(None)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    printed: list[str] = []
    started = clock()
    macro_deadline: float | None = None
    reason = None
    while True:
        deadline = min(started + timeout, macro_deadline or started + timeout)
        try:
            line = lines.get(timeout=max(0.0, min(deadline - clock(), 1.0)))
        except queue.Empty:
            line = ""
        if line is None:
            break
        if line:
            printed.append(line.rstrip("\r\n"))
            seen = observe(line, watch, on_process)
            if seen == "MACRO":
                macro_deadline = clock() + macro_timeout if macro_timeout > 0 else None
            elif seen == "DONE":
                macro_deadline = None
        if macro_deadline is not None and clock() >= macro_deadline:
            reason = f"{watch.macro} ran longer than {macro_timeout} s"
        elif clock() >= started + timeout:
            reason = f"Excel did not finish within {timeout} s"
        if reason:
            step_in(process, watch, reason)
            reader.join(5)
            printed.extend(rest.rstrip("\r\n") for rest in list(lines.queue) if rest)
            raise ExcelStopped(f"{reason}; the watchdog ended the Excel instance this run "
                               f"started ({watch.ended}), and {watch.dialogs}. Close any "
                               "dialog, then run TEST_Harness.ResetTests if it reports "
                               "recovery", "EXECUTION_TIMEOUT", "\n".join(printed).strip())
    process.wait()
    reader.join(5)
    return process.returncode, "\n".join(printed).strip()


# The exit code of the PowerShell script when the macros were never enabled.
NOT_ENABLED = 4
# The outcome of the host record for each exit code of the PowerShell script:
# every entry point returned, one raised, the macros were never enabled, Excel
# did not start, or the run stopped before its end. Any other code is INCOMPLETE.
OUTCOME_BY_EXIT = {0: "PASS", 3: "FAIL", NOT_ENABLED: "NOT_ENABLED", 5: "UNAVAILABLE",
                   6: "INCOMPLETE"}
ENABLE_HINT = ("Excel opens the workbook now. If it shows a yellow bar SECURITY WARNING, "
               "Macros have been disabled, click Enable Content (or File > Info > Enable "
               "Content > Enable All Content). Change nothing else, and leave Excel alone "
               "until it closes.")


def cleanup_path(folder: Path) -> Path:
    """The cleanup record, beside the evidence folder."""
    return folder.parent / f"{folder.name}-cleanup.txt"


def excel_others(output: str) -> str:
    """How many Excel processes the run did not start were running at its end."""
    result = check_excel_run.UNKNOWN
    for line in output.splitlines():
        name, separator, value = line.strip().partition("=")
        if separator and name == "EXCEL-OTHERS" and value.strip().isdigit():
            result = value.strip()
    return result


def cleanup_fields(quit_result: str, watch: Watch, others: str) -> dict[str, str]:
    """The cleanup record: how Excel ended, what the watchdog did, the Excel processes
    left alone, and the result. The cleanup passes when the Excel instance the run
    started is gone, or was never started."""
    gone = watch.ended in ("STOPPED", "EXITED") if watch.fired else quit_result in CLEANUP_PASSES
    return {"excel-quit": quit_result,
            "watchdog": (f"{watch.fired}; {watch.dialogs}; Excel {watch.ended}" if watch.fired
                         else "none"),
            "excel-others": others,
            "cleanup": "PASS" if gone else "FAIL"}


def write_cleanup(path: Path, fields: Mapping[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{name}={value}\n" for name, value in fields.items()),
                    encoding="utf-8")


def check_cleanup(folder: Path) -> int:
    """Print the cleanup record of the run with this evidence folder; 0 when the
    cleanup passed, 1 when it failed or no run left a record."""
    path = cleanup_path(folder)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        print(f"excel-cleanup: FAIL (no cleanup record at {path}: the run did not start, "
              "or stopped before it wrote one)")
        return 1
    fields = dict(line.partition("=")[::2] for line in text.splitlines() if "=" in line)
    for name, value in fields.items():
        print(f"{name}: {value}")
    if fields.get("cleanup") == "PASS":
        print("excel-cleanup: PASS")
        return 0
    print("excel-cleanup: FAIL (the Excel instance this run started may still be running: "
          "close it on the runner, docs/repo_governance/RUNNERS.md, \"Excel on a self-hosted "
          "runner\")")
    return 1


def run_name() -> str:
    """The workflow run that holds the lock, for the next holder's report."""
    if os.environ.get("GITHUB_RUN_ID"):
        return (f"{os.environ['GITHUB_RUN_ID']}/{os.environ.get('GITHUB_RUN_ATTEMPT', '1')} "
                f"{os.environ.get('GITHUB_JOB', '')}").strip()
    return f"local {getpass.getuser()}"


def take_lock(lock: Path, timeout: int) -> excel_lock.Holder:
    """Take the machine-wide lock, and report a previous holder that left it."""
    try:
        holder = excel_lock.acquire(lock, timeout, run=run_name())
    except excel_lock.LockTimeout as error:
        raise RunError(str(error)) from error
    print(f"excel-lock: held {lock}")
    if holder.abandoned:
        print(excel_lock.abandoned_report(holder.abandoned))
    return holder


def print_cleanup(quit_result: str, fields: Mapping[str, str], cleanup: Path) -> None:
    print(quit_line(quit_result if quit_result in QUIT_RESULTS else check_excel_run.UNKNOWN))
    if fields["watchdog"] != "none":
        print(f"excel-watchdog: {fields['watchdog']}")
    print(f"excel-others: {fields['excel-others']} Excel process(es) this run did not start, "
          "left alone")
    print(f"excel-cleanup: {fields['cleanup']} (recorded in {cleanup}; the cleanup step "
          "checks it with --check-cleanup)")


def record(root: Path, folder: Path, timeout: int, enable_timeout: int = 300,
           operator: str | None = None, unattended: bool = False, lock: Path | None = None,
           lock_timeout: int = 1800, macro_timeout: int = 0) -> int:
    cleanup = cleanup_path(folder)
    write_cleanup(cleanup, cleanup_fields("NOT-STARTED", Watch(), check_excel_run.UNKNOWN))
    policy = check_excel_run.working_policy(root)
    workbook = root / WORKBOOK
    built = build_workbook.build(root, check_excel_run.REBUILT_CONFIGURATION, workbook)
    print(f"built {workbook}: commit {built.commit}")
    if not built.clean:
        raise RunError("the checkout has local changes, so the build is not evidence-grade: "
                       "commit or remove them, or use a clean clone")
    prepare(folder, root)
    probe = f"{Path(policy.harness).stem}.LastResult"
    script = powershell_script(workbook, folder.resolve(), (root / FIXTURES).resolve(),
                               entry_points(policy), probe, enable_timeout)
    holder = take_lock(lock, lock_timeout) if lock is not None else None
    print(f"running {', '.join(entry_points(policy))} in Excel ...")
    if not unattended:
        print(ENABLE_HINT)
    host = {"operator": operator or getpass.getuser(), "started": now(),
            "references": "; ".join(built_references()),
            "compile": check_excel_run.COMPILE_ON_DEMAND}
    watch = Watch()

    def started(process_id: int, start: int) -> None:
        if holder is not None:
            excel_lock.note_excel(holder, process_id, start)

    stopped: ExcelStopped | None = None
    leftover = True
    try:
        try:
            # From here until the run ends, a cancelled job or a crash leaves a failed
            # cleanup on record: Excel may start before it can be identified.
            write_cleanup(cleanup, cleanup_fields(check_excel_run.UNKNOWN, Watch(),
                                                  check_excel_run.UNKNOWN))
            code, output = run_excel(script, timeout, macro_timeout, watch, started)
        except ExcelStopped as error:
            code, output, stopped = -1, error.output, error
        host["finished"] = now()
        if output:
            print(output)
        host["outcome"] = stopped.outcome if stopped else OUTCOME_BY_EXIT.get(code,
                                                                              "INCOMPLETE")
        quit_result = excel_quit(output)
        if (host["outcome"] == "UNAVAILABLE" and quit_result == check_excel_run.UNKNOWN
                and watch.owned is None):
            quit_result = "NOT-STARTED"
        fields = cleanup_fields(quit_result, watch, excel_others(output))
        write_cleanup(cleanup, fields)
        leftover = fields["cleanup"] != "PASS"
    finally:
        if holder is not None:
            # Released however the run ended; the record tells the next holder when
            # the Excel instance of this run may still be running.
            excel_lock.release(holder, leftover=leftover)
    host.update(excel_host(output), windows=windows_found())
    # Written however the run ended, so that a run that stopped early is recorded.
    (folder / policy.host).write_text(host_record(host), encoding="utf-8")
    print(f"{policy.host}: outcome={host['outcome']}")
    print_cleanup(quit_result, fields, cleanup)
    if stopped:
        raise stopped
    if code == NOT_ENABLED:
        if unattended:
            raise RunError(UNATTENDED_HINT)
        raise RunError(f"the workbook's macros were not enabled within {enable_timeout} s, so "
                       "nothing ran: run the command again and click Enable Content in Excel")
    if code not in (0, 3):
        raise RunError(f"PowerShell or Excel failed (exit {code}, outcome "
                       f"{host['outcome']}); see the output above")
    evidence = check_excel_run.check(root, built.commit, folder, workbook, require_binding=True)
    report = check_excel_run.report(built.commit, evidence)
    print(report)
    saved = folder.parent / f"{folder.name}-report.txt"
    saved.write_text(with_quit(report, quit_result if quit_result in QUIT_RESULTS
                               else check_excel_run.UNKNOWN) + "\n", encoding="utf-8")
    print(f"report saved to {saved}")
    return 1 if evidence.findings else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--evidence", type=Path, default=None,
                        help=f"the evidence folder (default: {DEFAULT_EVIDENCE.as_posix()})")
    parser.add_argument("--timeout", type=int, default=600,
                        help="seconds to wait for Excel in all (default: 600)")
    parser.add_argument("--enable-timeout", type=int, default=300,
                        help="seconds to wait for Enable Content (default: 300)")
    parser.add_argument("--operator", default=None,
                        help="who runs it, for the host record (default: the Windows user)")
    parser.add_argument("--unattended", action="store_true",
                        help="nobody watches: do not wait for Enable Content; needs --lock")
    parser.add_argument("--lock", type=Path, default=None,
                        help="the machine-wide lock file every Excel job on the machine names")
    parser.add_argument("--lock-timeout", type=int, default=1800,
                        help="seconds to wait for the lock (default: 1800)")
    parser.add_argument("--macro-timeout", type=int, default=0,
                        help="seconds one entry point may run before the watchdog ends "
                             "Excel (default: 0, no limit)")
    parser.add_argument("--check-cleanup", action="store_true",
                        help="only check the cleanup record of the run with --evidence")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    folder = args.evidence if args.evidence is not None else root / DEFAULT_EVIDENCE
    if args.check_cleanup:
        return check_cleanup(folder)
    if args.unattended:
        if args.lock is None:
            parser.error("--unattended needs --lock: one Excel job at a time on the machine")
        args.enable_timeout = min(args.enable_timeout, UNATTENDED_ENABLE_WAIT)
    if args.enable_timeout >= args.timeout:
        parser.error("--enable-timeout must be shorter than --timeout")
    if args.lock_timeout < 0 or args.macro_timeout < 0:
        parser.error("--lock-timeout and --macro-timeout cannot be negative")
    if os.name != "nt":
        print("excel-run: SKIP (needs Windows with Excel; this records no evidence)")
        return 2
    try:
        return record(root, folder, args.timeout, args.enable_timeout, args.operator,
                      args.unattended, args.lock, args.lock_timeout, args.macro_timeout)
    except (RunError, build_workbook.BuildError, check_excel_run.PolicyError, OSError) as error:
        print(f"FAIL: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
