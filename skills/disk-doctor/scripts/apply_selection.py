#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""按页面「导出勾选清单」的 JSON 执行删除（读文件，避免几千项贴进聊天被截断）。

用法：
  python apply_selection.py <disk-doctor-selected-*.json>            # dry-run：只报条数
  python apply_selection.py <...> --go                               # 真删（经回收站）
  python apply_selection.py <...> --go --max 500                     # 分批（下一批重跑同一条命令）
  python apply_selection.py <...> --go --elevate                     # 管理员（弹 UAC）

- 只认页面导出的清单（tool=disk-doctor-pro, schema=1）。
- 删除经 trash_delete.to_recycle_bin（path_guard 闸门 + 回收站，不是永久删）。
- 进度写 <selection>.progress.jsonl：重跑时已成功的项自动跳过（幂等）。
- 失败的会报出来并带原因（被占用/需要管理员，由 trash_delete 打印），不会悄悄跳过。
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import trash_delete        # noqa: E402
import delete_precheck     # noqa: E402


def _targets(items):
    """把页面勾选的项拆成 [(要删的路径, tier)]（dup/img 一份组 → remove 里的路径）。"""
    ts = []
    moves = 0
    for it in items:
        k = it.get("kind") or ""
        tier = it.get("tier") or ""
        if k in ("dup", "img", "paths"):
            for r in (it.get("remove") or []):
                if r:
                    ts.append((r, tier))
        elif k in ("junk", "junkdir", "wxjunk"):
            p = it.get("path")
            if p:
                ts.append((p, tier))
        else:
            moves += 1
    return ts, moves


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("selection")
    ap.add_argument("--go", action="store_true", help="真删（默认 dry-run 只报条数）")
    ap.add_argument("--max", type=int, default=0, help="最多处理 N 条目标（分批）")
    ap.add_argument("--elevate", action="store_true")
    ap.add_argument("--include-normal", action="store_true",
                    help="连「要你判断」档（normal/caution）也删——必须用户明确同意")
    args = ap.parse_args()

    if args.elevate and not delete_precheck.is_admin():
        if delete_precheck.request_elevate([a for a in sys.argv[1:]]):
            print("已弹出 UAC 权限窗口：请点「是」，以管理员身份的新窗口会继续。")
            return 0
        print("没能弹出 UAC。请右键以管理员身份打开终端再跑这条命令。")
        return 1

    try:
        with open(args.selection, encoding="utf-8-sig") as f:
            data = json.load(f)
    except Exception as e:
        print("读不了清单文件: %s (%s)" % (args.selection, e))
        return 2
    if data.get("tool") not in ("disk-doctor-pro", "disk-doctor") or data.get("schema") != 1:
        print("这不是页面导出的 disk-doctor 勾选清单（tool/schema 不对）")
        return 2

    items = data.get("items") or []
    raw, moves = _targets(items)
    seen = set()
    uniq = []
    for p, tier in raw:
        k = os.path.normcase(os.path.abspath(p))
        if k in seen:
            continue
        seen.add(k)
        uniq.append((p, tier))
    # 2026-12-16 用户实测：导出的 6816 项里混进了 147 个 normal（含 66 个 .bak，
    # 其中 15+ 个是存档/书签/配置）→ 「要你判断」不许被批量勾选带着删。
    # 默认只删 safe/dup/已验证的；要删 normal/caution 必须用户明确同意后加 --include-normal。
    skipped_guard = []
    if args.include_normal:
        targets = [p for p, _t in uniq]
    else:
        targets = [p for p, _t in uniq if (_t or "") in ("safe", "dup")]
        skipped_guard = [p for p, _t in uniq if (_t or "") not in ("safe", "dup")]

    logp = args.selection + ".progress.jsonl"
    done = set()
    if os.path.isfile(logp):
        try:
            with open(logp, encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                        if r.get("status") == "ok":
                            done.add(r.get("key"))
                    except Exception:
                        pass
        except Exception:
            pass

    print("清单：%s" % args.selection)
    print("勾选 %s 项 → 要删 %d 条路径（已成功过 %d 条，跳过）；搬家 %d 项不在本脚本处理"
          % (data.get("picked"), len(targets), len(done), moves))
    if skipped_guard:
        print("⚠ 其中 %d 条属于「要你判断」档（normal/caution）已跳过 —— 确实要删才加 --include-normal。"
              % len(skipped_guard))
    todo = [p for p in targets if os.path.normcase(os.path.abspath(p)) not in done]
    if args.max and len(todo) > args.max:
        todo = todo[:args.max]
    if not args.go:
        print("[dry-run] 这次会处理 %d 条（已过期 %d 条）。确认后加 --go。"
              % (len(todo), len(targets) - len(todo)))
        return 0

    ok = bad = 0
    bytes_ok = 0
    free0 = None
    drive = ""
    if targets:
        drive = os.path.splitdrive(os.path.abspath(targets[0]))[0] + "\\"
        try:
            import shutil
            free0 = shutil.disk_usage(drive).free
        except Exception:
            free0 = None

    for i, p in enumerate(todo):
        k = os.path.normcase(os.path.abspath(p))
        sz = trash_delete._size_of(p)
        state, why = trash_delete.to_recycle_bin(p, False)
        if state == "ok":
            ok += 1
            bytes_ok += sz
            with open(logp, "a", encoding="utf-8") as lf:
                lf.write(json.dumps({"key": k, "path": p, "status": "ok", "size": sz,
                                     "at": time.strftime("%Y-%m-%d %H:%M:%S")},
                                    ensure_ascii=False) + "\n")
        else:
            bad += 1
            print("  [FAIL] %s  %s" % (p, why))
        if (i + 1) % 200 == 0:
            print("  … %d/%d 条（成功 %d / 失败 %d）" % (i + 1, len(todo), ok, bad), flush=True)

    print("\n完成：成功 %d / 失败 %d（本次处理 %d 条）" % (ok, bad, len(todo)))
    print("名义释放 %.1f MB（%d 字节，只算成功的）" % (bytes_ok / 1048576.0, bytes_ok))
    if free0 is not None:
        try:
            import shutil
            free1 = shutil.disk_usage(drive).free
            print("实测可用空间 %s：%.1f MB → %.1f MB（%+.1f MB）"
                  % (drive, free0 / 1048576.0, free1 / 1048576.0,
                     (free1 - free0) / 1048576.0))
        except Exception as e:
            print("实测空间没量到: %s" % e)
    if bad:
        print("有失败：按上面的原因（占用/权限）处理后再跑同一条命令；已成功的不会重复删。")
        return 1
    if args.max and len(todo) < len(targets) - len(done):
        print("还有没处理的（--max）。去掉 --max 再跑同一条命令。")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
