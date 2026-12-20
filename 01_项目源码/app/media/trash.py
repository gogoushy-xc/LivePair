"""把文件移进 Windows 回收站。

删重复副本默认走这里，不再直接 os.remove：
手滑了还能从回收站捞回来，代价是磁盘空间要等清空回收站才释放。
"""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from pathlib import Path

FO_DELETE = 3
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040          # 没有这个就是彻底删除
FOF_NOERRORUI = 0x0400


class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", wintypes.LPCWSTR),
        ("pTo", wintypes.LPCWSTR),
        ("fFlags", ctypes.c_uint16),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


def _short_path(path: str) -> str:
    """SHFileOperationW 不认扩展长度路径前缀，太长就先用 \\?\ 取 8.3 短名再去掉前缀。"""
    if len(path) < 240:
        return path
    ext_path = path if path.startswith("\\\\?\\") else ("\\\\?\\" + path)
    buf = ctypes.create_unicode_buffer(32768)
    if ctypes.windll.kernel32.GetShortPathNameW(ext_path, buf, 32768):
        val = buf.value
        return val[4:] if val.startswith("\\\\?\\") else val
    return path



def _is_network_path(path: str) -> bool:
    """判断路径是否位于 UNC 共享或映射网络盘（Windows GetDriveTypeW == DRIVE_REMOTE）。"""
    if path.startswith("\\\\") or path.startswith("//"):
        return True
    if sys.platform != "win32":
        return False
    drv, _ = os.path.splitdrive(path)
    if not drv:
        return False
    try:
        return ctypes.windll.kernel32.GetDriveTypeW(drv + "\\") == 4
    except Exception:
        return False


def to_recycle_bin(path: str | Path) -> tuple[bool, str]:
    """返回 (成功, 说明)。失败时文件一定还在原处。"""
    p = os.path.abspath(str(Path(path)))
    if not os.path.isfile(p):
        return False, "文件已经不在了"
    if os.environ.get("LPGALLERY_TRASH_MODE") == "unlink":
        # 测试用：不进真实回收站，免得每跑一次测试就塞一堆临时文件
        os.remove(p)
        return True, "测试模式：直接删除"
    if sys.platform != "win32":
        return False, "当前系统不支持 Windows 回收站，未执行删除"

    op = _SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    op.pFrom = _short_path(p) + "\0"     # 双 null 结尾
    op.pTo = None
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.SHFileOperationW.argtypes = [ctypes.POINTER(_SHFILEOPSTRUCTW)]
        shell32.SHFileOperationW.restype = ctypes.c_int
        rc = shell32.SHFileOperationW(ctypes.byref(op))
    except Exception as e:                       # noqa: BLE001
        return False, f"调用回收站失败：{type(e).__name__}: {e}"
    if rc != 0:
        return False, f"回收站拒绝，错误码 0x{rc:X}"
    if op.fAnyOperationsAborted:
        return False, "操作被取消"
    if os.path.exists(p):
        return False, "调用返回成功但文件还在原处"
    if _is_network_path(p):
        return True, "已从网络共享卷删除（若 NAS 已开启回收站可从中恢复，否则为永久删除）"
    return True, "已移入回收站"


def permanent_delete(path: str | Path) -> tuple[bool, str]:
    """彻底删除，不进回收站。只有用户明确选自「永久删除」时才用。"""
    p = str(Path(path))
    try:
        os.remove(p)
    except OSError as e:
        return False, f"删除失败：{e}"
    return True, "已永久删除"
