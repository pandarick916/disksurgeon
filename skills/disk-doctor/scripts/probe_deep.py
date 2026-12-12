#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""深度探针（只读）：找出「通用清理清单看不见」的那几块空间。

它回答一个问题：**除了缓存和日志，还有哪几坨东西在吃硬盘，只是我从来没往那儿看？**

管两类：
  1. 虚拟磁盘 —— WSL2 / Docker Desktop 的 .vhdx。这东西有个特性：
     里面删了文件，vhdx 文件本身不会变小，俗称「虚高」。
  2. IM 附件 —— 微信 / 企业微信 / QQ。聊天附件按年月堆在子目录里，
     几年下来几十 GB，而且**通常不在 C 盘**（用户改过存储位置）。

三条铁律：
  · 只读。不删、不动、不建链接。
  · **绝不承诺「能压出多少 GB」**。vhdx 内部用了多少，从外面看不见；
    只有压缩完用系统口径量出来才算数。探针只报「这个文件占了多少」。
  · 找不到就说找不到，标 verified=false，不假装覆盖全了。

用法：
    python probe_deep.py                       # 用当前用户目录
    python probe_deep.py --json probe.json     # 同时写 JSON
    python probe_deep.py --home D:\fake        # 指定假根（合成测试用）
    python probe_deep.py --extra F:\wx         # 手动补一个位置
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
import json
import os
import re
import stat as statmod
import sys
import time

IS_WIN = os.name == "nt"
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
YM = re.compile(r"^(\d{4})-(\d{2})$")
THIS_YEAR = time.localtime().tm_year
ARCHIVE_CUTOFF_YEAR = THIS_YEAR - 1          # 「去年及以前」= 可归档

# ── 实际占用（稀疏/压缩文件的真实体积）─────────────────────────
if IS_WIN:
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.GetCompressedFileSizeW.argtypes = [wt.LPCWSTR, ctypes.POINTER(wt.DWORD)]
    _k32.GetCompressedFileSizeW.restype = wt.DWORD


def alloc_size(path, fallback=0):
    """文件在磁盘上真正占了多少字节。

    Windows 上 os.stat().st_blocks **不存在**（2026-11-23 实测确认），
    只能调 GetCompressedFileSizeW —— 它同时正确处理稀疏文件和压缩文件。
    vhdx 正是稀疏文件：声明 250 GB、实占 60 GB 是常事，用 st_size 会吓人一跳。
    """
    if not IS_WIN:
        try:
            st = os.stat(path)
            return getattr(st, "st_blocks", 0) * 512 or st.st_size
        except OSError:
            return fallback
    hi = wt.DWORD(0)
    lo = _k32.GetCompressedFileSizeW(path, ctypes.byref(hi))
    if lo == 0xFFFFFFFF and ctypes.get_last_error() != 0:
        return fallback
    return (hi.value << 32) | lo


# ── 体积统计：按年分桶，一次遍历同时得到总量和分布 ──────────────
class BucketWalker:
    r"""走一遍目录，同时算出「总共多大」和「各年各占多少」。

    为什么按年分桶而不是按 90 天：
      IM 的附件是按「年月」建目录的（实测 MsgAttach/<hash>/Image/2024-05/），
      按年切边界干净，不会把一个月的目录劈成两半。
      遇到没有年月结构的文件，用 mtime 归年兜底。
    """

    def __init__(self, deadline, max_depth=12):
        self.deadline = deadline
        self.max_depth = max_depth
        self.years = {}
        self.total = 0
        self.files = 0
        self.dirs = 0
        self.partial = False
        self.oldest = None
        self.newest = None

    def run(self, path, year=None, depth=0):
        if time.time() > self.deadline:
            self.partial = True
            return
        if depth > self.max_depth:
            return
        try:
            entries = os.scandir(path)
        except OSError:
            return
        with entries:
            for e in entries:
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                # junction / symlink 一律不跟 —— 否则会把别的盘的数据算回来
                if getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
                    continue
                if statmod.S_ISDIR(st.st_mode):
                    self.dirs += 1
                    m = YM.match(e.name)
                    self.run(e.path, m.group(1) if m else year, depth + 1)
                elif statmod.S_ISREG(st.st_mode):
                    self.files += 1
                    self.total += st.st_size
                    y = year or time.strftime("%Y", time.localtime(st.st_mtime))
                    self.years[y] = self.years.get(y, 0) + st.st_size
                    mt = st.st_mtime
                    if self.oldest is None or mt < self.oldest:
                        self.oldest = mt
                    if self.newest is None or mt > self.newest:
                        self.newest = mt

    @property
    def archive_bytes(self):
        """去年及以前的体积 —— 可归档的量（注意：是「可归档」，不是「可删」）。"""
        return sum(v for k, v in self.years.items() if k.isdigit() and int(k) <= ARCHIVE_CUTOFF_YEAR)


