#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""写操作入口的统一路径闸门（删除 / 整目录搬家 / 回滚）。

为什么有这个文件：本产品能改用户磁盘的入口有六个 ——
`move_with_junction.ps1`（搬目录）、`rollback_junction.ps1`（回滚）、
`move_wechat.py`（微信搬家）、`image_organize.py`（图片归类）、
`trash_delete.py`（删进回收站）、`archive_im.ps1`（IM 附件归档）。

2026-12-11 静态审计（B11）发现：PowerShell 那几个入口早有「盘根 / 系统目录 /
家目录 / 链接」拦截，而两个 Python 写入口只判了「路径存在」，没有别的闸门 ——
路径参数一旦传成 `C:\` 或 `C:\Windows`，就是整盘级误操作。
这里把 PS1 那套规则抽成一份给 Python 侧共用，同产品只留一套标准。

拒绝的（任一命中）：
  1. 空路径、相对路径 —— 说不清指哪儿，宁可不做
  2. 盘根（`C:\`、`D:`）
  3. 系统盘上的关键目录本身（Windows / Program Files / ProgramData / Users / $Recycle.Bin）
  4. 家目录本身、六个 shell 目录本身（Desktop / Documents / Downloads / Pictures / Music / Videos）
  5. 重解析点（junction / symlink）—— 删它、搬它都该走各自专用的回滚脚本

放行的（都是「里面的一层」）：
  `C:\Users\me\AppData\Local\Temp\x`、`C:\ProgramData\NVIDIA\Downloader`、`D:\照片\2024`
  —— 这些正是清理清单会推荐的删除目标，不能拦。
"""

import os

_SHELL = ("Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos")
_REPARSE = 0x400          # FILE_ATTRIBUTE_REPARSE_POINT


def _n(p):
    """规范化：绝对路径 + 去尾部反斜杠（盘根保留 `D:\` 形态）。"""
    a = os.path.abspath(p)
    n = os.path.normcase(os.path.normpath(a))
    if len(n) > 3 and n.endswith("\\"):
        n = n.rstrip("\\")
    return n


def is_drive_root(p):
    n = _n(p)
    q = os.path.splitdrive(n)[0]
    return bool(q) and n == q + "\\"


def is_link(p):
    """是 junction / symlink 就返回 True；读不到属性返回 False（存在性由调用方判）。"""
    try:
        st = os.stat(p, follow_symlinks=False)
    except OSError:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & _REPARSE)


def critical_dirs():
    """返回 [(规范化路径, 给小白看的名字)]。"""
    sysd = (os.environ.get("SystemDrive") or "C:").rstrip("\\")
    home = os.path.expanduser("~")
    out = [
        (sysd + "\\Windows", "C 盘的 Windows 目录"),
        (sysd + "\\Program Files", "C 盘的 Program Files"),
        (sysd + "\\Program Files (x86)", "C 盘的 Program Files (x86)"),
        (sysd + "\\ProgramData", "C 盘的 ProgramData"),
        (sysd + "\\Users", "C 盘的 Users 目录"),
        (sysd + "\\$Recycle.Bin", "回收站"),
    ]
    if home and home != "~":
        out.append((home, "你的用户目录（家目录）"))
        for s in _SHELL:
            out.append((os.path.join(home, s), "「%s」文件夹本身" % s))
    return [(_n(p), label) for p, label in out]


def check(path, action="删除"):
    """返回 (allowed, 说明)。说明是能直接念给用户听的一句话，含「下一步」。"""
    if not path or not str(path).strip():
        return False, "路径是空的，没敢动。"

    p = str(path).strip().strip('"').strip("'")
    q, rest = os.path.splitdrive(p)
    if not q:
        return False, ("给的是相对路径（%s），换一个目录跑它就指到别的文件了，我不确定它指哪儿。"
                       "请给完整路径，例如 D:\\照片\\2024。" % p)
    if not rest.strip("\\/"):
        return False, ("%s 是整个盘根目录，整盘%s不是本工具能做的。"
                       "要腾空间请先扫一遍、按清单逐项勾选，或指定具体子目录。" % (p, action))
    try:
        n = _n(p)
    except Exception:
        return False, "这个路径看不懂：%s。检查一下有没有多余的空格或引号。" % p

    if is_drive_root(p):
        return False, ("%s 是整个盘根目录，整盘%s不是本工具能做的。"
                       "要腾空间请先扫一遍、按清单逐项勾选，或指定具体子目录。" % (p, action))

    for cp, label in critical_dirs():
        if n == cp:
            return False, ("%s 是%s，不能整个%s。"
                           "要清这里请指定里面的具体子目录（例如某软件的缓存目录）。"
                           % (p, label, action))

    if is_link(p):
        return False, ("%s 是个链接（junction / symlink），它背后才是真正存数据的地方。"
                       "整个%s会让人误以为数据没了 —— 要撤销搬家请用对应的回滚脚本。"
                       % (p, action))
    return True, ""


__all__ = ["check", "is_drive_root", "is_link", "critical_dirs"]
