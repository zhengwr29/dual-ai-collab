#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""watch_reply.py 目录守望离线测试（造临时文件，不碰真实智能体）—— v6.0 S18 稳定复扫 + --ext/--exclude"""
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

TESTS = Path(__file__).resolve().parent
BASE = TESTS.parent
WR = BASE / "watch_reply.py"
tmp = Path(tempfile.mkdtemp(prefix="watchreply_"))
passed = failed = 0


def run(*args, timeout=15):
    r = subprocess.run([sys.executable, "-X", "utf8", str(WR), *map(str, args)],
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


# A. 启动后出现的新文件且命中关键词 → 0，打印 FOUND 与全文
dA = tmp / "A"; dA.mkdir()


def make_a():
    time.sleep(0.6)
    (dA / "WB_回复_改名.txt").write_text("审核结论：通过，P0=0", encoding="utf-8")


threading.Thread(target=make_a, daemon=True).start()
t0 = time.time()
rc, out = run(dA, "--keyword", "结论|审核", "--min-size", "10",
              "--timeout", "5", "--interval", "0.2", "--stable-sec", "0.1")
check("A1 文件名漂移+关键词命中→0 且输出全文",
      rc == 0 and "FOUND" in out and "P0=0" in out and (time.time() - t0) >= 0.5, out)

# B. --newer 基准文件：早于基准的旧回复被忽略 → 超时 2
dB = tmp / "B"; dB.mkdir()
old = dB / "old.md"
old.write_text("旧审核结论内容足够长" * 3, encoding="utf-8")
time.sleep(0.05)
ref = dB / "派工单.md"
ref.write_text("task", encoding="utf-8")
rc, out = run(dB, "--newer", ref, "--keyword", "结论", "--min-size", "10",
              "--timeout", "0.8", "--interval", "0.2", "--stable-sec", "0.05")
check("B1 旧于基准文件→超时 2", rc == 2 and "TIMEOUT" in out, out)

# C. 关键词不命中 → 2
dC = tmp / "C"; dC.mkdir()
(dC / "note.md").write_text("一些不相关的内容，长度超过十个字", encoding="utf-8")
rc, out = run(dC, "--keyword", "审核结论", "--min-size", "10",
              "--timeout", "0.7", "--interval", "0.2", "--stable-sec", "0.05")
check("C1 关键词不命中→2", rc == 2, out)

# D. 文件过小 → 2
dD = tmp / "D"; dD.mkdir()
(dD / "tiny.md").write_text("短", encoding="utf-8")
rc, out = run(dD, "--min-size", "200", "--timeout", "0.7",
              "--interval", "0.2", "--stable-sec", "0.05")
check("D1 小于 min-size→2", rc == 2, out)

# E. 非 txt/md 不扫描 → 2
dE = tmp / "E"; dE.mkdir()
(dE / "result.csv").write_text("密号,得分\n001,35\n", encoding="utf-8")
rc, out = run(dE, "--min-size", "5", "--timeout", "0.7",
              "--interval", "0.2", "--stable-sec", "0.05")
check("E1 只扫描 txt/md（csv 忽略）→2", rc == 2, out)

# F. 目录不存在 → 1
rc, out = run(tmp / "no_such_dir", "--timeout", "0.5")
check("F1 目录不存在→1", rc == 1 and "不存在" in out, out)

# G. 基准文件不存在 → 1
dG = tmp / "G"; dG.mkdir()
rc, out = run(dG, "--newer", tmp / "missing_ref.md", "--timeout", "0.5")
check("G1 基准文件不存在→1", rc == 1 and "基准文件不存在" in out, out)

# H. 无关键词时，任意够大的新 txt/md 都算（文件名漂移兜底）
dH = tmp / "H"; dH.mkdir()


def make_h():
    time.sleep(0.5)
    (dH / "随便起的名字.md").write_text("没有约定关键词但内容足够长的回复正文", encoding="utf-8")


threading.Thread(target=make_h, daemon=True).start()
rc, out = run(dH, "--min-size", "10", "--timeout", "4",
              "--interval", "0.2", "--stable-sec", "0.1")
check("H1 无关键词抓最新文件→0", rc == 0 and "FOUND" in out, out)

# I. --ext 可配置（含 .json/.csv）
dI = tmp / "I"; dI.mkdir()


def make_i():
    time.sleep(0.4)
    (dI / "result.json").write_text('{"ok": true, "note": "结果够长够长够长够长"}', encoding="utf-8")


threading.Thread(target=make_i, daemon=True).start()
rc, out = run(dI, "--ext", ".json,.csv", "--min-size", "10", "--timeout", "4",
              "--interval", "0.2", "--stable-sec", "0.1")
check("I1 --ext .json,.csv 扫到 json 文件→0", rc == 0 and "FOUND" in out and "result.json" in out, out)

# J. --exclude 排除文件名命中子串的文件
dJ = tmp / "J"; dJ.mkdir()
(dJ / "draft_审核.md").write_text("草稿版的审核结论，内容足够长足够长", encoding="utf-8")
rc, out = run(dJ, "--exclude", "draft,tmp", "--min-size", "10", "--timeout", "0.7",
              "--interval", "0.2", "--stable-sec", "0.05")
check("J1 --exclude 命中子串的文件被跳过→2", rc == 2, out)

# K. 稳定复扫：stable_sec 内出现更新的新候选 → 首候选作废，返回新候选（S18）
dK = tmp / "K"; dK.mkdir()


def make_k():
    time.sleep(0.3)
    (dK / "a_审核结论.md").write_text("第一版审核结论内容足够长足够长", encoding="utf-8")
    time.sleep(0.3)
    (dK / "b_审核结论.md").write_text("第二版审核结论内容足够长足够长", encoding="utf-8")


threading.Thread(target=make_k, daemon=True).start()
rc, out = run(dK, "--min-size", "10", "--timeout", "6",
              "--interval", "0.15", "--stable-sec", "0.8")
check("K1 stable_sec 内冒出更新的候选→复扫换候选，返回 b 而非 a",
      rc == 0 and "b_审核结论.md" in out and "第二版" in out and "第一版" not in out, out)

# L. 稳定复扫：同路径同大小但 stable_sec 内被改写（size 不变、mtime_ns 变）→ 不返回旧内容
dL = tmp / "L"; dL.mkdir()
pL = dL / "reply_审核结论.md"


def make_l():
    pL.write_text("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", encoding="utf-8")
    time.sleep(0.45)
    pL.write_text("BBBBBBBBBBBBBBBBBBBBBBBBBBBBBB", encoding="utf-8")


threading.Thread(target=make_l, daemon=True).start()
rc, out = run(dL, "--min-size", "10", "--timeout", "6",
              "--interval", "0.15", "--stable-sec", "0.8")
check("L1 同路径同大小改写（mtime_ns 变）→复扫拒绝旧内容，返回改写后文本",
      rc == 0 and "FOUND" in out and "BBBB" in out and "AAAA" not in out, out)

# M. 稳定复扫：stable_sec 内文件被追加（size 变）→ 等稳定后返回完整内容
dM = tmp / "M"; dM.mkdir()
pM = dM / "reply_审核结论.md"
pM.write_text("前半段审核结论内容……", encoding="utf-8")


def make_m():
    time.sleep(0.45)
    with open(pM, "a", encoding="utf-8") as fh:
        fh.write("后半段审核结论内容……")


threading.Thread(target=make_m, daemon=True).start()
rc, out = run(dM, "--min-size", "10", "--timeout", "6",
              "--interval", "0.15", "--stable-sec", "0.8")
check("M1 稳定窗内追加写入→等稳定后返回含后半段的完整文本",
      rc == 0 and "后半段" in out, out)

print(f"\nwatch_reply 测试：{passed} 通过 / {failed} 失败（临时目录：{tmp}）")
sys.exit(1 if failed else 0)
