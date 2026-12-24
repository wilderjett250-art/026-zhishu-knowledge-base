"""Local Everything 1.4 Unicode IPC; no HTTP, shared search window or SDK DLL."""

from __future__ import annotations

import ctypes as ct
import os
import secrets
import struct
import time
from ctypes import wintypes as win
from pathlib import Path


class Unavailable(OSError):
    pass


def decode(data: bytes, maximum: int) -> list[Path]:
    # IPC_LISTW: seven DWORDs followed by packed (flags, name offset, path offset).
    if len(data) < 28:
        raise Unavailable("Everything 返回的列表不完整")
    count = struct.unpack_from("<I", data, 20)[0]
    start = 28 + 12 * count
    if count > maximum or start > len(data):
        raise Unavailable("Everything 返回的记录数异常")

    def field(offset: int) -> str:
        if not start <= offset < len(data) or offset % 2:
            raise Unavailable("Everything 返回的字段位置异常")
        end = offset
        while end + 1 < len(data) and data[end : end + 2] != b"\0\0":
            end += 2
        if end + 1 >= len(data):
            raise Unavailable("Everything 返回的路径不完整")
        return data[offset:end].decode("utf-16-le")

    paths = []
    for i in range(count):
        flags, name_pos, parent_pos = struct.unpack_from("<III", data, 28 + 12 * i)
        if flags & 1:
            continue
        name = field(name_pos)
        if name and Path(name).name == name:
            paths.append(Path(field(parent_pos)) / name)
    return paths


class CopyData(ct.Structure):
    _fields_ = [("tag", ct.c_size_t), ("size", win.DWORD), ("data", ct.c_void_p)]


def _user():
    if os.name != "nt" or ct.sizeof(ct.c_void_p) != 8:
        raise Unavailable("实时文件定位需要 Windows x64")
    u = ct.WinDLL("user32", use_last_error=True)
    u.FindWindowW.argtypes = [win.LPCWSTR, win.LPCWSTR]
    u.FindWindowW.restype = win.HWND
    u.SendMessageTimeoutW.argtypes = [
        win.HWND,
        win.UINT,
        win.WPARAM,
        win.LPARAM,
        win.UINT,
        win.UINT,
        ct.POINTER(ct.c_size_t),
    ]
    return u


def window(name: str) -> int:
    return _user().FindWindowW(f"EVERYTHING_TASKBAR_NOTIFICATION_({name})", None) or 0


def send(hwnd: int, message: int, code: int, value: int = 0) -> int:
    result = ct.c_size_t()
    if not _user().SendMessageTimeoutW(hwnd, message, code, value, 2, 700, ct.byref(result)):
        raise Unavailable("Everything 未响应")
    return result.value


def ready(hwnd: int) -> bool:
    return bool(hwnd and send(hwnd, 0x400, 401))


def query(hwnd: int, text: str, maximum: int) -> list[Path]:
    """Use a per-call, message-only window, bounded wait and single reply cookie."""
    if not ready(hwnd):
        raise Unavailable("Everything 正在准备文件索引")
    if not 1 <= maximum <= 1000 or not text or len(text) > 512:
        raise ValueError("文件检索参数超出限制")
    u = _user()
    u.CreateWindowExW.restype = win.HWND
    u.CreateWindowExW.argtypes = [
        win.DWORD,
        win.LPCWSTR,
        win.LPCWSTR,
        win.DWORD,
        ct.c_int,
        ct.c_int,
        ct.c_int,
        ct.c_int,
        win.HWND,
        win.HMENU,
        win.HINSTANCE,
        ct.c_void_p,
    ]
    u.SetWindowLongPtrW.restype = ct.c_void_p
    u.SetWindowLongPtrW.argtypes = [win.HWND, ct.c_int, ct.c_void_p]
    u.DefWindowProcW.restype = ct.c_ssize_t
    u.DefWindowProcW.argtypes = [win.HWND, win.UINT, win.WPARAM, win.LPARAM]
    u.DestroyWindow.argtypes = [win.HWND]
    u.PeekMessageW.argtypes = [ct.POINTER(win.MSG), win.HWND, win.UINT, win.UINT, win.UINT]
    cookie = secrets.randbelow(0x7FFFFFFE) + 1
    reply = []

    @ct.WINFUNCTYPE(ct.c_ssize_t, win.HWND, win.UINT, win.WPARAM, win.LPARAM)
    def receive(dest, msg, sender, ptr):
        if msg == 0x4A and ptr and not reply:
            packet = CopyData.from_address(ptr)
            if packet.tag == cookie and packet.data and 28 <= packet.size <= 8_388_608:
                reply.append(ct.string_at(packet.data, packet.size))
                return 1
            return 0
        return u.DefWindowProcW(dest, msg, sender, ptr)

    target = u.CreateWindowExW(0, "STATIC", "", 0, 0, 0, 0, 0, -3, None, None, None)
    if not target:
        raise Unavailable("无法创建本地查询通道")
    try:
        if not u.SetWindowLongPtrW(target, -4, receive):
            raise Unavailable("无法接收本地查询结果")
        head = struct.pack("<5I", target & 0xFFFFFFFF, cookie, 4, 0, maximum)
        raw = head + (text + "\0").encode("utf-16-le")
        buf = ct.create_string_buffer(raw)
        packet = CopyData(2, len(raw), ct.addressof(buf))
        if not send(hwnd, 0x4A, target, ct.addressof(packet)):
            raise Unavailable("Everything 拒绝了当前查询")
        msg = win.MSG()
        deadline = time.monotonic() + 1.5
        while not reply:
            u.PeekMessageW(ct.byref(msg), target, 0, 0, 1)
            if time.monotonic() > deadline:
                raise Unavailable("Everything 查询超时")
            if not reply:
                time.sleep(0.005)
        return decode(reply[0], maximum)
    finally:
        u.DestroyWindow(target)
