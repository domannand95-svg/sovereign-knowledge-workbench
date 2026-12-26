"""Run one child command under limits the operating system enforces.

The parent never waits past the deadline and never keeps more output than allowed.

Windows: the child is created suspended, put in a job object, then resumed, so nothing it
starts can run outside the job. Job memory is a total for the whole tree. Closing the job
kills the tree.
POSIX: a small launcher sets the limits on itself and then becomes the command, in its own
process group. RLIMIT_AS and RLIMIT_CPU apply to each process, not to a total, and a
descendant that starts its own session leaves the group. Use this for code we chose to run
on untrusted input, not as a sandbox for hostile code.
"""
from __future__ import annotations

import math
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

MIB = 1024 * 1024


class WorkerLimitExceeded(RuntimeError):
    """The child was stopped by the parent. ``limit`` is "time", "output" or "storage"."""

    def __init__(self, limit: str):
        super().__init__(f"Worker stopped at its {limit} limit")
        self.limit = limit


@dataclass(frozen=True)
class Limits:
    seconds: float
    memory_bytes: int = 768 * MIB
    stdout_bytes: int = 8 * MIB
    stderr_bytes: int = 64 * 1024
    processes: int = 8  # Windows only; a venv interpreter already uses two


@dataclass(frozen=True)
class Completed:
    returncode: int
    stdout: bytes
    stderr: bytes


_LAUNCHER = (
    "import os,resource as r,sys\n"
    "m,c=int(sys.argv[1]),int(sys.argv[2])\n"
    "r.setrlimit(r.RLIMIT_CORE,(0,0));r.setrlimit(r.RLIMIT_CPU,(c,c+1));r.setrlimit(r.RLIMIT_AS,(m,m))\n"
    "os.execvp(sys.argv[3],sys.argv[3:])\n"
)


class _WindowsJob:
    def __init__(self, limits: Limits):
        import ctypes as c
        from ctypes import wintypes as w

        class Basic(c.Structure):
            _fields_ = [("process_time", c.c_int64), ("job_time", c.c_int64), ("flags", w.DWORD),
                        ("min_set", c.c_size_t), ("max_set", c.c_size_t), ("processes", w.DWORD),
                        ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]

        class Extended(c.Structure):
            _fields_ = [("basic", Basic), ("io", c.c_uint64 * 6), ("process_memory", c.c_size_t),
                        ("job_memory", c.c_size_t), ("peak_process", c.c_size_t), ("peak_job", c.c_size_t)]

        self._c, self._w = c, w
        k = self._k = c.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.argtypes, k.CreateJobObjectW.restype = [w.LPVOID, w.LPCWSTR], w.HANDLE
        k.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD]
        k.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        k.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
        k.CloseHandle.argtypes = [w.HANDLE]
        self._job = k.CreateJobObjectW(None, None)
        if not self._job:
            raise c.WinError(c.get_last_error())
        info = Extended()
        # JOB_TIME | ACTIVE_PROCESS | JOB_MEMORY | DIE_ON_UNHANDLED_EXCEPTION | KILL_ON_JOB_CLOSE
        info.basic.flags = 0x4 | 0x8 | 0x200 | 0x400 | 0x2000
        info.basic.job_time = int(_cpu_seconds(limits) * 10_000_000)
        info.basic.processes = limits.processes
        info.job_memory = limits.memory_bytes
        if not k.SetInformationJobObject(self._job, 9, c.byref(info), c.sizeof(info)):
            error = c.WinError(c.get_last_error())
            self.close()
            raise error

    def adopt(self, process: subprocess.Popen) -> None:
        """Assign the suspended child, then let it run."""
        c = self._c
        if not self._k.AssignProcessToJobObject(self._job, int(process._handle)):
            raise c.WinError(c.get_last_error())
        self._resume(process.pid)

    def _resume(self, pid: int) -> None:
        c, w, k = self._c, self._w, self._k

        class Entry(c.Structure):
            _fields_ = [("size", w.DWORD), ("usage", w.DWORD), ("thread", w.DWORD), ("owner", w.DWORD),
                        ("base", w.LONG), ("delta", w.LONG), ("flags", w.DWORD)]

        k.CreateToolhelp32Snapshot.argtypes, k.CreateToolhelp32Snapshot.restype = [w.DWORD, w.DWORD], w.HANDLE
        k.Thread32First.argtypes = k.Thread32Next.argtypes = [w.HANDLE, c.POINTER(Entry)]
        k.OpenThread.argtypes, k.OpenThread.restype = [w.DWORD, w.BOOL, w.DWORD], w.HANDLE
        k.ResumeThread.argtypes, k.ResumeThread.restype = [w.HANDLE], w.DWORD
        snapshot = k.CreateToolhelp32Snapshot(4, 0)
        if snapshot == w.HANDLE(-1).value:
            raise c.WinError(c.get_last_error())
        resumed = 0
        try:
            entry = Entry(size=c.sizeof(Entry))
            more = k.Thread32First(snapshot, c.byref(entry))
            while more:
                if entry.owner == pid:
                    thread = k.OpenThread(2, False, entry.thread)
                    if not thread:
                        raise c.WinError(c.get_last_error())
                    try:
                        if k.ResumeThread(thread) == 0xFFFFFFFF:
                            raise c.WinError(c.get_last_error())
                        resumed += 1
                    finally:
                        k.CloseHandle(thread)
                more = k.Thread32Next(snapshot, c.byref(entry))
        finally:
            k.CloseHandle(snapshot)
        if not resumed:
            raise OSError("Suspended worker has no thread to resume")

    def kill(self) -> None:
        if self._job:
            self._k.TerminateJobObject(self._job, 1)

    def close(self) -> None:
        if self._job:
            self._k.CloseHandle(self._job)
            self._job = None


