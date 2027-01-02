#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""watch_reply.py — 盯整个回复目录，按“新于基线 + 关键词”自动抓最新回复。

与 wait_file.py 的分工
----------------------
* 约定了**确定输出路径**（任务卡/outbox/DONE）→ 用 wait_file.py，支持 --expect、
  稳定秒数、--newer-than 防旧文件。
* 对方实际落盘**文件名会漂移**（如约定 WB_审核.md，实际写成“给豆包的回复.txt”）
  → 用本脚本扫描目录，不猜死文件名。

用法
----
::

    python watch_reply.py <目录> [--newer <时间戳|基准文件>] [--keyword "审核|结论"]
                          [--ext .txt,.md] [--exclude 草稿,tmp]
                          [--min-size 80] [--timeout 180] [--interval 4] [--stable-sec 1.2]

稳定判定（v6.0，S18）：候选出现后等 ``stable_sec`` **整目录复扫**，仍为同一最新候选、
且 ``(size, mtime_ns)`` 均未变化才返回，避免读到写了一半或被更新的文件顶替。

退出码：0=找到并稳定（打印 ``FOUND <路径>`` 与全文）；2=超时；1=目录不存在。
"""

import argparse
import os
import sys
import time

DEFAULT_EXTS = ".txt,.md"


def base_mtime(newer: str) -> float:
    """--newer 为空：启动前 1 秒（留容差）；数字：时间戳；否则视为基准文件取 mtime。"""
    if not newer:
        return time.time() - 1.0
    try:
        return float(newer)
    except (TypeError, ValueError):
        return os.path.getmtime(newer)


def parse_exts(exts) -> set:
    """把 '.txt,.md' / 'txt, md' 解析成小写后缀集合；空或 '*' 表示不限制后缀。"""
    if exts is None:
        return {".txt", ".md"}
    if isinstance(exts, (list, tuple, set)):
        parts = [str(x) for x in exts]
    else:
        parts = str(exts).split(",")
    out = set()
    for p in parts:
        p = p.strip().lower()
        if not p:
            continue
        if p == "*":
            return set()
        if not p.startswith("."):
            p = "." + p
        out.add(p)
    return out


def parse_excludes(excludes) -> list:
    if not excludes:
        return []
    if isinstance(excludes, (list, tuple, set)):
        parts = [str(x) for x in excludes]
    else:
        parts = str(excludes).split(",")
    return [p.strip().lower() for p in parts if p.strip()]


def read_text(path: str) -> str:
    # utf-8-sig 去掉可能的 BOM；正在写入的坏字节忽略，下一轮再读
    with open(path, encoding="utf-8-sig", errors="ignore") as f:
        return f.read()


def scan_once(directory: str, base: float, keywords, min_size: int,
              exts=None, excludes=None):
    """返回当前最可疑的候选 (mtime_ns, path, size, text, mtime)；没有则 None。

    exts：允许的后缀集合（None=默认 .txt/.md，空集合=不限制）；
    excludes：文件名包含任一子串（不区分大小写）则跳过。
    """
    ext_set = parse_exts(DEFAULT_EXTS if exts is None else exts)
    ex_list = parse_excludes(excludes)
    cands = []
    try:
        names = os.listdir(directory)
    except OSError:
        return None
    for name in names:
        fp = os.path.join(directory, name)
        if not os.path.isfile(fp):
            continue
        low = name.lower()
        if ext_set and not low.endswith(tuple(ext_set)):
            continue
        if ex_list and any(x in low for x in ex_list):
            continue
        try:
            st = os.stat(fp)
            if st.st_mtime <= base or st.st_size < min_size:
                continue
            txt = read_text(fp)
        except Exception:
            continue
        if keywords and not any((k in name or k in txt) for k in keywords):
            continue
        cands.append((st.st_mtime_ns, fp, st.st_size, txt, st.st_mtime))
    if not cands:
        return None
    # 最新修改的优先
    return max(cands, key=lambda x: x[0])


def watch(directory: str, newer: str = "", keyword: str = "", min_size: int = 80,
          timeout: float = 180, interval: float = 4, stable_sec: float = 1.2,
          exts=None, excludes=None, log=print):
    """阻塞轮询。返回 (rc, path, text)：0 找到稳定文件；2 超时；1 目录/基准异常。"""
    if not os.path.isdir(directory):
        log(f"[watch_reply] 目录不存在：{directory}")
        return 1, "", ""
    try:
        base = base_mtime(newer)
    except OSError as e:
        log(f"[watch_reply] 基准文件不存在：{newer}（{e}）")
        return 1, "", ""

    keywords = [k for k in (keyword or "").split("|") if k]
    t0 = time.time()
    while time.time() - t0 < timeout:
        cand = scan_once(directory, base, keywords, min_size, exts=exts, excludes=excludes)
        if cand:
            m1, fp1, size1, _, _ = cand
            # 稳定判定：等 stable_sec 后整目录复扫，仍为同一最新候选且 (size, mtime_ns) 未变才算写完
            time.sleep(stable_sec)
            cand2 = scan_once(directory, base, keywords, min_size, exts=exts, excludes=excludes)
            if cand2 and cand2[1] == fp1 and cand2[2] == size1 and cand2[0] == m1 and size1 >= min_size:
                return 0, fp1, cand2[3]
        elapsed = int(time.time() - t0)
        log(f"[watch_reply] 已等 {elapsed}s / {int(timeout)}s："
            f"目录={os.path.basename(directory.rstrip('/\\')) or directory} "
            f"未发现符合条件的新回复")
        # 最后一轮不必再睡
        if time.time() - t0 + interval < timeout:
            time.sleep(interval)
    return 2, "", ""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="盯目录抓 WorkBuddy 新回复（文件名可漂移）")
    ap.add_argument("dir", help="要扫描的回复目录")
    ap.add_argument("--newer", default="", help="时间戳或基准文件路径（只认晚于它的文件）")
    ap.add_argument("--keyword", default="", help="文件名或正文需命中的关键词，多个用 | 分隔")
    ap.add_argument("--ext", default=DEFAULT_EXTS,
                    help="允许的后缀，逗号分隔（默认 .txt,.md；传 * 表示不限制后缀，如 .txt,.md,.json,.csv）")
    ap.add_argument("--exclude", default="",
                    help="排除文件名包含这些子串的文件，逗号分隔（如 草稿,tmp,.bak）")
    ap.add_argument("--min-size", type=int, default=80, help="最小字节数，默认 80")
    ap.add_argument("--timeout", type=float, default=180, help="最长等待秒数，默认 180")
    ap.add_argument("--interval", type=float, default=4, help="轮询间隔秒数，默认 4")
    ap.add_argument("--stable-sec", type=float, default=1.2, help="复扫稳定多少秒才算写完，默认 1.2")
    a = ap.parse_args(argv)

    rc, fp, txt = watch(
        a.dir, newer=a.newer, keyword=a.keyword, min_size=a.min_size,
        timeout=a.timeout, interval=a.interval, stable_sec=a.stable_sec,
        exts=a.ext, excludes=a.exclude,
    )
    if rc == 0:
        print("FOUND", fp, flush=True)
        print(txt, flush=True)
    elif rc == 2:
        print("TIMEOUT", a.dir, flush=True)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
