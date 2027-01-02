#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wait_file.py —— 阻塞等待输出/审核文件落盘（防止“等它回传”后回合结束导致停工）

用法：
  python -X utf8 wait_file.py <目标文件> [--newer-than <基准文件>] [--newer-than-now]
      [--allow-existing] [--min-size 200] [--expect "结论"] [--timeout 1200]
      [--interval 5] [--stable-sec 3] [--quiet]

基线（v6.0，S17）：
  * 默认以**启动时刻**为基线（mtime 早于「基线 - 1s 容差」的文件判为旧文件，不误认旧产物）；
  * --newer-than <文件>：以该文件 mtime 为基线（同样加 1s 容差，容忍文件系统时间粒度）；
  * --newer-than-now：以启动时刻为基线、不加容差（只认启动之后写入的文件）；
  * --allow-existing：逃生口，接受启动前已存在的文件（跳过基线校验，打印 WARNING）。

返回码：0 = 文件出现、够大、写入已稳定（可选包含 --expect 文本）；2 = 超时；1 = 参数/基准文件错误。
"""
import argparse
import datetime
import os
import sys
import time


def _now():
    return datetime.datetime.now().strftime("%H:%M:%S")


def _fmt_ts(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%H:%M:%S")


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
    ap.add_argument("--newer-than", default="", help="要求目标文件 mtime 晚于这个基准文件（防旧文件误判，带 1s 容差）")
    ap.add_argument("--newer-than-now", action="store_true", help="要求目标文件在启动本脚本之后写入（无容差）")
    ap.add_argument("--allow-existing", action="store_true",
                    help="逃生口：接受启动前已存在的旧文件（跳过基线校验，打印 WARNING）")
    ap.add_argument("--min-size", type=int, default=0, help="文件最小字节数")
    ap.add_argument("--expect", default="", help="文件内容必须包含的文字")
    ap.add_argument("--timeout", type=float, default=1800, help="最长等待秒数（默认 1800）")
    ap.add_argument("--interval", type=float, default=5, help="轮询间隔秒数（默认 5）")
    ap.add_argument("--stable-sec", type=float, default=3, help="文件最后变化后需保持不变的秒数（默认 3）")
    ap.add_argument("--quiet", action="store_true", help="不打印每 30 秒的等待提示")
    a = ap.parse_args()

    path = os.path.abspath(a.path)
    ref_mtime = None
    tolerance = 0.0
    ref_kind = ""
    if a.newer_than:
        ref = os.path.abspath(a.newer_than)
        try:
            ref_mtime = os.stat(ref).st_mtime
        except OSError:
            print(f"[wait_file] 错误：基准文件不存在：{ref}", flush=True)
            return 1
        tolerance = 1.0
        ref_kind = f"基准文件 {ref}"
    elif a.newer_than_now:
        ref_mtime = time.time()  # 只认启动本脚本之后写入的文件
        tolerance = 0.0
        ref_kind = "启动时刻（--newer-than-now，无容差）"
    elif a.allow_existing:
        ref_mtime = None
        ref_kind = "无基线（--allow-existing）"
    else:
        ref_mtime = time.time()  # 默认基线：启动时刻
        tolerance = 1.0
        ref_kind = "启动时刻（默认基线）"

    print(f"[wait_file] 基线={ref_kind}"
          + (f" time={_fmt_ts(ref_mtime)} 容差={tolerance:.1f}s" if ref_mtime is not None else "")
          + f" 目标={path}", flush=True)
    if a.allow_existing and not a.newer_than and not a.newer_than_now:
        print("[wait_file] WARNING: 已启用 --allow-existing：跳过基线校验，启动前已存在的旧文件也会被接受；"
              "建议优先用 --newer-than <派工单/任务卡> 防旧产物误判", flush=True)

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
            if ref_mtime is not None and mtime < (ref_mtime - tolerance):
                why = (f"文件已存在但较旧（文件 mtime {_fmt_ts(mtime)} < 基线 {_fmt_ts(ref_mtime)}"
                       f" - 容差 {tolerance:.1f}s；基线={ref_kind}）"
                       + ("；确需接受旧文件请加 --allow-existing" if not a.newer_than and not a.newer_than_now else ""))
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
            size, mtime_ns = s
            print(f"[wait_file] OK {path} size={size} elapsed={time.time() - t0:.1f}s "
                  f"file_mtime={_fmt_ts(mtime_ns / 1e9)} 基线={ref_kind}"
                  + (f"@{_fmt_ts(ref_mtime)}" if ref_mtime is not None else ""), flush=True)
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
