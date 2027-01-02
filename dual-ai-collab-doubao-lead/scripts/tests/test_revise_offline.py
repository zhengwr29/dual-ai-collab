#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线测试：任务中途改目标（abort / revise）—— 不碰真实智能体，只建临时工作区验证落盘事实。
跑法：python tests\\test_revise_offline.py
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
DAB = BASE / "dab.py"
PASS, FAIL = 0, []


def run(*args):
    r = subprocess.run([sys.executable, str(DAB), *map(str, args)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def check(name, cond, extra=""):
    global PASS
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL.append(name)
        print(f"  [FAIL] {name} {extra}")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="dab_revise_"))
    try:
        ws = tmp / "ws"
        brief_old = tmp / "old.md"
        brief_new = tmp / "new.md"
        brief_old.write_text("旧任务：做 A", encoding="utf-8")
        brief_new.write_text("新任务：改做 B", encoding="utf-8")

        rc, out = run("init", ws)
        check("init 成功", rc == 0, out)
        rc, out = run("send", ws, "--to", "workbuddy", "--title", "旧任务A", "--brief", brief_old,
                      "--columns", "密号,得分", "--key", "密号", "--out", "a.csv")
        check("send 旧任务成功", rc == 0 and "T" in out, out)
        st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
        old_tid = sorted(st["tasks"])[0]

        # revise（不 --stop/--live：纯离线）
        rc, out = run("revise", ws, old_tid, "--brief", brief_new, "--title", "新任务B", "--reason", "老师改口径")
        check("revise 成功", rc == 0, out)
        st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
        tids = sorted(st["tasks"])
        check("生成了新任务号", len(tids) == 2, str(tids))
        new_tid = [t for t in tids if t != old_tid][0]
        check("旧任务=aborted 且 replaced_by 指新任务", st["tasks"][old_tid]["status"] == "aborted"
              and st["tasks"][old_tid].get("replaced_by") == new_tid)
        check("新任务=dispatched 且 replaces 指旧任务", st["tasks"][new_tid]["status"] == "dispatched"
              and st["tasks"][new_tid].get("replaces") == old_tid)
        check("旧任务产出文件名前后缀沿用", st["tasks"][new_tid]["outputs"][0]["name"] == f"{new_tid}_a.csv",
              str(st["tasks"][new_tid]["outputs"][0]["name"]))
        check("生成了作废通知", (ws / "tasks" / f"{old_tid}_作废通知.md").exists())
        card = (ws / "tasks" / f"{new_tid}.md").read_text(encoding="utf-8")
        check("新卡开头写明原任务作废", "【任务变更】" in card and old_tid in card and "老师改口径" in card)
        knock = (ws / "inbox" / "workbuddy" / f"{new_tid}.md").read_text(encoding="utf-8")
        check("新派工单首行是“立即停手”", knock.startswith("【任务变更·立即停手】") and old_tid in knock)

        rc, out = run("verify", ws, old_tid)
        check("作废任务拒绝验收（rc=1）", rc == 1 and "已作废" in out, out)
        rc, out = run("wait", ws, old_tid, "--timeout", "2", "--interval", "1")
        check("wait 作废任务立即返回不空等", rc == 0 and "已作废" in out, out)
        rc, out = run("revise", ws, old_tid, "--brief", brief_new)
        check("对已作废任务再 revise 报错（rc=1）", rc == 1, out)

        # abort 单用
        rc, out = run("abort", ws, new_tid, "--reason", "不要了")
        st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
        check("abort 单用把任务标作废并写通知", rc == 0 and st["tasks"][new_tid]["status"] == "aborted"
              and (ws / "tasks" / f"{new_tid}_作废通知.md").exists(), out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n改派离线测试：{PASS} 通过 / {len(FAIL)} 失败" + ("" if not FAIL else f" -> {FAIL}"))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())