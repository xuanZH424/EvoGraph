import ctypes
import json
import os
from pathlib import Path
import platform
import signal
import subprocess
import sys
import time


def pidfd_syscall(number, *arguments):
    if platform.machine() not in {"x86_64", "aarch64"}:
        raise RuntimeError("system Python lacks pidfd wrappers on this architecture")
    library = ctypes.CDLL(None, use_errno=True)
    library.syscall.restype = ctypes.c_long
    result = library.syscall(ctypes.c_long(number), *arguments)
    if result < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return result


def open_pidfd(pid):
    if hasattr(os, "pidfd_open"):
        return os.pidfd_open(pid)
    return pidfd_syscall(434, ctypes.c_int(pid), ctypes.c_uint(0))


def signal_pidfd(descriptor, sig):
    if hasattr(signal, "pidfd_send_signal"):
        signal.pidfd_send_signal(descriptor, sig)
    else:
        pidfd_syscall(
            424,
            ctypes.c_int(descriptor),
            ctypes.c_int(sig),
            ctypes.c_void_p(),
            ctypes.c_uint(0),
        )


def process_info(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return {"state": fields[0], "parent": int(fields[1]), "started": fields[19]}
    except (FileNotFoundError, ProcessLookupError):
        return None


def children(pid):
    return [
        int(value)
        for value in Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
    ]


def descendants(pid):
    processes = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            info = process_info(int(entry.name))
            if info is not None:
                processes[int(entry.name)] = info
    result, pending = {}, [pid]
    while pending:
        parent = pending.pop()
        for candidate, info in processes.items():
            if info["parent"] == parent and candidate not in result:
                result[candidate] = info["started"]
                pending.append(candidate)
    return result


def send(pid, started, sig):
    try:
        descriptor = open_pidfd(pid)
    except ProcessLookupError:
        return
    try:
        observed = process_info(pid)
        if observed is not None and observed["started"] == started:
            try:
                signal_pidfd(descriptor, sig)
            except ProcessLookupError:
                pass
    finally:
        os.close(descriptor)


def save(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value))
    temporary.replace(path)


def supervise(parameters):
    if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "could not enable verifier subreaper")
    probe = open_pidfd(os.getpid())
    os.close(probe)
    root = Path(parameters["root"])
    root.mkdir(mode=0o700)
    state_path = root / "state.json"
    stopping = False
    release = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    def finish(_signum, _frame):
        nonlocal release
        release = True

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGUSR1):
        signal.signal(sig, stop)
    signal.signal(signal.SIGUSR2, finish)
    pid = os.getpid()
    state = {
        "scope_id": parameters["scope_id"],
        "pid": pid,
        "started": process_info(pid)["started"],
        "status": "running",
        "return_code": None,
    }
    save(state_path, state)
    environment = dict(os.environ)
    environment["PATH"] = environment.pop("EVOGRAPH_VERIFIER_PATH", environment["PATH"])
    child = subprocess.Popen(
        ["bash", "-c", parameters["command"]],
        start_new_session=True,
        env=environment,
    )
    primary_done = False
    while True:
        while True:
            try:
                reaped, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if not reaped:
                break
            if reaped == child.pid:
                state["return_code"] = (
                    os.WEXITSTATUS(status)
                    if os.WIFEXITED(status)
                    else -os.WTERMSIG(status)
                )
                child.returncode = state["return_code"]
                primary_done = True
                stopping = True
        if stopping:
            owned = descendants(pid)
            for target, started in owned.items():
                send(target, started, signal.SIGSTOP)
            for target, started in owned.items():
                send(target, started, signal.SIGKILL)
            if primary_done and not children(pid):
                if state["status"] != "quiescent":
                    state["status"] = "quiescent"
                    save(state_path, state)
                if release:
                    code = state["return_code"]
                    if code is None:
                        raise RuntimeError(
                            "quiescent supervisor lacks a child exit status"
                        )
                    return code if code >= 0 else 128 - code
        time.sleep(0.02)


def observe(parameters):
    root = Path(parameters["root"])
    state_path = root / "state.json"
    if not state_path.exists():
        return {"status": "starting"}
    state = json.loads(state_path.read_text())
    if state["scope_id"] != parameters["scope_id"]:
        raise ValueError("verifier execution identity differs")
    pid = state["pid"]
    info = process_info(pid)
    if info is None or info["started"] != state["started"] or info["state"] == "Z":
        raise ValueError("verifier supervisor exited before independent confirmation")
    argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    invocation = json.loads(argv[-2])
    if (
        invocation.get("action") != "run"
        or invocation.get("scope_id") != parameters["scope_id"]
    ):
        raise ValueError("recorded process is not this verifier supervisor")
    if parameters.get("stop"):
        send(pid, state["started"], signal.SIGUSR1)
    if state["status"] != "quiescent":
        return {"status": "running"}
    if children(pid):
        raise ValueError("verifier supervisor still owns kernel child processes")
    send(pid, state["started"], signal.SIGUSR2)
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        info = process_info(pid)
        if info is None or info["started"] != state["started"] or info["state"] == "Z":
            return {
                "status": "confirmed",
                "scope_id": parameters["scope_id"],
                "supervisor_pid": pid,
                "return_code": state["return_code"],
                "confirmation": "live_subreaper_empty_kernel_children_then_exit",
            }
        time.sleep(0.02)
    raise TimeoutError(
        "verifier supervisor did not exit after empty-child confirmation"
    )


if __name__ == "__main__":
    request = json.loads(sys.argv[1])
    if request["action"] == "run":
        raise SystemExit(supervise(request))
    print(json.dumps(observe(request)))