def _cpu_seconds(limits: Limits) -> int:
    return max(1, math.ceil(limits.seconds)) * max(1, min(os.cpu_count() or 1, 4))


def run_bounded(command: list[str], limits: Limits, *, stdin: bytes = b"",
                cwd: str | os.PathLike | None = None, env: dict[str, str] | None = None,
                over_storage: Callable[[], bool] | None = None) -> Completed:
    """Run ``command`` to completion or stop it and everything it started.

    ``over_storage`` is polled while the child runs; it stops the child when it returns true.
    A child can write a little more between polls, so callers should also check afterwards.

    Raises WorkerLimitExceeded at the time, output or storage limit. Memory and CPU limits act inside
    the child, so they appear as a nonzero return code.
    """
    if limits.seconds <= 0:
        raise WorkerLimitExceeded("time")
    deadline = time.monotonic() + limits.seconds
    if shutil.which(command[0], path=(env or os.environ).get("PATH")) is None:
        raise FileNotFoundError(command[0])
    job = _WindowsJob(limits) if os.name == "nt" else None
    pipes = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, env=env)
    try:
        if job:
            process = subprocess.Popen(command, creationflags=0x4 | subprocess.CREATE_NO_WINDOW, **pipes)
        else:
            process = subprocess.Popen(
                [sys.executable, "-I", "-S", "-c", _LAUNCHER, str(limits.memory_bytes),
                 str(_cpu_seconds(limits)), *command], start_new_session=True, **pipes)
    except BaseException:
        if job:
            job.close()
        raise

    def kill_tree() -> None:
        if job:
            job.kill()
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process.poll() is None:
            process.kill()

    overflow = threading.Event()
    wake = threading.Condition()
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    finished = {"stdout": False, "stderr": False}

    def read(name: str, stream, cap: int) -> None:
        try:
            while True:
                chunk = stream.read1(64 * 1024)
                if not chunk:
                    break
                room = cap - len(buffers[name])
                buffers[name].extend(chunk[:room])
                if len(chunk) > room:
                    overflow.set()
                    break
        except (OSError, ValueError):
            pass
        finally:
            with wake:
                finished[name] = True
                wake.notify_all()

    def write() -> None:
        try:
            process.stdin.write(stdin)
            process.stdin.close()
        except (OSError, ValueError):
            pass

    threads: list[threading.Thread] = []
    next_check = time.monotonic()
    try:
        if job:
            job.adopt(process)
        threads = [threading.Thread(target=read, args=("stdout", process.stdout, limits.stdout_bytes), daemon=True),
                   threading.Thread(target=read, args=("stderr", process.stderr, limits.stderr_bytes), daemon=True),
                   threading.Thread(target=write, daemon=True)]
        for thread in threads:
            thread.start()
        # Both pipes close when the child and everything holding its output has gone.
        with wake:
            while not (all(finished.values()) or overflow.is_set() or process.poll() is not None):
                left = deadline - time.monotonic()
                if left <= 0:
                    raise WorkerLimitExceeded("time")
                started = time.monotonic()
                if over_storage and started >= next_check:
                    if over_storage():
                        raise WorkerLimitExceeded("storage")
                    # Measuring a large folder must not take over the parent.
                    next_check = time.monotonic() + max(0.2, 4 * (time.monotonic() - started))
                wake.wait(min(left, 0.05))
        if overflow.is_set():
            raise WorkerLimitExceeded("output")
        try:
            returncode = process.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise WorkerLimitExceeded("time") from None
        kill_tree()  # the command is finished; anything it left behind is not allowed to stay
        for thread in threads[:2]:
            thread.join(max(0.0, deadline - time.monotonic()) + 0.5)
        if overflow.is_set():
            raise WorkerLimitExceeded("output")
        if not all(finished.values()):
            raise WorkerLimitExceeded("time")
        return Completed(returncode, bytes(buffers["stdout"]), bytes(buffers["stderr"]))
    finally:
        kill_tree()
        try:
            process.wait(5)
        finally:
            if job:
                job.close()
            for thread in threads:
                thread.join(1)
            for thread, stream in zip(threads or [None] * 3, (process.stdout, process.stderr, process.stdin)):
                if thread is None or not thread.is_alive():
                    try:
                        stream.close()
                    except OSError:
                        pass
