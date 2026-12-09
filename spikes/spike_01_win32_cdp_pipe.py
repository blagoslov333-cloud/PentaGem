"""THROWAWAY PREFLIGHT SPIKE #1 (NOT PRODUCTION CODE):
Win32 CRT STARTUPINFO.lpReserved2 (FD 3/4) Chrome --remote-debugging-pipe Supervisor
+ Current-User SID DACL Windows Named Pipe + Client Hot-Reload & Zero-TCP Proof.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import time
from pathlib import Path

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

# Explicitly define 64-bit safe prototypes so HANDLE / POINTER arguments never truncate to 32-bit int!
LPVOID = ctypes.c_void_p
HANDLE = ctypes.c_void_p
DWORD = wt.DWORD
BOOL = wt.BOOL
WORD = wt.WORD
LPWSTR = wt.LPWSTR
LPCWSTR = wt.LPCWSTR

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
HANDLE_FLAG_INHERIT = 0x00000001
STARTF_USESHOWWINDOW = 0x00000001
SW_SHOWMINNOACTIVE = 7
CREATE_UNICODE_ENVIRONMENT = 0x00000400

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002

PIPE_ACCESS_DUPLEX = 0x00000003
PIPE_TYPE_BYTE = 0x00000000
PIPE_READMODE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
SDDL_REVISION_1 = 1
TOKEN_QUERY = 0x0008
TokenUser = 1

FOPEN = 0x01
FPIPE = 0x08
FDEV = 0x40


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", DWORD),
        ("lpSecurityDescriptor", LPVOID),
        ("bInheritHandle", BOOL),
    ]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", DWORD),
        ("lpReserved", LPWSTR),
        ("lpDesktop", LPWSTR),
        ("lpTitle", LPWSTR),
        ("dwX", DWORD),
        ("dwY", DWORD),
        ("dwXSize", DWORD),
        ("dwYSize", DWORD),
        ("dwXCountChars", DWORD),
        ("dwYCountChars", DWORD),
        ("dwFillAttribute", DWORD),
        ("dwFlags", DWORD),
        ("wShowWindow", WORD),
        ("cbReserved2", WORD),
        ("lpReserved2", LPVOID),
        ("hStdInput", HANDLE),
        ("hStdOutput", HANDLE),
        ("hStdError", HANDLE),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", HANDLE),
        ("hThread", HANDLE),
        ("dwProcessId", DWORD),
        ("dwThreadId", DWORD),
    ]


class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", LPVOID), ("Attributes", DWORD)]


class TOKEN_USER(ctypes.Structure):
    _fields_ = [("User", SID_AND_ATTRIBUTES)]


kernel32.CreatePipe.argtypes = [ctypes.POINTER(HANDLE), ctypes.POINTER(HANDLE), ctypes.POINTER(SECURITY_ATTRIBUTES), DWORD]
kernel32.CreatePipe.restype = BOOL
kernel32.SetHandleInformation.argtypes = [HANDLE, DWORD, DWORD]
kernel32.SetHandleInformation.restype = BOOL
kernel32.CreateFileW.argtypes = [LPCWSTR, DWORD, DWORD, ctypes.POINTER(SECURITY_ATTRIBUTES), DWORD, DWORD, HANDLE]
kernel32.CreateFileW.restype = HANDLE
kernel32.CreateProcessW.argtypes = [
    LPCWSTR, LPWSTR, LPVOID, LPVOID, BOOL, DWORD, LPVOID, LPCWSTR,
    ctypes.POINTER(STARTUPINFOW), ctypes.POINTER(PROCESS_INFORMATION),
]
kernel32.CreateProcessW.restype = BOOL
kernel32.WriteFile.argtypes = [HANDLE, LPVOID, DWORD, ctypes.POINTER(DWORD), LPVOID]
kernel32.WriteFile.restype = BOOL
kernel32.ReadFile.argtypes = [HANDLE, LPVOID, DWORD, ctypes.POINTER(DWORD), LPVOID]
kernel32.ReadFile.restype = BOOL
kernel32.CloseHandle.argtypes = [HANDLE]
kernel32.CloseHandle.restype = BOOL
kernel32.TerminateProcess.argtypes = [HANDLE, wt.UINT]
kernel32.TerminateProcess.restype = BOOL
kernel32.WaitForSingleObject.argtypes = [HANDLE, DWORD]
kernel32.WaitForSingleObject.restype = DWORD
kernel32.GetCurrentProcess.argtypes = []
kernel32.GetCurrentProcess.restype = HANDLE
kernel32.LocalFree.argtypes = [HANDLE]
kernel32.LocalFree.restype = HANDLE
kernel32.CreateNamedPipeW.argtypes = [
    LPCWSTR, DWORD, DWORD, DWORD, DWORD, DWORD, DWORD, ctypes.POINTER(SECURITY_ATTRIBUTES),
]
kernel32.CreateNamedPipeW.restype = HANDLE
kernel32.ConnectNamedPipe.argtypes = [HANDLE, LPVOID]
kernel32.ConnectNamedPipe.restype = BOOL
kernel32.DisconnectNamedPipe.argtypes = [HANDLE]
kernel32.DisconnectNamedPipe.restype = BOOL
kernel32.WaitNamedPipeW.argtypes = [LPCWSTR, DWORD]
kernel32.WaitNamedPipeW.restype = BOOL

advapi32.OpenProcessToken.argtypes = [HANDLE, DWORD, ctypes.POINTER(HANDLE)]
advapi32.OpenProcessToken.restype = BOOL
advapi32.GetTokenInformation.argtypes = [HANDLE, DWORD, LPVOID, DWORD, ctypes.POINTER(DWORD)]
advapi32.GetTokenInformation.restype = BOOL
advapi32.ConvertSidToStringSidW.argtypes = [LPVOID, ctypes.POINTER(LPWSTR)]
advapi32.ConvertSidToStringSidW.restype = BOOL
advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
    LPCWSTR, DWORD, ctypes.POINTER(LPVOID), ctypes.POINTER(wt.ULONG),
]
advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = BOOL


def get_current_user_sid() -> str:
    tok = HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(tok)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        needed = DWORD(0)
        advapi32.GetTokenInformation(tok, TokenUser, None, 0, ctypes.byref(needed))
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(tok, TokenUser, buf, needed, ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        tu = ctypes.cast(buf, ctypes.POINTER(TOKEN_USER)).contents
        sid_str = LPWSTR()
        if not advapi32.ConvertSidToStringSidW(tu.User.Sid, ctypes.byref(sid_str)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return sid_str.value
        finally:
            kernel32.LocalFree(ctypes.cast(sid_str, HANDLE))
    finally:
        kernel32.CloseHandle(tok)


def find_chrome() -> Path:
    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        root = os.environ.get(env_key, "")
        if root:
            cand = Path(root) / "Google" / "Chrome" / "Application" / "chrome.exe"
            if cand.is_file():
                return cand
    raise FileNotFoundError("chrome.exe not found")


def win32_write_all(h: int, data: bytes) -> None:
    mv = memoryview(data)
    sent = 0
    while sent < len(data):
        chunk = bytes(mv[sent:])
        written = DWORD(0)
        if not kernel32.WriteFile(h, chunk, len(chunk), ctypes.byref(written), None):
            raise ctypes.WinError(ctypes.get_last_error())
        sent += written.value


class CdpPipeSupervisor:
    """Minimal ~120-line Win32 FD 3/4 Chrome Pipe Supervisor with Named Pipe IPC."""

    def __init__(self, profile_dir: Path, pipe_name: str) -> None:
        self.profile_dir = profile_dir
        self.pipe_name = pipe_name
        self.h_to_chrome: int | None = None
        self.h_from_chrome: int | None = None
        self.h_proc: int | None = None
        self.pid: int = 0
        self._responses: dict[int, dict] = {}
        self._cv = threading.Condition()
        self._running = False

    def start_chrome(self) -> int:
        exe = find_chrome()
        sa_inherit = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), None, True)

        # Pipe 1: Parent writes -> Chrome reads on FD 3
        h_fd3_read, h_parent_write = HANDLE(), HANDLE()
        if not kernel32.CreatePipe(ctypes.byref(h_fd3_read), ctypes.byref(h_parent_write), ctypes.byref(sa_inherit), 1024 * 1024):
            raise ctypes.WinError(ctypes.get_last_error())
        kernel32.SetHandleInformation(h_parent_write, HANDLE_FLAG_INHERIT, 0)

        # Pipe 2: Chrome writes on FD 4 -> Parent reads
        h_parent_read, h_fd4_write = HANDLE(), HANDLE()
        if not kernel32.CreatePipe(ctypes.byref(h_parent_read), ctypes.byref(h_fd4_write), ctypes.byref(sa_inherit), 1024 * 1024):
            raise ctypes.WinError(ctypes.get_last_error())
        kernel32.SetHandleInformation(h_parent_read, HANDLE_FLAG_INHERIT, 0)

        # Inheritable NUL handle for FD 0, 1, 2
        h_nul = kernel32.CreateFileW(
            "NUL", GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
            ctypes.byref(sa_inherit), OPEN_EXISTING, 0, None,
        )

        # Build UCRT lpReserved2 buffer for FDs 0..4: int32 count=5, 5x uint8 flags, 5x uint64 HANDLEs
        fd_count = 5
        flags = bytes([FOPEN | FDEV, FOPEN | FDEV, FOPEN | FDEV, FOPEN | FPIPE, FOPEN | FPIPE])
        handles = struct.pack(
            "<5Q",
            h_nul,
            h_nul,
            h_nul,
            h_fd3_read.value,
            h_fd4_write.value,
        )
        crt_blob = struct.pack("<i", fd_count) + flags + handles
        crt_buf = ctypes.create_string_buffer(crt_blob, len(crt_blob))

        si = STARTUPINFOW()
        si.cb = ctypes.sizeof(STARTUPINFOW)
        si.dwFlags = STARTF_USESHOWWINDOW
        si.wShowWindow = SW_SHOWMINNOACTIVE
        si.cbReserved2 = len(crt_blob)
        si.lpReserved2 = ctypes.cast(crt_buf, LPVOID)
        si.hStdInput = h_nul
        si.hStdOutput = h_nul
        si.hStdError = h_nul

        cmd_str = (
            f'"{exe}" --remote-debugging-pipe '
            f'--user-data-dir="{self.profile_dir}" '
            "--no-first-run --no-default-browser-check --about:blank"
        )
        cmd_buf = ctypes.create_unicode_buffer(cmd_str)
        pi = PROCESS_INFORMATION()

        ok = kernel32.CreateProcessW(
            str(exe), cmd_buf, None, None, True, 0, None, None, ctypes.byref(si), ctypes.byref(pi)
        )
        # Always close child-only handles in parent immediately!
        kernel32.CloseHandle(h_fd3_read)
        kernel32.CloseHandle(h_fd4_write)
        kernel32.CloseHandle(h_nul)
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

        kernel32.CloseHandle(pi.hThread)
        self.h_proc = pi.hProcess
        self.pid = pi.dwProcessId
        self.h_to_chrome = h_parent_write.value
        self.h_from_chrome = h_parent_read.value
        self._running = True
        threading.Thread(target=self._reader_loop, daemon=True).start()
        return self.pid

    def _reader_loop(self) -> None:
        acc = bytearray()
        buf = ctypes.create_string_buffer(65536)
        n_read = DWORD(0)
        while self._running and self.h_from_chrome:
            ok = kernel32.ReadFile(self.h_from_chrome, buf, 65536, ctypes.byref(n_read), None)
            if not ok or n_read.value == 0:
                break
            acc.extend(buf.raw[: n_read.value])
            while True:
                idx = acc.find(b"\x00")
                if idx == -1:
                    break
                frame = bytes(acc[:idx])
                del acc[: idx + 1]
                if frame:
                    msg = json.loads(frame.decode("utf-8"))
                    if "id" in msg:
                        with self._cv:
                            self._responses[int(msg["id"])] = msg
                            self._cv.notify_all()

    def send_cdp(self, req: dict, timeout_s: float = 10.0) -> dict:
        req_id = int(req["id"])
        payload = json.dumps(req).encode("utf-8") + b"\x00"
        assert self.h_to_chrome is not None
        win32_write_all(self.h_to_chrome, payload)
        deadline = time.monotonic() + timeout_s
        with self._cv:
            while req_id not in self._responses:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"CDP timeout waiting for id={req_id}")
                self._cv.wait(rem)
            return self._responses.pop(req_id)

    def serve_named_pipe_clients(self, user_sid: str, max_sessions: int = 2) -> None:
        sddl = f"D:(A;;GA;;;{user_sid})"
        sd_ptr = LPVOID()
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, SDDL_REVISION_1, ctypes.byref(sd_ptr), None
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), sd_ptr, False)
            for _ in range(max_sessions):
                h_pipe = kernel32.CreateNamedPipeW(
                    self.pipe_name,
                    PIPE_ACCESS_DUPLEX,
                    PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                    4, 65536, 65536, 0, ctypes.byref(sa),
                )
                if h_pipe == INVALID_HANDLE_VALUE:
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    connected = kernel32.ConnectNamedPipe(h_pipe, None)
                    if not connected and ctypes.get_last_error() != 535:  # ERROR_PIPE_CONNECTED
                        raise ctypes.WinError(ctypes.get_last_error())
                    buf = ctypes.create_string_buffer(65536)
                    acc = bytearray()
                    n_read = DWORD(0)
                    while kernel32.ReadFile(h_pipe, buf, 65536, ctypes.byref(n_read), None) and n_read.value > 0:
                        acc.extend(buf.raw[: n_read.value])
                        while b"\n" in acc:
                            line, _, rest = acc.partition(b"\n")
                            acc = bytearray(rest)
                            if line.strip():
                                resp = self.send_cdp(json.loads(line.decode("utf-8")))
                                win32_write_all(h_pipe, json.dumps(resp).encode("utf-8") + b"\n")
                finally:
                    kernel32.DisconnectNamedPipe(h_pipe)
                    kernel32.CloseHandle(h_pipe)
        finally:
            kernel32.LocalFree(sd_ptr)

    def stop(self) -> None:
        self._running = False
        try:
            self.send_cdp({"id": 9999, "method": "Browser.close"}, timeout_s=3.0)
        except Exception:
            pass
        if self.h_proc:
            if kernel32.WaitForSingleObject(self.h_proc, 3000) != 0:
                kernel32.TerminateProcess(self.h_proc, 0)
            kernel32.CloseHandle(self.h_proc)
        for h in (self.h_to_chrome, self.h_from_chrome):
            if h:
                kernel32.CloseHandle(h)


def named_pipe_rpc(pipe_name: str, req: dict) -> dict:
    deadline = time.monotonic() + 5.0
    while True:
        h = kernel32.CreateFileW(pipe_name, GENERIC_READ | GENERIC_WRITE, 0, None, OPEN_EXISTING, 0, None)
        if h != INVALID_HANDLE_VALUE:
            break
        err = ctypes.get_last_error()
        if err in (2, 231) and time.monotonic() < deadline:  # FILE_NOT_FOUND or PIPE_BUSY while cycling
            kernel32.WaitNamedPipeW(pipe_name, 200)
            time.sleep(0.03)
            continue
        raise ctypes.WinError(err)
    try:
        win32_write_all(h, json.dumps(req).encode("utf-8") + b"\n")
        acc = bytearray()
        buf = ctypes.create_string_buffer(65536)
        n_read = DWORD(0)
        while b"\n" not in acc:
            if not kernel32.ReadFile(h, buf, 65536, ctypes.byref(n_read), None) or n_read.value == 0:
                break
            acc.extend(buf.raw[: n_read.value])
        return json.loads(acc.split(b"\n", 1)[0].decode("utf-8"))
    finally:
        kernel32.CloseHandle(h)


def main() -> None:
    tmp_profile = Path(tempfile.mkdtemp(prefix="pentagem_spike01_"))
    pipe_name = rf"\\.\pipe\pentagem_cdp_spike_{os.getpid()}"
    sup = CdpPipeSupervisor(tmp_profile, pipe_name)
    try:
        user_sid = get_current_user_sid()
        pid = sup.start_chrome()
        srv_thread = threading.Thread(target=sup.serve_named_pipe_clients, args=(user_sid, 3), daemon=True)
        srv_thread.start()
        time.sleep(0.4)

        # Client Session #1 (simulating pentagemd before hot-reload): getVersion + open background tab
        v_resp = named_pipe_rpc(pipe_name, {"id": 1, "method": "Browser.getVersion"})
        t_resp = named_pipe_rpc(
            pipe_name,
            {"id": 2, "method": "Target.createTarget", "params": {"url": "about:blank#pentagem-survives", "background": True}},
        )
        target_id = t_resp["result"]["targetId"]

        # Verify 0 listening TCP ports owned by Chrome PID!
        netstat = subprocess.run(["netstat", "-ano"], capture_output=True, text=True, check=True).stdout
        listening_lines = [
            ln.strip() for ln in netstat.splitlines()
            if "LISTENING" in ln and ln.strip().endswith(f" {pid}")
        ]

        # Client Session #1 has already closed its Named Pipe handle! Now reconnect as Client Session #2 (hot-reload!)
        time.sleep(0.2)
        targets_after_reload = named_pipe_rpc(pipe_name, {"id": 3, "method": "Target.getTargets"})
        surviving_ids = {t["targetId"] for t in targets_after_reload["result"]["targetInfos"]}
        tab_survived = target_id in surviving_ids

        report = {
            "spike": "01_win32_cdp_pipe_and_hot_reload",
            "status": "PASS" if (tab_survived and len(listening_lines) == 0) else "FAIL",
            "user_sid_dacl": f"D:(A;;GA;;;{user_sid})",
            "chrome_pid": pid,
            "browser_product": v_resp["result"]["product"],
            "protocol_version": v_resp["result"]["protocolVersion"],
            "created_background_target_id": target_id,
            "survived_daemon_hot_reload": tab_survived,
            "chrome_listening_tcp_ports": listening_lines,
        }
        print(json.dumps(report, indent=2))
        assert report["status"] == "PASS", report
    finally:
        sup.stop()
        time.sleep(0.5)
        shutil.rmtree(tmp_profile, ignore_errors=True)


if __name__ == "__main__":
    main()