# ── 注册表：用户把数据搬到别的盘了，默认路径根本扫不到 ──────────────
def reg_paths():
    r"""从注册表捞 IM 的真实存储路径。

    2026-11-23 在本机实测：HKCU/Software/Tencent/Weixin/OldFileSavePath
    = "F:\\软件包\\wechat file" —— 微信 4.x 把数据放在了 F 盘，
    而 Documents\WeChat Files 里只剩 1 MB 残留。
    **只扫默认目录会完全漏掉这 41 GB。**
    """
    out = []
    if not IS_WIN:
        return out
    try:
        import winreg
    except ImportError:
        return out
    probes = [
        (r"Software\Tencent\Weixin", ("OldFileSavePath", "FileSavePath", "SavePath"), "微信"),
        (r"Software\Tencent\WeChat", ("FileSavePath", "SavePath"), "微信"),
        (r"Software\Tencent\WXWork", ("FileSavePath", "SavePath"), "企业微信"),
        (r"Software\Tencent\QQ", ("FileSavePath", "SavePath"), "QQ"),
    ]
    for sub, values, app in probes:
        for val in values:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub) as k:
                    v, _t = winreg.QueryValueEx(k, val)
            except (FileNotFoundError, OSError):
                continue
            if not isinstance(v, str) or not v.strip():
                continue
            p = os.path.expandvars(v.strip().strip('"'))
            if os.path.isdir(p):
                out.append({"app": app, "path": p, "source": "registry:%s\\%s" % (sub, val)})
            break
    return out


# ── 虚拟磁盘 ────────────────────────────────────────────────────
def _is_reparse(path):
    """路径本身是不是 junction / symlink。注意 os.stat 会跟随，看不到 reparse 位，
    必须 follow_symlinks=False —— 2026-11-23 实测确认。"""
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return True          # 读不了就当危险处理
    return bool(getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT)


def find_virtual_disks(home, extra, min_bytes=0):
    """找 WSL2 / Docker 的 vhdx。

    注意：所有位置都**没有在本机实测过**（这台机器没装 WSL 和 Docker），
    标 verified=false。宁可标不确定，也不假装知道全了。
    """
    pats = [
        ("WSL", os.path.join(home, "AppData", "Local", "wsl")),
        ("WSL", os.path.join(home, "AppData", "Local", "Packages")),
        ("Docker", os.path.join(home, "AppData", "Local", "Docker")),
    ]
    found, seen = [], set()

    def add(path, label):
        rp = os.path.realpath(path)
        if rp in seen or not os.path.isfile(path):
            return
        seen.add(rp)
        try:
            declared = os.path.getsize(path)
        except OSError:
            return
        if declared < min_bytes:
            return
        alloc = alloc_size(path, declared)
        found.append({
            "path": path,
            "label": label,
            "size": declared,                 # 声明大小（可能很大）
            "alloc": alloc,                   # 实际占用
            "slack": max(0, declared - alloc),  # 声明了但没真正占盘的
            "verified": False,
            "note": "vhdx 内部用了多少从外部看不见；压缩能回收多少必须压完实测。",
        })

    for label, base in pats:
        if not os.path.isdir(base):
            continue
        for root, dirs, files in os.walk(base):
            # os.walk 的 followlinks=False 对 junction 无效（实测），必须手动砍
            dirs[:] = [d for d in dirs
                       if not _is_reparse(os.path.join(root, d))]
            # 只下钻 4 层，别把整个 Packages 走穿
            if root[len(base):].count(os.sep) >= 4:
                dirs[:] = []
                continue
            for fn in files:
                if fn.lower().endswith((".vhdx", ".vhd")):
                    add(os.path.join(root, fn), label)

    for p in extra or []:
        if os.path.isdir(p):
            for fn in os.listdir(p):
                if fn.lower().endswith((".vhdx", ".vhd")):
                    add(os.path.join(p, fn), "手动指定")
        elif os.path.isfile(p):
            add(p, "手动指定")
    found.sort(key=lambda x: -x["alloc"])
    return found


