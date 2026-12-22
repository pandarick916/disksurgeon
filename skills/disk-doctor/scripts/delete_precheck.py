#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""可删性预检 + 占用进程定位（Windows；其他平台退化）。

为什么： 「放心删」里若混着被别的进程占用的文件、或需要管理员权限的目录，
用户一键全选后删不掉 → 「能删 X GB」就打折。2026-12-16 用户规则：
  · 肯定能删的才进「放心删」，一键全选要全删掉；
  · 被占用 / 需要权限的 → 告诉用户先退出哪个进程、并申请管理员许可。

API：
  probe(path)       -> {"ok": bool, "state": ok|busy|denied|missing|other,
                        "locked_by": [[name, pid], ...]}
  probe_file(path)  -> 同上（单文件；不递归）
  who_locks(path)   -> [[进程名, pid], ...]  （Windows Restart Manager；拿不到返回 []）
  is_admin()        -> 当前进程是否管理员
  request_elevate(args) -> 用 UAC（runas）以管理员重跑同一命令

只用标准库（ctypes）。
"""
import ctypes
import os
import sys

IS_WIN = os.name == "nt"

_DELETE = 0x00010000          # DELETE 访问权限：能拿到句柄 = 这个文件/目录现在可删
_SHARE_ALL = 0x7              # 读/写/删 全共享：只测「别人是不是锁死了它」
_OPEN_EXISTING = 3
_BACKUP_SEMANTICS = 0x02000000   # 目录也能用 CreateFile 打开

if IS_WIN:
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateFileW.restype = ctypes.c_void_p
    _k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                 ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                 ctypes.c_void_p]
    _k32.CloseHandle.argtypes = [ctypes.c_void_p]
    _k32.CloseHandle.restype = ctypes.c_int


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32),
                ("dwHighDateTime", ctypes.c_uint32)]


class _RM_UNIQUE_PROCESS(ctypes.Structure):
    _fields_ = [("dwProcessId", ctypes.c_uint32),
                ("ProcessStartTime", _FILETIME)]


class _RM_PROCESS_INFO(ctypes.Structure):
    _fields_ = [("Process", _RM_UNIQUE_PROCESS),
                ("strAppName", ctypes.c_wchar * 256),
                ("strServiceShortName", ctypes.c_wchar * 64),
                ("ApplicationType", ctypes.c_int),
                ("AppStatus", ctypes.c_uint32),
                ("TSSessionId", ctypes.c_uint32),
                ("bRestartable", ctypes.c_int)]


def _open_delete(path):
    """拿一个带 DELETE 权限的句柄（拿到即证明现在可以删）；返回句柄或 None。"""
    h = _k32.CreateFileW(path, _DELETE, _SHARE_ALL, None, _OPEN_EXISTING,
                         _BACKUP_SEMANTICS, None)
    if h in (None, 0xFFFFFFFFFFFFFFFF, -1):
        return None
    return h


def who_locks(path):
    """这个文件现在被哪些进程占着（Windows Restart Manager）。

    拿不到（非 Windows / RM 不支持这种句柄 / 没权限）→ 返回 []，调用方要按
    「未知占用进程」处理，不能当成没人占用。
    """
    if not IS_WIN or not path:
        return []
    try:
        rm = ctypes.WinDLL("rstrtmgr", use_last_error=True)
        rm.RmStartSession.restype = ctypes.c_uint32
        rm.RmStartSession.argtypes = [ctypes.POINTER(ctypes.c_uint32), ctypes.c_uint32,
                                      ctypes.c_wchar_p]
        rm.RmRegisterResources.restype = ctypes.c_uint32
        rm.RmRegisterResources.argtypes = [ctypes.c_uint32, ctypes.c_uint32,
                                           ctypes.POINTER(ctypes.c_wchar_p),
                                           ctypes.c_uint32, ctypes.c_void_p,
                                           ctypes.c_uint32, ctypes.c_void_p]
        rm.RmGetList.restype = ctypes.c_uint32
        rm.RmGetList.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
                                 ctypes.POINTER(ctypes.c_uint32),
                                 ctypes.POINTER(_RM_PROCESS_INFO),
                                 ctypes.POINTER(ctypes.c_uint32)]
        rm.RmEndSession.restype = ctypes.c_uint32
        rm.RmEndSession.argtypes = [ctypes.c_uint32]
    except Exception:
        return []
    session = ctypes.c_uint32(0)
    key = ctypes.create_unicode_buffer(256)
    if rm.RmStartSession(ctypes.byref(session), 0, key) != 0:
        return []
    try:
        files = (ctypes.c_wchar_p * 1)(path)
        if rm.RmRegisterResources(session.value, 1, files, 0, None, 0, None) != 0:
            return []
        needed = ctypes.c_uint32(0)
        nproc = ctypes.c_uint32(0)
        reasons = ctypes.c_uint32(0)
        rc = rm.RmGetList(session.value, ctypes.byref(needed), ctypes.byref(nproc),
                          None, ctypes.byref(reasons))
        if needed.value == 0:
            return []
        arr = (_RM_PROCESS_INFO * needed.value)()
        nproc = ctypes.c_uint32(needed.value)
        rc = rm.RmGetList(session.value, ctypes.byref(needed), ctypes.byref(nproc),
                          arr, ctypes.byref(reasons))
        if rc != 0:
            return []
        out = []
        for i in range(nproc.value):
            name = (arr[i].strAppName or "").strip() or (arr[i].strServiceShortName or "").strip() or "未知进程"
            out.append([name, int(arr[i].Process.dwProcessId)])
        return out
    except Exception:
        return []
    finally:
        try:
            rm.RmEndSession(session.value)
        except Exception:
            pass


def probe_file(path):
    """这个文件现在能不能删（能拿到 DELETE 句柄？被谁占用？）。"""
    if not path or not os.path.exists(path):
        return {"ok": False, "state": "missing", "locked_by": []}
    if not IS_WIN:
        ok = os.access(path, os.W_OK)
        return {"ok": ok, "state": "ok" if ok else "denied", "locked_by": []}
    h = _open_delete(path)
    if h is not None:
        try:
            _k32.CloseHandle(h)
        except Exception:
            pass
        return {"ok": True, "state": "ok", "locked_by": []}
    err = ctypes.get_last_error()
    if err == 32:      # ERROR_SHARING_VIOLATION
        return {"ok": False, "state": "busy", "locked_by": who_locks(path)}
    if err == 5:       # ERROR_ACCESS_DENIED
        return {"ok": False, "state": "denied", "locked_by": []}
    return {"ok": False, "state": "other", "locked_by": []}


def probe(path):
    """通用入口：文件直接测；目录测目录句柄 + 里面所有文件（找占用/无权限）。"""
    if not path or not os.path.exists(path):
        return {"ok": False, "state": "missing", "locked_by": []}
    if not os.path.isdir(path):
        return probe_file(path)
    if not IS_WIN:
        return {"ok": os.access(path, os.W_OK),
                "state": "ok" if os.access(path, os.W_OK) else "denied",
                "locked_by": []}
    sample = []
    busy = 0
    denied = 0
    files = 0
    for dp, dns, fs in os.walk(path):
        dns[:] = [d for d in dns if not os.path.islink(os.path.join(dp, d))]
        for fn in fs:
            p = os.path.join(dp, fn)
            files += 1
            r = probe_file(p)
            if r["ok"]:
                continue
            if r["state"] == "busy":
                busy += 1
                for x in r["locked_by"]:
                    if x not in sample:
                        sample.append(x)
                if len(sample) < 8 and not r["locked_by"]:
                    sample.append(["未知进程(可能被占用)", 0])
            elif r["state"] == "denied":
                denied += 1
            if busy + denied > 200:
                break
        if busy + denied > 200:
            break
    if busy:
        return {"ok": False, "state": "busy", "locked_by": sample}
    if denied:
        return {"ok": False, "state": "denied", "locked_by": []}
    return {"ok": True, "state": "ok", "locked_by": []}


def is_admin():
    if not IS_WIN:
        return os.geteuid() == 0 if hasattr(os, "geteuid") else True
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def request_elevate(argv=None):
    """用 UAC（ShellExecuteW runas）以管理员重跑当前程序。

    返回：True=已经发起（用户会看到 UAC 弹窗）；False=没发起。
    """
    if not IS_WIN:
        return False
    try:
        params = " ".join('"%s"' % a if (" " in a or "\t" in a) else a
                          for a in (argv if argv is not None else sys.argv[1:]))
        rc = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", sys.executable,
            '"%s" %s' % (os.path.abspath(sys.argv[0]), params), None, 1)
        return int(rc) > 32
    except Exception:
        return False


def main():
    ap = __import__("argparse").ArgumentParser()
    ap.add_argument("paths", nargs="+")
    a = ap.parse_args()
    for p in a.paths:
        r = probe(p)
        print("%s\t%s\t%s" % (p, r["state"],
                               ", ".join("%s(%d)" % (n, pid) for n, pid in r["locked_by"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
