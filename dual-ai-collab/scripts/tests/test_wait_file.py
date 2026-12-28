#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wait_file.py 离线测试（不碰真实智能体）"""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TESTS = Path(__file__).resolve().parent
BASE = TESTS.parent
WF = BASE / "wait_file.py"
tmp = Path(tempfile.mkdtemp(prefix="waitfile_"))
passed = failed = 0


def run(*args, timeout=15):
    r = subprocess.run([sys.executable, "-X", "utf8", str(WF), *map(str, args)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  [通过] {name}")
    else:
        failed += 1
        print(f"  [失败] {name} :: {detail}")


# A. 已存在文件（稳定后返回 0）
f = tmp / "exists.md"
f.write_text("done", encoding="utf-8")
rc, out = run(f, "--stable-sec", "0.2", "--timeout", "3")
check("A1 已存在文件→0 且输出 OK", rc == 0 and "[wait_file] OK" in out, out)

# B. 等待新文件出现
f2 = tmp / "later.md"


def make_later():
    time.sleep(0.7)
    f2.write_text("审核意见 P0=1", encoding="utf-8")


import threading
threading.Thread(target=make_later, daemon=True).start()
t0 = time.time()
rc, out = run(f2, "--stable-sec", "0.2", "--interval", "0.2", "--timeout", "5")
check("B1 等待新文件出现→0", rc == 0 and (time.time() - t0) >= 0.5, out)

# C. --newer-than 拒绝旧文件，更新后才通过
stale = tmp / "review.md"
stale.write_text("old review", encoding="utf-8")
time.sleep(0.05)
task = tmp / "task.md"
task.write_text("task", encoding="utf-8")
rc, out = run(stale, "--newer-than", task, "--stable-sec", "0.1", "--timeout", "0.8", "--interval", "0.2", "--quiet")
check("C1 旧文件被 --newer-than 判为不合格→超时 2", rc == 2 and "较旧" in out, out)


def rewrite_later():
    time.sleep(0.8)
    stale.write_text("new review P0=0", encoding="utf-8")


threading.Thread(target=rewrite_later, daemon=True).start()
rc, out = run(stale, "--newer-than", task, "--stable-sec", "0.2", "--timeout", "4", "--interval", "0.2", "--quiet")
check("C2 基准文件之后重写→0", rc == 0 and "[wait_file] OK" in out, out)

# D. --newer-than-now：启动前旧文件不算
old_now = tmp / "old_now.md"
old_now.write_text("old", encoding="utf-8")
time.sleep(0.1)
rc, out = run(old_now, "--newer-than-now", "--stable-sec", "0.1", "--timeout", "0.8", "--interval", "0.2", "--quiet")
check("D1 启动前旧文件被 --newer-than-now 拒绝→2", rc == 2, out)

# E. --min-size
small = tmp / "small.md"
small.write_text("abc", encoding="utf-8")
rc, out = run(small, "--min-size", "100", "--stable-sec", "0.1", "--timeout", "0.8", "--interval", "0.2", "--quiet")
check("E1 文件过小→2 且提示过小", rc == 2 and "过小" in out, out)

# F. --expect
exp = tmp / "expect.md"
exp.write_text("无结论", encoding="utf-8")


def finish_expect():
    time.sleep(0.8)
    exp.write_text("结论：需返修 P0=3", encoding="utf-8")


threading.Thread(target=finish_expect, daemon=True).start()
rc, out = run(exp, "--expect", "结论", "--stable-sec", "0.2", "--timeout", "4", "--interval", "0.2", "--quiet")
check("F1 --expect 命中→0", rc == 0 and "已匹配" in out, out)

# G. 超时 2
rc, out = run(tmp / "never.md", "--timeout", "0.6", "--interval", "0.2", "--quiet")
check("G1 文件一直不出现→2 且打印原因", rc == 2 and "TIMEOUT" in out and "文件未出现" in out, out)

# H. 基准文件不存在→1
rc, out = run(f, "--newer-than", tmp / "no_such_ref.md", "--timeout", "1", "--quiet")
check("H1 基准文件不存在→1", rc == 1 and "基准文件不存在" in out, out)

# I. 每 30 秒等待提示（不静默）
rc, out = run(tmp / "never2.md", "--timeout", "0.6", "--interval", "0.2")
check("I1 非 quiet 会打印等待提示", "[wait_file] 等待" in out, out)

print(f"\nwait_file 测试：{passed} 通过 / {failed} 失败（临时目录：{tmp}）")
sys.exit(1 if failed else 0)