# ── IM 附件 ─────────────────────────────────────────────────────
IM_CANDIDATES = [
    ("微信", os.path.join("Documents", "WeChat Files")),
    ("微信 4.x", os.path.join("Documents", "xwechat_files")),
    ("企业微信", os.path.join("Documents", "WXWork")),
    ("QQ", os.path.join("Documents", "Tencent Files")),
    ("钉钉", os.path.join("Documents", "DingTalk")),
    ("飞书", os.path.join("Documents", "Lark")),
]


def find_im(home, deadline, min_bytes, use_registry=True):
    """扫 IM 目录。注册表里的自定义路径优先，默认路径作补充，去重。

    use_registry=False 只用于合成测试隔离 —— 否则假样本里会混进真机的数据。
    """
    roots = []
    seen = set()
    if use_registry:
        for item in reg_paths():
            rp = os.path.realpath(item["path"])
            if rp in seen:
                continue
            seen.add(rp)
            roots.append(dict(item, verified=True))
    for app, rel in IM_CANDIDATES:
        p = os.path.join(home, rel)
        if not os.path.isdir(p):
            continue
        rp = os.path.realpath(p)
        if rp in seen:
            continue
        seen.add(rp)
        roots.append({"app": app, "path": p, "source": "默认位置", "verified": True})

    out = []
    for r in roots:
        if time.time() > deadline:
            out.append({"app": r["app"], "path": r["path"], "skipped": "总时限到了，没来得及扫",
                        "source": r["source"]})
            continue
        w = BucketWalker(deadline)
        w.run(r["path"])
        if w.total < min_bytes:
            continue
        out.append({
            "app": r["app"],
            "path": r["path"],
            "source": r["source"],
            "verified": r.get("verified", True),
            "size": w.total,
            "files": w.files,
            "dirs": w.dirs,
            "years": dict(sorted(w.years.items())),
            "archive_bytes": w.archive_bytes,
            "archive_ratio": round(w.archive_bytes / w.total, 3) if w.total else 0,
            "partial": w.partial,
            "oldest": time.strftime("%Y-%m-%d", time.localtime(w.oldest)) if w.oldest else None,
            "newest": time.strftime("%Y-%m-%d", time.localtime(w.newest)) if w.newest else None,
        })
    out.sort(key=lambda x: -x.get("size", 0))
    return out


# ── 输出 ────────────────────────────────────────────────────────
def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024.0:
            return "%.1f%s" % (n, unit) if unit != "B" else "%dB" % n
        n /= 1024.0
    return "%.1fPB" % n


