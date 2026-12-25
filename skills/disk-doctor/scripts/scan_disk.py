#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""硬盘扫描器（Windows / macOS）：只读遍历，输出树形 JSON 供可视化用。

设计原则（fail-closed）：
  · 只读。不删、不移动、不改任何文件。
  · 权限不够的目录记为 skipped，不中断整体扫描。
  · 符号链接 / junction / symlink 一律不跟随（避免绕圈 + 重复计数）。
  · 硬链接去重：同一份数据被多个路径引用时，只在第一次出现时计尺寸。

跨平台说明：
  · Windows：必须用 os.stat() 才能拿到 nlink/ino —— DirEntry.stat() 在 Windows 上
    这两个字段恒为 0（走的是快速属性查询，不打开句柄）。代价是慢一些，
    但数字准确比快重要；急的话加 --fast 跳过去重。
  · macOS：stat 天然带 ino/nlink，无额外开销。需跳过 /System/Volumes
    （那是数据卷的另一个挂载点，和 /Users 是同一份数据）。

用法：
    python scan_disk.py                          # Windows 扫 C:\ ，macOS 扫 /
    python scan_disk.py --path D:\
    python scan_disk.py --path ~/ --min-size 20 --depth 6
    python scan_disk.py --path / --fast          # 跳过硬链接去重，更快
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
import stat
import sys
import time

IS_WIN = (os.name == "nt")
DEFAULT_ROOT = "C:\\" if IS_WIN else "/"

# ── 长路径（>260 字符）──────────────────────────────────────────────
# Win32 默认 MAX_PATH=260。超过以后，不带 \\?\ 前缀的 os.scandir 直接抛
# FileNotFoundError(winerror=3)，整棵子树被算成“跳过”，体积不进总数。
# 2026-12-01 合成样本实测（fixtures\longpath-sandbox，深目录 367 字符）：
#   旧版输出「✓ 完成：1.0MB ／ 2 个文件 ／ 跳过 1 处（无权限）」
#   磁盘上其实 4.0MB —— 少算 3MB，还把“路径太长”谎报成“无权限”，
#   用户会去查一个不存在的权限问题，或者据此判断“C 盘没东西可删”。
# 处理：① 系统调用前加 \\?\ 前缀（显示路径不变，不把前缀泄漏给用户）；
#       ② 前缀也进不去时，单独记 too_long，不再混进“无权限”。
MAX_PATH_LIMIT = 259          # 260 上限含结尾 \0；>=259 就先上前缀
EXT_PREFIX = "\\\\?\\"
EXT_UNC = "\\\\?\\UNC\\"


def to_fs_path(p):
    """系统调用用的物理路径：Windows 上超长时加 \\?\ 前缀；显示路径不动。"""
    if not IS_WIN or not isinstance(p, str):
        return p
    if p.startswith(EXT_PREFIX) or len(p) < MAX_PATH_LIMIT:
        return p
    ap = os.path.abspath(p)        # 前缀要求绝对路径且不能带 . / ..
    if ap.startswith("\\\\"):
        return EXT_UNC + ap[2:]    # UNC：\\server\share → \\?\UNC\server\share
    return EXT_PREFIX + ap


def is_long_path(p, exc=None):
    """这次失败是“路径太长”还是“没权限”？两者文案和处理都不一样。"""
    if not IS_WIN:
        return False
    if getattr(exc, "winerror", None) == 206:   # ERROR_FILENAME_EXCED_RANGE
        return True
    return isinstance(p, str) and len(p) >= MAX_PATH_LIMIT


