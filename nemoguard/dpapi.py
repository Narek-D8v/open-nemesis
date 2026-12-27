"""DPAPI: шифрование секретов под текущую учётную запись Windows.

Пароль и ключ подписи локальных команд не лежат в конфиге открытым
текстом. Файл, скопированный на другой компьютер или под другой
учётной записью, не расшифруется.

Ограничение честное: любой процесс под этой же учётной записью может
вызвать CryptUnprotectData. Это защита от копирования файла, а не от
кода, запущенного от имени самого пользователя.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

_IS_WINDOWS = sys.platform == "win32"
CRYPTPROTECT_UI_FORBIDDEN = 0x01


class DpapiError(RuntimeError):
    """Не удалось зашифровать или расшифровать данные."""


class _Blob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _make_blob(data: bytes) -> tuple[_Blob, ctypes.Array]:
    buf = ctypes.create_string_buffer(data, len(data))
    blob = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    return blob, buf


def _crypt32() -> ctypes.WinDLL:
    if not _IS_WINDOWS:
        raise DpapiError("DPAPI доступен только в Windows.")
    api = ctypes.WinDLL("crypt32", use_last_error=True)
    api.CryptProtectData.argtypes = [
        ctypes.POINTER(_Blob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_Blob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_Blob),
    ]
    api.CryptProtectData.restype = wintypes.BOOL
    api.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_Blob),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_Blob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_Blob),
    ]
    api.CryptUnprotectData.restype = wintypes.BOOL
    return api


def _kernel32() -> ctypes.WinDLL:
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.LocalFree.argtypes = [ctypes.c_void_p]
    api.LocalFree.restype = ctypes.c_void_p
    return api


def protect(data: bytes, entropy: bytes = b"") -> bytes:
    """Шифрует ``data`` под текущего пользователя Windows."""
    api = _crypt32()
    _blob_in, _buf_in = _make_blob(data)
    _blob_ent, _buf_ent = _make_blob(entropy or b"")
    blob_out = _Blob()
    ok = api.CryptProtectData(
        ctypes.byref(_blob_in),
        None,
        ctypes.byref(_blob_ent) if entropy else None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        raise DpapiError(f"CryptProtectData: код {ctypes.get_last_error()}")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        _kernel32().LocalFree(blob_out.pbData)


def unprotect(blob: bytes, entropy: bytes = b"") -> bytes:
    """Расшифровывает данные, зашифрованные :func:`protect`."""
    api = _crypt32()
    _blob_in, _buf_in = _make_blob(blob)
    _blob_ent, _buf_ent = _make_blob(entropy or b"")
    blob_out = _Blob()
    ok = api.CryptUnprotectData(
        ctypes.byref(_blob_in),
        None,
        ctypes.byref(_blob_ent) if entropy else None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        raise DpapiError(f"CryptUnprotectData: код {ctypes.get_last_error()}")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        _kernel32().LocalFree(blob_out.pbData)


__all__ = ["DpapiError", "protect", "unprotect"]
