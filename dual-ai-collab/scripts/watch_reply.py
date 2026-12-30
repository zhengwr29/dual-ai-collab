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
                          [--min-size 80] [--timeout 180] [--interval 4] [--stable-sec 1.2]

退出码：0=找到并稳定（打印 ``FOUND <路径>`` 与全文）；2=超时；1=目录不存在。
"""

import argparse
import os
import sys
import time


def base_mtime(newer: str) -> float:
    """--newer 为空：启动前 1 秒（留容差）；数字：时间戳；否则视为基准文件取 mtime。"""
    if not newer:
        return time.time() - 1.0
    try:
        return float(newer)
    except (TypeError, ValueError):
        return os.path.getmtime(newer)


def read_text(path: str) -> str:
    # utf-8-sig 去掉可能的 BOM；正在写入的坏字节忽略，下一轮再读
    with open(path, encoding="utf-8-sig", errors="ignore") as f:
        return f.read()


def scan_once(directory: str, base: float, keywords, min_size: int):
    """返回当前最可疑的候选 (mtime, path, size, text)；没有则 None。"""
    cands = []
    try:
        names = os.listdir(directory)
    except OSError:
        return None
    for name in names:
        fp = os.path.join(directory, name)
        if not os.path.isfile(fp) or not name.lower().endswith((".txt", ".md")):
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
        cands.append((st.st_mtime, fp, st.st_size, txt))
    if not cands:
        return None
    # 最新修改的优先
    return max(cands, key=lambda x: x[0])


def watch(directory: str, newer: str = "", keyword: str = "", min_size: int = 80,
          timeout: float = 180, interval: float = 4, stable_sec: float = 1.2,
          log=print):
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
        cand = scan_once(directory, base, keywords, min_size)
        if cand:
            _, fp, size1, _ = cand
            # 稳定判定：大小连续 stable_sec 不变，防止读到写了一半的文件
            time.sleep(stable_sec)
            try:
                size2 = os.path.getsize(fp)
            except OSError:
                size2 = -1
            if size2 == size1 and size2 >= min_size:
                try:
                    txt = read_text(fp)
                except Exception:
                    txt = ""
                return 0, fp, txt
        elapsed = int(time.time() - t0)
        log(f"[watch_reply] 已等 {elapsed}s / {int(timeout)}s："
            f"目录={os.path.basename(directory.rstrip('/\\')) or directory} "
            f"未发现符合条件的新回复")
        # 最后一轮不必再睡
        if time.time() - t0 + interval < timeout:
            time.sleep(interval)
    return 2, "", ""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="盯目录抓 WorkBuddy/Loomy 新回复（文件名可漂移）")
    ap.add_argument("dir", help="要扫描的回复目录")
    ap.add_argument("--newer", default="", help="时间戳或基准文件路径（只认晚于它的文件）")
    ap.add_argument("--keyword", default="", help="文件名或正文需命中的关键词，多个用 | 分隔")
    ap.add_argument("--min-size", type=int, default=80, help="最小字节数，默认 80")
    ap.add_argument("--timeout", type=float, default=180, help="最长等待秒数，默认 180")
    ap.add_argument("--interval", type=float, default=4, help="轮询间隔秒数，默认 4")
    ap.add_argument("--stable-sec", type=float, default=1.2, help="大小稳定多少秒才算写完，默认 1.2")
    a = ap.parse_args(argv)

    rc, fp, txt = watch(
        a.dir, newer=a.newer, keyword=a.keyword, min_size=a.min_size,
        timeout=a.timeout, interval=a.interval, stable_sec=a.stable_sec,
    )
    if rc == 0:
        print("FOUND", fp, flush=True)
        print(txt, flush=True)
    elif rc == 2:
        print("TIMEOUT", a.dir, flush=True)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
