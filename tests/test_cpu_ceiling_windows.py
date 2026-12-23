"""The node's CPU ceiling on Windows: a job object with a hard cap holding the agent's workers.
Runs on a real Windows machine in CI (ci.yml, windows-node); skipped elsewhere. Standard library only."""
import ctypes
import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows job objects")
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def node():
    spec = importlib.util.spec_from_file_location("jarvis_node", ROOT / "fleet" / "jarvis_node.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cpu_seconds(pid: int) -> float:
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    handle = k.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
    times = [wintypes.FILETIME() for _ in range(4)]
    assert k.GetProcessTimes(wintypes.HANDLE(handle), *[ctypes.byref(t) for t in times])
    k.CloseHandle(wintypes.HANDLE(handle))
    return sum((t.dwHighDateTime << 32 | t.dwLowDateTime) / 1e7 for t in times[2:])   # kernel + user


def test_the_job_holds_its_cap_and_its_processes(node, tmp_path):
    from ctypes import wintypes
    job = node.windows_job(10)

    class CpuRate(ctypes.Structure):
        _fields_ = [("ControlFlags", wintypes.DWORD), ("CpuRate", wintypes.DWORD)]

    rate = CpuRate()
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                            ctypes.c_void_p]
    assert k.QueryInformationJobObject(job, 15, ctypes.byref(rate), ctypes.sizeof(rate), None)
    assert rate.CpuRate == 1000 and rate.ControlFlags & 0x5 == 0x5     # 10.00 %, enabled, hard cap

    node._CPU_JOB = job   # as the agent once it is in the job: what it starts stays in it
    pid = None
    try:
        pid = node.start_detached([sys.executable, "-c", "while True: pass"], tmp_path / "spin.log")
        inside = wintypes.BOOL()
        k.OpenProcess.restype = wintypes.HANDLE
        handle = k.OpenProcess(0x1000, False, pid)
        k.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
        assert k.IsProcessInJob(handle, job, ctypes.byref(inside)) and inside.value
        k.CloseHandle(wintypes.HANDLE(handle))
        start = cpu_seconds(pid)
        time.sleep(4)
        used = cpu_seconds(pid) - start
        cores = os.cpu_count() or 1
        # uncapped, a busy loop uses one whole core (4 s); capped, at most 10 % of the machine
        assert used < min(4 * 0.75, 4 * cores * 0.10 * 1.5), f"{used:.2f} s of CPU in 4 s on {cores} cores"
    finally:
        node._CPU_JOB = None
        if pid:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)


def test_the_agent_puts_itself_in_the_job(node, monkeypatch):
    monkeypatch.setenv("JARVIS_CPU_PERCENT", "150")   # asked too much: 90 all the same
    got = node.apply_cpu_ceiling(None)
    assert got["hard"] and got["percent"] == 90 and "Windows job" in got["how"]
    assert node._CPU_JOB is not None