def render(data):
    lines = []
    parts = data["virtual_disks"] + [i for i in data["im"] if i.get("size")]
    if not parts and not data["im"]:
        lines.append("没发现虚拟磁盘，也没发现 IM 数据目录。")
        lines.append("如果你知道东西在哪，用 --extra <路径> 直接指给我。")
        return "\n".join(lines)

    lines.append("深度体检（只读，%.1f 秒）" % data["elapsed_sec"])
    lines.append("")

    for v in data["virtual_disks"]:
        lines.append("虚拟磁盘  %s" % v["label"])
        lines.append("   %s   实占 %s   %s"
                     % (human(v["size"]), human(v["alloc"]), v["path"]))
        if v["slack"] > 1024 ** 3:
            lines.append("   声明比实占多 %s（稀疏，不是浪费）" % human(v["slack"]))
        lines.append("   能压回多少要压完才知道，探针不猜。")

    for i in data.get("im", []):
        if not i.get("size"):
            continue
        lines.append("")
        lines.append("%s  %s   %d 个文件" % (i["app"], human(i["size"]), i["files"]))
        lines.append("   %s" % i["path"])
        if i.get("years"):
            ytxt = "  ".join("%s:%s" % (y, human(b)) for y, b in i["years"].items())
            lines.append("   按年：%s" % ytxt)
        ab, ar = i.get("archive_bytes", 0), i.get("archive_ratio", 0)
        if ab > 1024 ** 3:
            lines.append("   %s 及以前 %s（占 %.0f%%）—— 这部分可以归档到别的盘，"
                         % (ARCHIVE_CUTOFF_YEAR, human(ab), ar * 100))
            lines.append("   注意是「归档」不是「删除」：里面的图片和文件删了找不回来。")
        if i.get("partial"):
            lines.append("   目录太大，超时了，这个数字偏小。")

    tot = data["archive_total"]
    lines.append("")
    if tot > 1024 ** 3:
        lines.append("合计可归档约 %s（移动到别的盘，不删）" % human(tot))
    else:
        lines.append("合计可归档不到 1 GB —— 这台机器不靠 IM 占地方。")
    if data["partial"]:
        lines.append("（本次有超时，数字偏小）")
    if data["notes"]:
        lines.append("")
        for n in data["notes"]:
            lines.append("· " + n)
    return "\n".join(lines)


def probe(home=None, max_seconds=60.0, min_mb=200.0, extra=None, quiet=False,
          use_registry=True):
    home = os.path.abspath(os.path.expanduser(home or os.environ.get("USERPROFILE") or "~"))
    deadline = time.time() + max_seconds
    t0 = time.time()

    vds = find_virtual_disks(home, extra, int(min_mb * 1024 * 1024))
    ims = find_im(home, deadline, int(min_mb * 1024 * 1024), use_registry=use_registry)

    notes = []
    if vds and not any(v["verified"] for v in vds):
        notes.append("虚拟磁盘的检测位置来自公开资料，没有在本机实测过（这台机器没装 WSL/Docker）。"
                     "如果你装了却没扫到，用 --extra 指给我。")
    if IS_WIN:
        notes.append("所有数字都是只读统计，没有动任何文件。")
    data = {
        "scanned_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "platform": "windows" if IS_WIN else "macos",
        "home": home,
        "elapsed_sec": round(time.time() - t0, 1),
        "partial": any(i.get("partial") for i in ims),
        "virtual_disks": vds,
        "im": ims,
        "archive_cutoff_year": ARCHIVE_CUTOFF_YEAR,
        "archive_total": sum(i.get("archive_bytes", 0) for i in ims),
        "total_bytes": sum(i.get("size", 0) for i in ims) + sum(v["alloc"] for v in vds),
        "notes": notes,
    }
    return data


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", default="", help="用户目录根（合成测试时可指向假目录）")
    ap.add_argument("--max-seconds", type=float, default=60)
    ap.add_argument("--min-mb", type=float, default=200)
    ap.add_argument("--extra", nargs="*", default=None, help="手动补虚拟磁盘文件或目录")
    ap.add_argument("--json", default="", help="把结果写成 JSON")
    ap.add_argument("--no-registry", action="store_true",
                    help="不读注册表（只用于合成测试隔离）")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    data = probe(args.home, args.max_seconds, args.min_mb, args.extra,
                 use_registry=not args.no_registry)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    if not args.quiet:
        print(render(data))
        if args.json:
            print("\n→ %s" % os.path.abspath(args.json))
    return 0


if __name__ == "__main__":
    sys.exit(main())
