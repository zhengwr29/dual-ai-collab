#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""边界测试：把验收闸门、超时、串单、同分等边界情况逐条验证一遍。
跑法：python tests\\test_edge.py     （全部通过会打印「边界测试 N/N 通过」）
"""
import csv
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


def check(name, cond, detail=""):
    global PASS
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL.append(name)
        print(f"  [FAIL] {name}  {detail}")


def mk_ws(root: Path, name: str) -> Path:
    ws = root / name
    rc, _ = run("init", ws)
    assert rc == 0
    return ws


def mk_brief(root: Path) -> Path:
    p = root / "brief.md"
    p.write_text("边界测试用任务说明。", encoding="utf-8")
    return p


def send(ws: Path, brief: Path, to: str = "workbuddy"):
    rc, out = run("send", ws, "--to", to, "--title", "边界测试", "--brief", brief,
                  "--columns", "密号,得分", "--key", "密号", "--min-rows", "2")
    tid = [l for l in out.splitlines() if l.startswith("[send]")][0].split()[2]
    return rc, tid


def write_out(ws: Path, tid: str, agent: str, rows, done=None):
    out = ws / "outbox" / agent / f"{tid}_result.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["密号", "得分"])
        w.writerows(rows)
    if done is not False:
        dp = ws / "outbox" / agent / f"{tid}_DONE.json"
        dp.write_text(json.dumps(done or {"task": tid, "agent": agent, "status": "ok",
                                          "rows": len(rows)}, ensure_ascii=False), encoding="utf-8")


def main():
    root = Path(tempfile.mkdtemp(prefix="dab_edge_"))
    try:
        brief = mk_brief(root)

        print("① 正常路径 + 同分比对（应无达阈值分歧，返回 0）")
        ws = mk_ws(root, "ws_ok")
        _, ta = send(ws, brief, "workbuddy")
        _, tb = send(ws, brief, "workbuddy")
        rows = [("S001", 7), ("S002", 8), ("S003", 6)]
        write_out(ws, ta, "workbuddy", rows)
        write_out(ws, tb, "workbuddy", rows)
        for tid in (ta, tb):
            rc, out = run("wait", ws, tid, "--timeout", "5", "--interval", "1", "--auto")
            check(f"wait --auto 正常验收归档 {tid}", rc == 0 and "[collect]" in out, out[-200:])
        rc, out = run("compare", ws, ta, tb, "--key", "密号", "--value", "得分", "--threshold", "2")
        check("同分比对返回 0 且无达阈值", rc == 0 and "差值≥2.0 共 0 卷" in out, out[-300:])

        print("② 缺列 / 行数不足")
        ws2 = mk_ws(root, "ws_badcol")
        _, t = send(ws2, brief)
        p = ws2 / "outbox" / "workbuddy" / f"{t}_result.csv"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("密号,分数\nS001,7\nS002,8\n", encoding="utf-8")  # 列名写错：分数≠得分
        (ws2 / "outbox" / "workbuddy" / f"{t}_DONE.json").write_text(
            json.dumps({"task": t, "agent": "workbuddy", "status": "ok", "rows": 2}), encoding="utf-8")
        rc, out = run("verify", ws2, t)
        check("表头缺必需列 → 退回", rc == 1 and "缺少必需列" in out, out[-300:])
        check("退回单生成", list((ws2 / "tasks").glob(f"{t}_退回单_*.md")), "")

        print("③ 行数不足")
        ws3 = mk_ws(root, "ws_short")
        _, t3 = send(ws3, brief)
        write_out(ws3, t3, "workbuddy", [("S001", 7)])  # 只 1 行，少于 2
        rc, out = run("verify", ws3, t3)
        check("数据行数不足 → 退回", rc == 1 and "少于要求" in out, out[-300:])

        print("④ 串单：DONE 里 task 号对不上")
        ws4 = mk_ws(root, "ws_cross")
        _, t4 = send(ws4, brief)
        write_out(ws4, t4, "workbuddy", [("S001", 7), ("S002", 8)],
                  done={"task": "T19990101-999", "agent": "workbuddy", "status": "ok", "rows": 2})
        rc, out = run("verify", ws4, t4)
        check("DONE 任务号不一致 → 退回", rc == 1 and "可能串单" in out, out[-300:])

        print("⑤ 对方报告 blocked")
        ws5 = mk_ws(root, "ws_blocked")
        _, t5 = send(ws5, brief)
        write_out(ws5, t5, "workbuddy", [("S001", 7), ("S002", 8)],
                  done={"task": t5, "agent": "workbuddy", "status": "blocked", "rows": 2,
                        "notes": "图片目录读不到"})
        rc, out = run("verify", ws5, t5)
        check("blocked → rc=5 且带原因、标记已阻塞待人工（v4.3 G-9）", rc == 5 and "图片目录读不到" in out and "已阻塞待人工" in out, out[-300:])

        print("⑥ wait 超时（对方迟迟不交卷）")
        ws6 = mk_ws(root, "ws_timeout")
        _, t6 = send(ws6, brief)
        rc, out = run("wait", ws6, t6, "--timeout", "2", "--interval", "1")
        check("等待超时返回码 2", rc == 2 and "等待超时" in out, out[-200:])

        print("⑦ 未验收就归档应被拒")
        rc, out = run("collect", ws6, t6)
        check("未通过验收 collect 被拒", rc == 1 and "先验收通过" in out, out[-200:])

        print("⑧ 参数校验：主键不在列里")
        rc, out = run("send", ws6, "--to", "workbuddy", "--title", "x", "--brief", brief,
                      "--columns", "密号,得分", "--key", "学号")
        check("主键不在 columns → 报错", rc == 1 and "不在 columns" in out, out[-200:])

        print("⑨ 数值型差异与文本型差异")
        ws7 = mk_ws(root, "ws_txt")
        _, a = send(ws7, brief, "workbuddy")
        _, b = send(ws7, brief, "workbuddy")
        write_out(ws7, a, "workbuddy", [("S001", 7), ("S002", 8)])
        write_out(ws7, b, "workbuddy", [("S001", 9), ("S002", 8)])  # S001 差 2
        for tid in (a, b):
            run("wait", ws7, tid, "--timeout", "5", "--interval", "1", "--auto")
        rc, out = run("compare", ws7, a, b, "--key", "密号", "--value", "得分", "--threshold", "2")
        check("差 2 分 → 返回 4 且列出 S001", rc == 4 and "S001" in out, out[-300:])

    finally:
        shutil.rmtree(root, ignore_errors=True)

    print(f"\n边界测试 {PASS}/{PASS + len(FAIL)} 通过" + ("" if not FAIL else f"；失败：{FAIL}"))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
