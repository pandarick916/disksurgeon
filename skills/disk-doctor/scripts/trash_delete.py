#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""把文件/目录移到回收站（不是永久删除）。

为什么不用 PowerShell 的 Add-Type：那个环境禁了运行时编译 .NET 代码。
为什么不用 send2trash：多一个依赖，而且它的 Windows 实现也是绕到 SHFileOperation。
最底层的办法就是直接调 shell32 的 SHFileOperationW，带 FOF_ALLOWUNDO 就是进回收站。

安全边界：
  · 只调 FO_DELETE + FOF_ALLOWUNDO，**没有** FOF_NOCONFIRMATION 之外的激进标志
  · 路径必须存在才动手；不存在直接跳过并记账
  · 一次一个路径（不拼接、不用通配符），路径错误最坏是「这个路径没找到」
  · 动手前先过 `path_guard.check()`：盘根 / 系统目录本身 / 家目录 / 链接一律拒绝，
    并告诉用户下一步怎么办（2026-12-11 审计补，和 move_with_junction.ps1 用同一套规则）

用法：
    python trash_delete.py "F:\path\to\dir"
    python trash_delete.py --list paths.txt
    python trash_delete.py --dry "F:\path"
"""

# --- 控制台编码兜底（管道/重定向时 Windows 默认 GBK：中文会乱码、符号会崩）---
import sys as _sys
for _stream in (_sys.stdout, _sys.stderr):
    try:
        if _stream is not None and not _stream.isatty():
            _stream.reconfigure(encoding="utf-8", errors="replace")
        elif _stream is not None:
            _stream.reconfigure(errors="replace")
    except Exception:
        pass
import argparse
import ctypes
import ctypes.wintypes as wt
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import path_guard
import delete_precheck

FO_DELETE = 3
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040          # ← 这一位决定「进回收站」还是「永久删」
FOF_NOERRORUI = 0x0400


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wt.HWND),
        ("wFunc", wt.UINT),
        ("pFrom", wt.LPCWSTR),
        ("pTo", wt.LPCWSTR),
        ("fFlags", ctypes.c_uint16),
        ("fAnyOperationsAborted", wt.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", wt.LPCWSTR),
    ]


_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
_shell32.SHFileOperationW.argtypes = [ctypes.POINTER(SHFILEOPSTRUCTW)]
_shell32.SHFileOperationW.restype = ctypes.c_int


def _fail_why(path):
    """删不掉时给一句人话：被谁占着 / 要提权 / 该关什么。"""
    try:
        r = delete_precheck.probe(path)
    except Exception:
        return "删不掉（原因没查出来）"
    if r["state"] == "busy":
        names = r.get("locked_by") or []
        if names:
            who = "、".join("%s(%d)" % (n, pid) for n, pid in names[:6])
            return "被占用：先退出 %s 再重试" % who
        base = os.path.basename(path.rstrip("\\"))
        return ("被占用（系统没告诉我是哪个进程）。可以在任务管理器 → 性能 → 打开资源监视器 → "
                "CPU → 关联的句柄，搜索「%s」看谁占着，退出它再重试" % base)
    if r["state"] == "denied":
        return "没有权限：需要管理员。加 --elevate 跑一次（会弹 UAC 让你确认）"
    return "删不掉（路径还在；可能被占用或权限不足）"


def to_recycle_bin(path, dry=False):
    """把一个路径移到回收站。返回 (状态, 说明)。

    状态：ok（真删了或 dry-run）/ refused（闸门挡住）/ missing（本来就没有）/ failed。
    """
    allowed, why = path_guard.check(path, "删除")
    if not allowed:
        return "refused", why
    if not os.path.exists(path):
        return "missing", "路径不存在"
    if dry:
        return "ok", "dry-run，没动"

    # pFrom 必须是双 null 结尾的宽字符串
    src = os.path.abspath(path) + "\0\0"
    op = SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    op.pFrom = src
    op.pTo = None
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI

    rc = _shell32.SHFileOperationW(ctypes.byref(op))
    if rc != 0:
        return "failed", "SHFileOperation 返回 %d；%s" % (rc, _fail_why(path))
    if op.fAnyOperationsAborted:
        return "failed", "操作被中止；" + _fail_why(path)
    if os.path.exists(path):
        return "failed", _fail_why(path)
    return "ok", "已进回收站"


def to_recycle_many(paths, dry=False):
    """一次把多个路径移到回收站。

    为什么需要批量：逐个调用时每次都要走一遍 shell 的删除流程，
    实测 396 个目录逐个删会跑到超时。SHFileOperation 本身支持多路径
    （pFrom 里用 \\0 分隔，末尾双 \\0），一次能吃掉几百个。

    返回 (成功数, 失败列表[(path, why)])。失败的要单独再试，因为批里一个失败不会影响别人。
    被闸门拒绝的路径不会进 shell，直接记在失败列表里。
    """
    allowed, refused = [], []
    for p in paths:
        okp, why = path_guard.check(p, "删除")
        (allowed if okp else refused).append(p if okp else (p, why))

    exist = [p for p in allowed if os.path.exists(p)]
    missing = [(p, "路径不存在") for p in allowed if not os.path.exists(p)] + refused
    if dry or not exist:
        return (0 if dry else len(exist)), missing

    src = "\0".join(os.path.abspath(p) for p in exist) + "\0\0"
    op = SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    op.pFrom = src
    op.pTo = None
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI

    rc = _shell32.SHFileOperationW(ctypes.byref(op))
    if rc != 0:
        return 0, missing + [(p, "SHFileOperation 返回 %d" % rc) for p in exist]

    # 批量调用只有一个总返回码，所以要自己复查哪些真没删掉
    failed = list(missing)
    ok = 0
    for p in exist:
        if os.path.exists(p):
            failed.append((p, "调用成功但路径还在（多半被占用）"))
        else:
            ok += 1
    return ok, failed


def _size_of(path):
    """这个路径名下有多少字节（文件大小 / 目录内所有文件之和）。"""
    try:
        if os.path.isfile(path):
            return os.path.getsize(path)
    except OSError:
        return 0
    if os.path.isdir(path):
        total = 0
        for dp, dn, fs in os.walk(path):
            for fn in fs:
                try:
                    total += os.path.getsize(os.path.join(dp, fn))
                except OSError:
                    pass
        return total
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="*")
    ap.add_argument("--list", default="", help="从文本文件读路径，一行一个")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--elevate", action="store_true",
                    help="需要管理员时：弹 UAC 申请权限后以管理员重跑")
    args = ap.parse_args()

    if args.elevate and not delete_precheck.is_admin():
        argv = [a for a in sys.argv[1:] if a != "--elevate"]
        if delete_precheck.request_elevate(argv):
            print("已弹出 UAC 权限窗口：请点「是」；以管理员身份的新窗口会继续执行。")
            return 0
        print("没能弹出 UAC（可能被拒绝）。请右键管理员身份打开终端再跑这条命令。")
        return 1

    todo = list(args.paths)
    if args.list:
        with open(args.list, encoding="utf-8") as f:
            todo += [l.strip() for l in f if l.strip()]

    if not todo:
        print("没有要删的路径")
        return 2

    # 删前：每项多大 + 涉及哪些盘的可用空间（删后回填，验证「腾出这么多」）
    sizes = {}
    drives = []
    for p in todo:
        # 被路径闸门拒绝的（盘根/C:\Windows 等）不要先遍历算大小 —— 会把整棵树走一遍（测试超时）
        if not path_guard.check(p, "删除")[0]:
            sizes[p] = 0
            continue
        sizes[p] = _size_of(p)
        dv = os.path.splitdrive(os.path.abspath(p))[0]
        if dv and dv.upper() not in drives:
            drives.append(dv.upper())
    free_before = {}
    for dv in drives:
        try:
            free_before[dv] = shutil.disk_usage(dv + "\\").free
        except Exception:
            pass

    ok = bad = refused = 0
    nominal_ok = 0
    for p in todo:
        state, why = to_recycle_bin(p, args.dry)
        if state == "ok":
            ok += 1
            nominal_ok += sizes.get(p, 0)
            print("  [OK]   " + p + "   " + why)
        elif state == "refused":
            refused += 1
            print("  [拒绝] " + p + "   " + why)
        elif state == "missing":
            bad += 1
            print("  [跳过] " + p + "   " + why)
        else:
            bad += 1
            print("  [FAIL] " + p + "   " + why)
    print("\n成功 %d / 失败 %d / 拒绝 %d" % (ok, bad, refused))
    print("名义释放：%.1f MB（%d 字节，只算成功的）" % (nominal_ok / 1048576.0, nominal_ok))
    # 删后核对：成功的项确认路径已不存在；再量一次各盘可用空间
    still = [] if args.dry else [p for p in todo if os.path.exists(p)]
    if still:
        print("⚠ 仍有 %d 个路径还在（多半被占用/权限不足）：" % len(still))
        for p in still[:5]:
            print("    " + p)
    if not args.dry:
        for dv in drives:
            if dv in free_before:
                try:
                    after = shutil.disk_usage(dv + "\\").free
                    print("  实测可用空间 %s：%.1f MB → %.1f MB（%+.1f MB）"
                          % (dv, free_before[dv] / 1048576.0, after / 1048576.0,
                             (after - free_before[dv]) / 1048576.0))
                except Exception:
                    pass
    if refused:
        print("被拒绝的路径一个都没动；要删它们里面的具体子目录，把那条路径再传一次。")
    if still:
        print("删不掉的先看上面的占用/权限提示：退出相关进程或加 --elevate（弹 UAC）后重试。")
    return 0 if (bad == 0 and refused == 0 and not still) else 1


if __name__ == "__main__":
    sys.exit(main())
