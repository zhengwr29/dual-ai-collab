#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wait_file.py —— 阻塞等待输出/审核文件落盘（防止“等它回传”后回合结束导致停工）

用法：
  python -X utf8 wait_file.py <目标文件> [--newer-than <基准文件>] [--newer-than-now]
      [--min-size 200] [--expect "结论"] [--timeout 1200] [--interval 5]
      [--stable-sec 3] [--quiet]

返回码：0 = 文件出现、够大、写入已稳定（可选包含 --expect 文本）；2 = 超时；1 = 参数/基准文件错误。
"""
import argparse
import datetime
import os
import sys
import time


def _now():
    return datetime.datetime.now().strftime("%H:%M:%S")


def _sig(path):
    try:
        st = os.stat(path)
        return (st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def _read_text(path):
    for enc in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            with open(path, "r", encoding=enc) as f:
                return f.read()
        except (UnicodeError, OSError):
            continue
    return ""


def main():
    ap = argparse.ArgumentParser(description="阻塞等待文件落盘并稳定")
    ap.add_argument("path", help="要等待的目标文件路径")
    ap.add_argument("--newer-than", default="", help="要求目标文件 mtime 晚于这个基准文件（防旧文件误判）")
    ap.add_argument("--newer-than-now", action="store_true", help="要求目标文件在启动本脚本之后写入")
    ap.add_argument("--min-size", type=int, default=0, help="文件最小字节数")
    ap.add_argument("--expect", default="", help="文件内容必须包含的文字")
    ap.add_argument("--timeout", type=float, default=1800, help="最长等待秒数（默认 1800）")
    ap.add_argument("--interval", type=float, default=5, help="轮询间隔秒数（默认 5）")
    ap.add_argument("--stable-sec", type=float, default=3, help="文件最后变化后需保持不变的秒数（默认 3）")
    ap.add_argument("--quiet", action="store_true", help="不打印每 30 秒的等待提示")
    a = ap.parse_args()

    path = os.path.abspath(a.path)
    ref_mtime = None
    if a.newer_than:
        ref = os.path.abspath(a.newer_than)
        try:
            ref_mtime = os.stat(ref).st_mtime
        except OSError:
            print(f"[wait_file] 错误：基准文件不存在：{ref}", flush=True)
            return 1
    elif a.newer_than_now:
        ref_mtime = time.time()  # 只认启动本脚本之后写入的文件

    t0 = time.time()
    last_sig = None
    stable_since = None
    last_log = 0.0
    while True:
        s = _sig(path)
        ok = False
        why = ""
        if s is None:
            why = "文件未出现"
        else:
            size, mtime_ns = s
            mtime = mtime_ns / 1e9
            if ref_mtime is not None and mtime < ref_mtime:
                why = (f"文件已存在但较旧（mtime {datetime.datetime.fromtimestamp(mtime):%H:%M:%S} "
                       f"< 基准 {datetime.datetime.fromtimestamp(ref_mtime):%H:%M:%S}）")
            elif size < a.min_size:
                why = f"文件过小（{size} < {a.min_size} 字节）"
            elif s != last_sig:
                last_sig = s
                stable_since = time.time()
                why = f"文件刚出现/正在写入（{size} 字节）"
            else:
                if stable_since is None:
                    stable_since = time.time()
                stable_for = time.time() - stable_since
                if stable_for < a.stable_sec:
                    why = f"等待文件稳定（{stable_for:.1f}s/{a.stable_sec}s）"
                elif a.expect:
                    txt = _read_text(path)
                    if a.expect in txt:
                        ok = True
                    else:
                        why = f"文件稳定但未包含期望文本：{a.expect!r}"
                else:
                    ok = True

        if ok:
            print(f"[wait_file] OK {path} size={s[0]} elapsed={time.time() - t0:.1f}s", flush=True)
            if a.expect:
                print(f"[wait_file] 已匹配 --expect {a.expect!r}", flush=True)
            return 0

        if time.time() - t0 >= a.timeout:
            print(f"[wait_file] TIMEOUT 已等 {time.time() - t0:.0f}s / {a.timeout:.0f}s，未等到合格文件：{path}", flush=True)
            print(f"[wait_file] 原因：{why}", flush=True)
            return 2

        if not a.quiet and (last_log == 0.0 or time.time() - last_log >= 30.0):
            last_log = time.time()
            print(f"[wait_file] 等待 {os.path.basename(path)}… 已等 {time.time() - t0:.0f}s / {a.timeout:.0f}s：{why}", flush=True)

        remain = a.timeout - (time.time() - t0)
        time.sleep(max(0.2, min(a.interval, remain if remain > 0 else 0.2)))


if __name__ == "__main__":
    sys.exit(main())