def is_link_like(entry, path=None):
    r"""是不是 junction / symlink —— 必须这么判，别用 is_dir(follow_symlinks=False)。

    2026-11-23 实测（NTFS 上真建了一个 junction 验的）：
      · os.stat(junction)               → st_file_attributes = 16，reparse 位 = False，
                                            st_reparse_tag = 0。因为 stat 已经跟到目标了。
      · scandir().stat(follow_symlinks=False) → reparse 位 = True，
                                            st_reparse_tag = 2684354563 (MOUNT_POINT)。
      · entry.is_dir(follow_symlinks=False)   → **对 junction 返回 True**。
      · os.walk 默认 followlinks=False         → **照样跟进 junction**（实测数进了目标的数据）。

    所以旧写法 `if e.is_dir(follow_symlinks=False)` 是错的：它认得 symlink，
    认不得 junction。C 盘上凡是搬过家的目录（`.workbuddy`、`.cache`…）都会被
    走进去，把别的盘的数据算回 C 盘 —— 用户搬完 20 GB 重扫一看"没变小"，
    整个工具当场失效。
    """
    try:
        if entry.is_symlink():
            return True
    except OSError:
        return False
    if not IS_WIN:
        return False
    p = entry.path if path is None else path
    try:
        if len(p) >= MAX_PATH_LIMIT:
            # 超长路径：scandir 缓存下来的属性不保证带 reparse 位，退回 lstat
            st = os.lstat(to_fs_path(p))
        else:
            st = entry.stat(follow_symlinks=False)
    except OSError:
        return False
    attr = getattr(st, "st_file_attributes", 0)
    return bool(attr & stat.FILE_ATTRIBUTE_REPARSE_POINT)

SKIP_NAMES = {
    # Windows
    "System Volume Information", "$RECYCLE.BIN", "$Recycle.Bin",
    "pagefile.sys", "hiberfil.sys", "swapfile.sys",
    # macOS
    ".Spotlight-V100", ".fseventsd", ".DocumentRevisions-V100",
    ".TemporaryItems", ".Trashes",
}
SKIP_NAMES_LOWER = {n.lower() for n in SKIP_NAMES}

# macOS：这些路径是别的卷的挂载点，扫进去就是重复计数
SKIP_ABS_PREFIX = () if IS_WIN else ("/System/Volumes", "/Volumes")

# ── 清理清单需要的「缓存目录」聚合（2026-12-16 补）──────────────────
# 清理清单依赖这棵树，但树只保留 ≥ --min-size 的节点：默认 50MB 时，<50MB 的缓存
# 目录（Temp、各种 Cache…）整棵都不在树里 —— 实测一个装 145MB 缓存/日志的样本，
# 默认流程的清单输出「放心删 0 项 / 0 MB」，页面却写着「更小的同类缓存按目录聚合」。
# 这里扫描时顺手记下「名字就是缓存/临时/日志」的目录合计（最外层那个，不重复计），
# 清单把它当一条 safe 项（整目录删）。页面数字和能勾的项就都对得上了。
JUNK_DIR_EXACT = {"cache", "caches", "code cache", "gpucache", "cacheddata",
                  "log", "logs", "logfiles", "crashlogs", "temp", "tmp",
                  ".tmp", "temporary items", "upgrade", "upgrades", "updater",
                  "crashpad", "crashdumps", "thumbcache", "thumbnails",
                  "installer", "downloadcache", "pip-cache", "npm-cache",
                  "yarn-cache", "uv-cache", "_httpdltemp", "tool-results"}
APPDATA_CACHE_NAMES = {"windows", "explorer", "inetcache", "wer", "fontcache",
                       "shell", "temporary internet files", "webcache",
                       "d3dscache", "usoshared", "settingsync"}


def is_junk_dir(name, path):
    """和 make_checklist 的 classify 对缓存目录的口径一致（只认目录名/位置）。"""
    n = (name or "").lower().strip()
    if not n:
        return False
    if n in JUNK_DIR_EXACT:
        return True
    if n.endswith("cache") and n not in ("cache_",):
        return True
    if n.endswith((".log", ".elog", ".dmp", ".etl")):
        return True
    if n in APPDATA_CACHE_NAMES and "\\appdata\\" in (path or "").lower().replace("/", "\\"):
        return True
    return False


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024.0:
            return "%.1f%s" % (n, unit) if unit != "B" else "%d%s" % (n, unit)
        n /= 1024.0
    return "%.1fPB" % n


