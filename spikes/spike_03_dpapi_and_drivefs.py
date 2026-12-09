"""THROWAWAY PREFLIGHT SPIKE #3 (NOT PRODUCTION CODE):
Windows DPAPI (crypt32.dll CryptProtectData / CryptUnprotectData) secret sealing
+ Google DriveFS G:\\My Drive virtual stream inspection + Local NVMe Second Brain Latency Benchmark.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import time
from pathlib import Path

crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

CRYPTPROTECT_UI_FORBIDDEN = 0x1


class DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wt.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


crypt32.CryptProtectData.argtypes = [
    ctypes.POINTER(DATA_BLOB),
    wt.LPCWSTR,
    ctypes.POINTER(DATA_BLOB),
    ctypes.c_void_p,
    ctypes.c_void_p,
    wt.DWORD,
    ctypes.POINTER(DATA_BLOB),
]
crypt32.CryptProtectData.restype = wt.BOOL

crypt32.CryptUnprotectData.argtypes = [
    ctypes.POINTER(DATA_BLOB),
    ctypes.POINTER(wt.LPWSTR),
    ctypes.POINTER(DATA_BLOB),
    ctypes.c_void_p,
    ctypes.c_void_p,
    wt.DWORD,
    ctypes.POINTER(DATA_BLOB),
]
crypt32.CryptUnprotectData.restype = wt.BOOL
kernel32.LocalFree.argtypes = [ctypes.c_void_p]
kernel32.LocalFree.restype = ctypes.c_void_p
kernel32.GetVolumeInformationW.argtypes = [
    wt.LPCWSTR, wt.LPWSTR, wt.DWORD, ctypes.POINTER(wt.DWORD),
    ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD), wt.LPWSTR, wt.DWORD,
]
kernel32.GetVolumeInformationW.restype = wt.BOOL


def _make_blob(data: bytes) -> tuple[DATA_BLOB, ctypes.Array]:
    buf = ctypes.create_string_buffer(data, len(data))
    blob = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    return blob, buf


def dpapi_seal(plaintext: bytes, entropy: bytes = b"pentagem-v2.3-context") -> bytes:
    in_blob, _in_buf = _make_blob(plaintext)
    ent_blob, _ent_buf = _make_blob(entropy)
    out_blob = DATA_BLOB()
    if not crypt32.CryptProtectData(
        ctypes.byref(in_blob), "PentaGemDPAPI", ctypes.byref(ent_blob), None, None,
        CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def dpapi_unseal(ciphertext: bytes, entropy: bytes = b"pentagem-v2.3-context") -> bytes:
    in_blob, _in_buf = _make_blob(ciphertext)
    ent_blob, _ent_buf = _make_blob(entropy)
    out_blob = DATA_BLOB()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(in_blob), None, ctypes.byref(ent_blob), None, None,
        CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def inspect_drivefs_volume(root: str = "G:\\") -> dict:
    vol_name = ctypes.create_unicode_buffer(261)
    fs_name = ctypes.create_unicode_buffer(261)
    serial = wt.DWORD(0)
    max_comp = wt.DWORD(0)
    flags = wt.DWORD(0)
    ok = kernel32.GetVolumeInformationW(
        root, vol_name, 260, ctypes.byref(serial), ctypes.byref(max_comp), ctypes.byref(flags), fs_name, 260
    )
    if not ok:
        return {"mounted": False}
    return {
        "mounted": True,
        "volume_label": vol_name.value,
        "filesystem": fs_name.value,
        "my_drive_exists": Path("G:/My Drive").is_dir(),
    }


def benchmark_nvme_second_brain(vault_dir: Path) -> dict:
    t0 = time.perf_counter()
    if not vault_dir.is_dir():
        return {"exists": False}
    md_files = [
        p for p in vault_dir.rglob("*.md")
        if ".obsidian" not in p.parts
    ]
    sample_bytes = sum(p.stat().st_size for p in md_files[:200])
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "exists": True,
        "markdown_note_count": len(md_files),
        "sample_200_stat_bytes": sample_bytes,
        "scan_elapsed_ms": elapsed_ms,
        "meets_100ms_slo": elapsed_ms < 100.0,
    }


def main() -> None:
    sample_payload = json.dumps(
        {"hook_hmac_key": "deadbeef" * 8, "scope": "drive.file drive.appdata"}
    ).encode("utf-8")
    sealed = dpapi_seal(sample_payload)
    assert b"deadbeef" not in sealed, "Plaintext leaked into DPAPI ciphertext!"
    unsealed = dpapi_unseal(sealed)
    assert unsealed == sample_payload, "DPAPI roundtrip mismatch!"

    wrong_entropy_blocked = False
    try:
        dpapi_unseal(sealed, entropy=b"wrong-context")
    except OSError:
        wrong_entropy_blocked = True

    drive_info = inspect_drivefs_volume("G:\\")
    sb_bench = benchmark_nvme_second_brain(Path(r"C:\Users\blagoslov333\F\second-brain"))

    report = {
        "spike": "03_dpapi_drivefs_and_nvme_second_brain",
        "status": "PASS" if (wrong_entropy_blocked and drive_info.get("mounted")) else "FAIL",
        "dpapi_roundtrip_ok": unsealed == sample_payload,
        "dpapi_ciphertext_bytes": len(sealed),
        "dpapi_wrong_entropy_rejected": wrong_entropy_blocked,
        "drivefs_g_volume": drive_info,
        "nvme_second_brain_benchmark": sb_bench,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    assert report["status"] == "PASS", report


if __name__ == "__main__":
    main()
