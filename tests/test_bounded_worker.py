"""The limits are checked with real child processes, including ones the child starts itself."""
import os
import sys
import time

import pytest

from sovereign_workbench.bounded_worker import MIB, Limits, WorkerLimitExceeded, run_bounded


def child(code, *args, **limits):
    limits.setdefault("seconds", 20)
    return run_bounded([sys.executable, "-I", "-c", code, *args], Limits(**limits))


def test_output_input_and_exit_code_are_returned():
    result = run_bounded([sys.executable, "-I", "-c",
                          "import sys; d=sys.stdin.buffer.read(); sys.stdout.buffer.write(d[::-1]);"
                          "sys.stderr.write('note'); sys.exit(7)"], Limits(seconds=20), stdin=b"abc" * 100_000)
    assert (result.returncode, result.stdout, result.stderr) == (7, b"cba" * 100_000, b"note")


def test_child_that_ignores_its_input_still_completes():
    result = run_bounded([sys.executable, "-I", "-c", "print('done')"], Limits(seconds=20), stdin=b"x" * MIB)
    assert result.stdout.strip() == b"done"


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_output_limit_is_exact_and_stops_an_endless_writer(stream):
    write = f"import sys; w=sys.{stream}.buffer.write; w(b'x'*int(sys.argv[1]))"
    assert len(getattr(child(write, "4096", **{f"{stream}_bytes": 4096}), stream)) == 4096
    with pytest.raises(WorkerLimitExceeded) as stopped:
        child(write, "4097", **{f"{stream}_bytes": 4096})
    assert stopped.value.limit == "output"
    started = time.monotonic()
    with pytest.raises(WorkerLimitExceeded) as stopped:
        child(f"import sys\nwhile True: sys.{stream}.buffer.write(b'x'*65536)", **{f"{stream}_bytes": MIB})
    assert stopped.value.limit == "output" and time.monotonic() - started < 10


def _gone(pid):
    if os.name == "nt":
        import ctypes
        k = ctypes.WinDLL("kernel32")
        k.OpenProcess.restype = ctypes.c_void_p
        handle = k.OpenProcess(0x1000, False, pid)
        if not handle:
            return True
        code = ctypes.c_ulong()
        k.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
        k.CloseHandle(ctypes.c_void_p(handle))
        return code.value != 259
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] == "Z"
    except FileNotFoundError:
        return True


GRANDCHILD = ("import os,subprocess,sys,time\n"
              "p=subprocess.Popen([sys.executable,'-I','-c','import os,sys,time;"
              "open(sys.argv[1],\"w\").write(str(os.getpid()));time.sleep(60)',sys.argv[1]])\n"
              "while not (os.path.exists(sys.argv[1]) and open(sys.argv[1]).read()): time.sleep(.01)\n")


@pytest.mark.parametrize("ending", ["time.sleep(60)", "sys.exit(0)"], ids=["deadline", "left behind"])
def test_everything_the_child_started_is_stopped(tmp_path, ending):
    marker = tmp_path / "pid"
    started = time.monotonic()
    if "sleep" in ending:
        with pytest.raises(WorkerLimitExceeded) as stopped:
            child(GRANDCHILD + ending, str(marker), seconds=3)
        assert stopped.value.limit == "time"
    else:
        assert child(GRANDCHILD + ending, str(marker)).returncode == 0
    assert time.monotonic() - started < 15
    pid = int(marker.read_text())
    limit = time.monotonic() + 5
    while not _gone(pid) and time.monotonic() < limit:
        time.sleep(0.02)
    assert _gone(pid)


def test_memory_limit_refuses_the_allocation_inside_the_child():
    code = ("import sys\ntry: b=bytearray(int(sys.argv[1]))\nexcept MemoryError: sys.exit(3)\n")
    assert child(code, str(32 * MIB), memory_bytes=256 * MIB).returncode == 0
    assert child(code, str(400 * MIB), memory_bytes=256 * MIB).returncode == 3


def test_expired_budget_and_missing_command_never_start():
    with pytest.raises(WorkerLimitExceeded):
        run_bounded([sys.executable], Limits(seconds=0))
    with pytest.raises(FileNotFoundError):
        run_bounded(["definitely-not-a-command-19"], Limits(seconds=1))


@pytest.mark.parametrize("fills", [True, False])
def test_storage_check_stops_a_running_child(tmp_path, fills):
    target = tmp_path / "fill"
    code = f"import time\nopen({str(target)!r},'wb').write(b'x'*{1000 if fills else 10}); time.sleep({60 if fills else 0.5})"
    over = lambda: target.exists() and target.stat().st_size > 100
    command = [sys.executable, "-I", "-c", code]
    if not fills:
        assert run_bounded(command, Limits(seconds=30), over_storage=over).returncode == 0
        return
    started = time.monotonic()
    with pytest.raises(WorkerLimitExceeded) as caught:
        run_bounded(command, Limits(seconds=30), over_storage=over)
    assert caught.value.limit == "storage" and time.monotonic() - started < 15