class Scanner:
    def __init__(self, min_bytes=1 << 20, max_depth=8, dedup=True):
        self.min_bytes = min_bytes
        self.max_depth = max_depth
        self.dedup = dedup
        self.files = 0
        self.dirs = 0
        self.skipped = 0
        self.links = 0                              # 跳过的 junction / symlink 数
        self.link_paths = []                        # 供报告里点名，最多记 20 条
        self.too_long = 0                           # 长路径：加前缀也进不去
        self.too_long_paths = []                    # 同上，最多记 20 条
        self.long_ok = 0                            # 长路径：成功进去了（证明没漏算）
        self.errors = []
        self.system_skipped_files = 0               # pagefile.sys 等系统保留文件：跳过不入树
        self.system_skipped_bytes = 0
        # (st_dev, st_ino) -> 首次出现的路径
        self.inodes = {}
        self.dedup_bytes = 0
        self.dedup_files = 0
        self.junk_dirs = []                         # 缓存/日志目录聚合（含 <min-size 的）
        # B2：长扫描每 2 秒报一次进度（文件数 / 当前目录 / 已耗时）；--quiet 不打印
        self.quiet = False
        self._t0 = time.time()
        self._last_report = 0.0

    # ── 基础工具 ──────────────────────────────────────────
    def skip_dir(self, path, name):
        if name.lower() in SKIP_NAMES_LOWER:
            return True
        for pre in SKIP_ABS_PREFIX:
            if path == pre or path.startswith(pre + os.sep):
                return True
        return False

    def count_system_skipped(self, entry):
        """系统保留文件（pagefile/hiberfil/swapfile）只记「跳过」，不放清单。"""
        self.system_skipped_files += 1
        try:
            self.system_skipped_bytes += entry.stat(follow_symlinks=False).st_size
        except OSError:
            pass

    def note_error(self, path, exc):
        """记账。路径太长 ≠ 没权限，混在一起就是在给用户放假线索。"""
        if is_long_path(path, exc):
            self.too_long += 1
            if len(self.too_long_paths) < 20:
                self.too_long_paths.append(path)
            return
        self.skipped += 1
        if len(self.errors) < 20:
            self.errors.append("%s: %s" % (path, exc.__class__.__name__))

    def stat_file(self, entry, path=None):
        """拿准确的 nlink/ino。Windows 上 DirEntry.stat() 这两个字段是 0。"""
        if self.dedup:
            return os.stat(to_fs_path(entry.path if path is None else path),
                           follow_symlinks=False)
        return entry.stat(follow_symlinks=False)

    def account(self, st, path):
        """返回应计入的字节数；重复的硬链接返回 0。"""
        sz = st.st_size
        if self.dedup and st.st_nlink > 1:
            key = (st.st_dev, st.st_ino)
            if key in self.inodes:
                self.dedup_bytes += sz
                self.dedup_files += 1
                return 0
            self.inodes[key] = path
        return sz

    # ── 主扫描 ────────────────────────────────────────────
    def scan(self, path, depth=0, in_junk=False):
        now = time.time()
        if not self.quiet and now - self._last_report >= 2.0:
            self._last_report = now
            print("  … 已扫 %d 个文件 / %.0f 秒 / 当前：%s"
                  % (self.files, now - self._t0, path[-70:]), flush=True)
        node = {"name": os.path.basename(path.rstrip("\\/")) or path,
                "path": path, "size": 0, "files": 0, "children": []}
        try:
            entries = list(os.scandir(to_fs_path(path)))
        except (PermissionError, OSError) as e:
            self.note_error(path, e)
            return node
        if len(path) >= MAX_PATH_LIMIT:
            self.long_ok += 1

        kids = []
        for e in entries:
            # 显示/记录一律用逻辑路径（不带 \\?\），系统调用时再加前缀
            cp = os.path.join(path, e.name)
            try:
                # 链接必须最先拦。放在 is_dir 之后就已经晚了 ——
                # junction 在 is_dir(follow_symlinks=False) 眼里是个普通目录。
                if is_link_like(e, cp):
                    self.links += 1
                    if len(self.link_paths) < 20:
                        self.link_paths.append(cp)
                    continue
                if e.is_dir(follow_symlinks=False):
                    self.dirs += 1
                    if self.skip_dir(cp, e.name):
                        continue
                    # 最外层缓存目录记一条（nested 不重复记）
                    junk_here = (not in_junk) and is_junk_dir(e.name, cp)
                    if depth < self.max_depth:
                        sub = self.scan(cp, depth + 1, in_junk or junk_here)
                        node["size"] += sub["size"]
                        node["files"] += sub["files"]
                        if junk_here and sub["size"] > 0:
                            self.junk_dirs.append({"path": cp, "size": sub["size"],
                                                   "files": sub["files"]})
                        if sub["size"] >= self.min_bytes:
                            kids.append(sub)
                        elif sub["size"] > 0:
                            node["_small"] = node.get("_small", 0) + sub["size"]
                    else:
                        sz = self.dir_size_deep(cp)   # 超深度：只统计不展开
                        node["size"] += sz
                        node["_small"] = node.get("_small", 0) + sz
                        if junk_here and sz > 0:
                            self.junk_dirs.append({"path": cp, "size": sz,
                                                   "files": 0})
                elif e.is_file(follow_symlinks=False):
                    # SKIP_NAMES 以前只在目录分支判 → pagefile.sys 等被当普通文件
                    # 画进地图、还给了「复制清理指令」按钮（2026-12-25 走查复现）。
                    if e.name.lower() in SKIP_NAMES_LOWER:
                        self.count_system_skipped(e)
                        continue
                    self.files += 1
                    st = self.stat_file(e, cp)
                    sz = self.account(st, cp)
                    node["size"] += sz
                    node["files"] += 1
                    if sz >= self.min_bytes:
                        kids.append({"name": e.name, "path": cp,
                                     "size": sz, "files": 1, "children": [],
                                     "file": True})
                    elif sz > 0:
                        node["_small"] = node.get("_small", 0) + sz
            except (PermissionError, OSError) as ex:
                self.note_error(cp, ex)
                continue

        kids.sort(key=lambda x: -x["size"])
        node["children"] = kids
        return node

    def dir_size_deep(self, path):
        """不建树，只算总量（超过深度限制时用）。同样做硬链接去重。"""
        total = 0
        stack = [path]
        while stack:
            cur = stack.pop()
            try:
                it = os.scandir(to_fs_path(cur))
            except (PermissionError, OSError) as e:
                self.note_error(cur, e)       # 以前这里直接 continue：静默漏算
                continue
            if len(cur) >= MAX_PATH_LIMIT:
                self.long_ok += 1
            try:
                with it:
                    for e in it:
                        cp = os.path.join(cur, e.name)
                        try:
                            if is_link_like(e, cp):
                                self.links += 1
                                if len(self.link_paths) < 20:
                                    self.link_paths.append(cp)
                                continue
                            if e.is_dir(follow_symlinks=False):
                                if not self.skip_dir(cp, e.name):
                                    stack.append(cp)
                            elif e.is_file(follow_symlinks=False):
                                if e.name.lower() in SKIP_NAMES_LOWER:
                                    self.count_system_skipped(e)
                                    continue
                                self.files += 1
                                total += self.account(self.stat_file(e, cp), cp)
                        except (PermissionError, OSError) as ex:
                            self.note_error(cp, ex)
                            continue
            except (PermissionError, OSError) as e:
                self.note_error(cur, e)
                continue
        return total


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--path", default=DEFAULT_ROOT)
    ap.add_argument("--min-size", type=float, default=50, help="只保留大于该 MB 的节点")
    ap.add_argument("--depth", type=int, default=7)
    ap.add_argument("--out", default="disk_scan.json")
    ap.add_argument("--fast", action="store_true",
                    help="跳过硬链接去重（更快，但 WinSxS 这类目录会虚高）")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--fresh", action="store_true",
                    help="忽略 24 小时内的旧扫描结果，强制重扫")
    args = ap.parse_args()

    # B5：没给 --path 就默认扫整个盘（C:\ 可能要很久）→ 先提醒，并建议先扫小范围
    if not args.quiet and os.path.normpath(os.path.normpath(args.path)) == os.path.normpath(DEFAULT_ROOT):
        print("提示：没给 --path → 默认扫整个 %s。文件多时可能要几分钟到几十分钟。" % DEFAULT_ROOT)
        print("      第一次用建议先扫小范围：--path \"%s\"（你的用户目录）或某个文件夹。"
              % os.path.expanduser("~"))

    root = os.path.normpath(os.path.expanduser(args.path))
    # B3：盘符不存在 / 路径不存在 / 不是目录 / 没权限 → 说人话 + 下一步
    if IS_WIN and len(root) >= 2 and root[1] == ":" and not os.path.exists(root[:2] + "\\"):
        print("✗ 盘符不存在：这台电脑上没有 %s 盘" % root[:2])
        print("  下一步：用 --path 换成存在的目录；盘符可以在「此电脑」里看到。")
        sys.exit(2)
    if not os.path.exists(to_fs_path(root)):
        print("✗ 路径不存在: %s" % root)
        print("  下一步：检查有没有打错字；用 --path 指一个存在的盘或目录，例如 --path .")
        sys.exit(2)
    if not os.path.isdir(to_fs_path(root)):
        print("✗ 这不是文件夹: %s" % root)
        print("  下一步：--path 要写目录（不是某一个文件）。")
        sys.exit(2)
    try:
        it = os.scandir(to_fs_path(root))
        it.close()
    except PermissionError:
        print("✗ 没权限读这个目录: %s" % root)
        print("  下一步：换一个你有权限的目录；或以管理员身份重新打开终端再跑。")
        sys.exit(2)
    except OSError as e:
        print("✗ 打不开这个目录: %s（%s）" % (root, e.__class__.__name__))
        print("  下一步：确认路径存在且有权限；换一个目录试试。")
        sys.exit(2)

    # B9：同一路径 24 小时内已有扫描结果 → 直接复用（省一次长扫描）。--fresh 强制重扫。
    if not args.fresh and os.path.isfile(to_fs_path(args.out)):
        try:
            with open(to_fs_path(args.out), encoding="utf-8") as _f:
                _prev = json.load(_f)
            _at = time.mktime(time.strptime(_prev.get("scanned_at", ""), "%Y-%m-%d %H:%M:%S"))
            _age = time.time() - _at
            if (_prev.get("root") == root and 0 <= _age < 24 * 3600
                    and _prev.get("min_size_mb") == args.min_size
                    and _prev.get("depth") == args.depth
                    and bool(_prev.get("fast")) == bool(args.fast)
                    and _prev.get("platform") == ("windows" if IS_WIN else "macos")):
                if not args.quiet:
                    print("✓ 复用 %.0f 分钟前（%s）的扫描结果：%s　想重扫加 --fresh"
                          % (_age / 60.0, _prev.get("scanned_at", "?"), args.out))
                return 0
        except Exception:
            pass

    min_b = int(args.min_size * 1024 * 1024)
    sc = Scanner(min_bytes=min_b, max_depth=args.depth, dedup=not args.fast)
    sc.quiet = args.quiet

    t0 = time.time()
    if not args.quiet:
        print("扫描 %s（只读，不改任何文件）…%s"
              % (root, "" if not args.fast else "  [--fast 已关闭硬链接去重]"), flush=True)

    tree = sc.scan(root)
    elapsed = time.time() - t0

    # 拿系统口径对一次账：数字对不上时，要由工具自己说出来，
    # 不能等用户发现「你这数比 Windows 报的多」才解释。
    # 只在扫「盘根」时对账 —— 扫子目录却拿整卷已用量去比，差额毫无意义，
    # 还会把锅甩给几个几百 MB 的链接（2026-11-23 实测踩到）。
    disk = None
    is_volume_root = os.path.splitdrive(root)[1].strip("\\/") == ""
    try:
        if is_volume_root:
            tu = shutil.disk_usage(root)
            disk = {"total": tu.total, "used": tu.used, "free": tu.free,
                    "delta": tree["size"] - tu.used}
    except Exception:
        pass

    data = {
        "platform": "windows" if IS_WIN else "macos",
        "root": root,
        "scanned_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_sec": round(elapsed, 1),
        "total_size": tree["size"],
        "total_files": sc.files,
        "total_dirs": sc.dirs,
        "skipped": sc.skipped,
        "links_skipped": sc.links,
        "link_paths": sc.link_paths,
        "too_long": sc.too_long,
        "too_long_paths": sc.too_long_paths,
        "long_paths_ok": sc.long_ok,
        "system_skipped_files": sc.system_skipped_files,
        "system_skipped_bytes": sc.system_skipped_bytes,
        "dedup_bytes": sc.dedup_bytes,
        "dedup_files": sc.dedup_files,
        "min_size_mb": args.min_size,
        "depth": args.depth,
        "fast": bool(args.fast),
        "junk_dirs": sc.junk_dirs,
        "disk": disk,
        "errors": sc.errors,
        "tree": tree,
    }
    with open(to_fs_path(args.out), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))

    if not args.quiet:
        print("✓ 完成：%s ／ %d 个文件 ／ %.1f 秒 ／ 跳过 %d 处（无权限）"
              % (human(tree["size"]), sc.files, elapsed, sc.skipped))
        if sc.long_ok:
            print("  已进入 %d 处超长路径（超过 %d 字符），没有漏算"
                  % (sc.long_ok, MAX_PATH_LIMIT))
        if sc.too_long:
            print("  ⚠ %d 处路径太长（超过 %d 字符）没扫进去，这部分体积没算进总数"
                  % (sc.too_long, MAX_PATH_LIMIT))
            for p in sc.too_long_paths[:3]:
                print("     · %s" % p)
        if sc.dedup_bytes:
            print("  硬链接去重：少算 %s（%d 个重复引用，数据其实只存了一份）"
                  % (human(sc.dedup_bytes), sc.dedup_files))
        if sc.links:
            print("  跳过 %d 处目录联接/符号链接（不跟进去，否则会把别的盘的数据算回这里）"
                  % sc.links)
            for p in sc.link_paths[:3]:
                print("     · %s" % p)
        if sc.system_skipped_files:
            print("  已跳过 %d 个系统保留文件（pagefile.sys / hiberfil.sys / swapfile.sys，共 %s）："
                  "系统正在用，不放进清单" % (sc.system_skipped_files, human(sc.system_skipped_bytes)))
        if disk and abs(disk["delta"]) > 512 << 20:
            print("  ⚠ 对账：系统已用 %s，本次统计 %s，差 %s"
                  % (human(disk["used"]), human(tree["size"]), human(abs(disk["delta"]))))
            why = []
            if sc.links:
                why.append("%d 处目录联接指向别的盘（那部分数据不算这里）" % sc.links)
            if sc.skipped:
                why.append("%d 处目录没权限没进去" % sc.skipped)
            if sc.too_long:
                why.append("%d 处路径太长没进去" % sc.too_long)
            if sc.system_skipped_files:
                why.append("%d 个系统保留文件（pagefile.sys 等）按约定跳过，共 %s"
                           % (sc.system_skipped_files, human(sc.system_skipped_bytes)))
            if disk["delta"] > 0:
                why.append("压缩/稀疏文件按声明大小算、OneDrive 占位符没真占盘")
            if why:
                print("     差额来自：" + "；".join(why))
            if sc.link_paths:
                alt = [p for p in sc.link_paths if os.path.realpath(p)[:1].lower() != root[:1].lower()]
                if alt:
                    print("     指向别的盘的例子：%s" % alt[0])
        print("  → %s" % os.path.abspath(args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
