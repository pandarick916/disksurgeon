#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""清理后的空间回测 —— 把「名义删除量」和「实测空间变化」分开报。

绝不把瞬时读数写成结论，也不给差额编一个听起来合理的原因。

用法：
    python verify_space.py --drive D: --mark before
    python verify_space.py --drive D: --mark after \
        --nominal-mb 2180 --deleted 64 --trashed 12 --skipped 2

    # 想连回收站一起量
    python verify_space.py --drive D: --mark after --recycle

状态文件放在系统临时目录，只服务本次回测，不写进用户盘根目录。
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
import json
import os
import shutil
import sys
import tempfile
import time


def state_path(drive):
    key = "".join(c for c in drive.upper() if c.isalnum())
    return os.path.join(tempfile.gettempdir(), "disk_doctor_space_%s.json" % key)


def hm(n):
    n = float(n)
    if abs(n) >= 1024 ** 3:
        return "%+.2f GB" % (n / 1024 ** 3)
    if abs(n) >= 1024 ** 2:
        return "%+.1f MB" % (n / 1024 ** 2)
    return "%+.0f KB" % (n / 1024)


def abs_hm(n):
    s = hm(n)
    return s[1:] if s.startswith(("+", "-")) else s


def recycle_bytes(drive):
    p = os.path.join(drive + os.sep, "$RECYCLE.BIN")
    total = 0
    n = 0
    for root, dirs, files in os.walk(p):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
                n += 1
            except OSError:
                pass
    return n, total


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--drive", default="D:", help="盘符，例如 D:")
    ap.add_argument("--mark", choices=("before", "after"), required=True)
    ap.add_argument("--nominal-mb", type=float, default=0,
                    help="名义删除量（MB）：按被删文件的 st_size 求和，不是实测释放量")
    ap.add_argument("--moved-mb", type=float, default=0, help="搬到别的盘的大小（MB）")
    ap.add_argument("--deleted", type=int, default=0, help="永久删成功的文件数")
    ap.add_argument("--trashed", type=int, default=0, help="进回收站的文件数")
    ap.add_argument("--skipped", type=int, default=0, help="跳过/失败数")
    ap.add_argument("--recycle", action="store_true", help="顺便量回收站")
    a = ap.parse_args()

    drive = a.drive.rstrip("\\/")
    if len(drive) == 1:
        drive += ":"
    root = drive + os.sep
    if not os.path.exists(root):
        print("盘符不存在：%s" % root)
        return 2

    u = shutil.disk_usage(root)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    sp = state_path(drive)

    rec = {"free": u.free, "total": u.total, "at": now}
    if a.recycle:
        rec["recycle_n"], rec["recycle_bytes"] = recycle_bytes(drive)

    if a.mark == "before":
        json.dump(rec, open(sp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print("已记录 %s 删除前可用：%s（%s）" % (drive, abs_hm(u.free), now))
        if a.recycle:
            print("  回收站 %d 个文件 / %s" % (rec["recycle_n"], abs_hm(rec["recycle_bytes"])))
        print("状态文件：%s" % sp)
        return 0

    # ── after ──────────────────────────────────────────────
    before = None
    if os.path.isfile(sp):
        try:
            before = json.load(open(sp, encoding="utf-8"))
        except (ValueError, OSError):
            before = None

    print("=" * 58)
    print("  %s 盘空间回测" % drive)
    print("=" * 58)
    if before:
        print("  删除前可用   %10s   %s" % (abs_hm(before["free"]), before["at"]))
        print("  删除后可用   %10s   %s" % (abs_hm(u.free), now))
        delta = u.free - before["free"]
        print("  实测变化     %10s" % hm(delta))
    else:
        print("  删除后可用   %10s   %s   （没找到删除前记录，无法算变化）"
              % (abs_hm(u.free), now))

    if a.nominal_mb or a.moved_mb:
        print("")
        print("  名义删除量   %10s   （文件 st_size 求和，不是释放量）"
              % abs_hm(a.nominal_mb * 1024 ** 2))
        print("  搬走         %10s" % abs_hm(a.moved_mb * 1024 ** 2))
        print("  成功 %d / 回收站 %d / 跳过 %d" % (a.deleted, a.trashed, a.skipped))

    if a.recycle:
        n, b = recycle_bytes(drive)
        if rec.get("recycle_bytes") is not None:
            print("  回收站       %10s   （%d 个文件，删前 %s）"
                  % (abs_hm(b), n, abs_hm(rec.get("recycle_bytes", 0))))
        else:
            print("  回收站       %10s   （%d 个文件）" % (abs_hm(b), n))

    print("")
    print("  ── 名义和实测对不上时的处理 ──")
    print("  1. 文件被进程占用：名字删了，空间可能延迟释放。")
    print("     **退出 WorkBuddy 后再量一次**，以第二次为准。")
    print("  2. 进回收站的文件不释放空间，清空回收站才算。")
    print("  3. 不要把瞬时读数写成结论，也不要给差额编一个")
    print("     「听起来合理」的原因 —— 差多少就是差多少，不知道就说不知道。")
    print("=" * 58)

    if before:
        delta = u.free - before["free"]
        out = dict(rec, before=before, delta=delta,
                   nominal_mb=a.nominal_mb, moved_mb=a.moved_mb,
                   deleted=a.deleted, trashed=a.trashed, skipped=a.skipped)
        json.dump(out, open(sp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
