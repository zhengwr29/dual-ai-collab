#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
端到端演练：用「模拟智能体」把 dab.py 全流程跑通（不碰真实 WorkBuddy）。已剔除 Loomy，只演练 WorkBuddy 两轮任务。

跑法：python tests\\run_demo.py
产出：双智能体协同\\示例_双评\\  （一个真实的演练工作区，可直接打开看）
"""
import csv
import json
import shutil
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
DAB = BASE / "dab.py"
DEMO_WS = BASE / "示例_双评"


def run(*args, expect=None, quiet=False):
    cmd = [sys.executable, str(DAB), *map(str, args)]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = (r.stdout or "") + (r.stderr or "")
    if not quiet:
        print(out.rstrip())
        print("-" * 60)
    if expect is not None:
        assert r.returncode in (expect if isinstance(expect, (tuple, list)) else (expect,)), \
            f"命令 {args} 返回 {r.returncode}，预期 {expect}\n{out}"
    return r


def brief_text(phase: str) -> str:
    return (
        "对《九年级历史第32题》共 24 份答卷做独立盲评（本轮为演练用模拟数据）。\n"
        "- 评分标准：以 v3.1 细化版口径为准；逐问给分，沾边给 1 分；须引卷面原句作证据。\n"
        "- 只依据 images/ 内原图判分，不得参考另一位智能体的结果。\n"
        f"- 轮次：{phase}；完成后把 24 行结果写入任务卡指定的结果文件。\n"
    )


def write_csv(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["密号", "得分"])
        w.writerows(rows)


def write_done(path: Path, tid: str, agent: str, rows: int, notes: str = ""):
    path.write_text(json.dumps({"task": tid, "agent": agent, "status": "ok",
                                "rows": rows, "notes": notes}, ensure_ascii=False),
                    encoding="utf-8")


def main():
    if DEMO_WS.exists():
        shutil.rmtree(DEMO_WS)

    print("=" * 20, "① 初始化工作区", "=" * 20)
    run("init", DEMO_WS, expect=0)

    brief = BASE / "示例_双评" / "任务说明_双评.md"
    DEMO_WS.mkdir(parents=True, exist_ok=True)
    brief.write_text(brief_text("第1轮"), encoding="utf-8")

    print("=" * 20, "② 豆包给 WorkBuddy 派两张任务卡（第 1 轮 / 第 2 轮复核）", "=" * 20)
    r1 = run("send", DEMO_WS, "--to", "workbuddy", "--title", "32题双评·第1轮",
             "--brief", brief, "--columns", "密号,得分", "--key", "密号",
             "--min-rows", "24", "--deadline-min", "120", expect=0)
    r2 = run("send", DEMO_WS, "--to", "workbuddy", "--title", "32题双评·第2轮复核",
             "--brief", brief, "--columns", "密号,得分", "--key", "密号",
             "--min-rows", "24", "--deadline-min", "120", expect=0)
    tid_a = [l for l in r1.stdout.splitlines() if l.startswith("[send]")][0].split()[2]
    tid_b = [l for l in r2.stdout.splitlines() if l.startswith("[send]")][0].split()[2]
    print(f"任务号：第1轮={tid_a}  第2轮={tid_b}（均派给 WorkBuddy）")
    # 已剔除 Loomy：确认 --to loomy 被明确拒绝（不建任务）
    rl = run("send", DEMO_WS, "--to", "loomy", "--title", "已剔除的Loomy", "--brief", brief, quiet=True)
    assert rl.returncode == 1 and "只能是 workbuddy" in (rl.stdout + rl.stderr), "loomy 应被拒绝"
    print("  [检查] --to loomy 已被拒绝（Loomy 支持已剔除）")

    print("=" * 20, "③ 干跑敲门：只探查通道，不真正发送", "=" * 20)
    rp = run("push", DEMO_WS, tid_a, expect=(0, 2), quiet=False)

    print("=" * 20, "④ 模拟 WorkBuddy 两轮交卷（各写结果 + DONE）", "=" * 20)
    import random
    rnd = random.Random(32)
    ids = [str(18588800 + i) for i in range(24)]
    grades_a = {k: rnd.choice([6, 7, 8, 9, 10]) for k in ids}
    grades_b = dict(grades_a)
    # 制造 3 处分歧：2 分（达阈值）、1 分、1 分
    grades_b[ids[3]] = grades_a[ids[3]] - 2
    grades_b[ids[7]] = grades_a[ids[7]] + 1
    grades_b[ids[15]] = grades_a[ids[15]] - 1

    for tid, agent, g in ((tid_a, "workbuddy", grades_a), (tid_b, "workbuddy", grades_b)):
        rows = [(k, g[k]) for k in ids]
        out_p = DEMO_WS / "outbox" / agent / f"{tid}_result.csv"
        write_csv(out_p, rows)
        write_done(DEMO_WS / "outbox" / agent / f"{tid}_DONE.json", tid, agent, len(rows),
                   "模拟数据，仅用于演练流程")
        print(f"  [模拟] {agent} 写完 {out_p.name}（{len(rows)} 行）与 DONE")

    print("=" * 20, "⑤ 轮询等交卷 → 自动验收 → 自动归档", "=" * 20)
    for tid in (tid_a, tid_b):
        run("wait", DEMO_WS, tid, "--timeout", "15", "--interval", "1", "--auto", expect=0)

    print("=" * 20, "⑥ 看板", "=" * 20)
    run("status", DEMO_WS, expect=0)

    print("=" * 20, "⑦ 两轮核对差异（阈值 2 分）", "=" * 20)
    rc = run("compare", DEMO_WS, tid_a, tid_b, "--key", "密号", "--value", "得分", "--threshold", "2", expect=(0, 4))
    assert rc.returncode == 4, "应检出 1 卷差值≥2 的分歧"

    print("=" * 20, "⑧ 失败路径：验收闸门拦下不合格交卷", "=" * 20)
    bad_ws = DEMO_WS.parent / "_临时_失败路径"
    if bad_ws.exists():
        shutil.rmtree(bad_ws)
    run("init", bad_ws, expect=0)
    rb = run("send", bad_ws, "--to", "workbuddy", "--title", "验收闸门测试",
             "--brief", brief, "--columns", "密号,得分", "--key", "密号", expect=0)
    tid_c = [l for l in rb.stdout.splitlines() if l.startswith("[send]")][0].split()[2]
    # 模拟不合格产出：DONE 里 rows 对不上 + 结果缺一行
    write_csv(bad_ws / "outbox" / "workbuddy" / f"{tid_c}_result.csv", [("18588801", 7), ("18588801", 8), ("18588802", "")])
    write_done(bad_ws / "outbox" / "workbuddy" / f"{tid_c}_DONE.json", tid_c, "workbuddy", 5)
    r = run("verify", bad_ws, tid_c, expect=1)
    assert "退回单" in r.stdout, "应生成退回单"
    # 按退回单修好再来
    write_csv(bad_ws / "outbox" / "workbuddy" / f"{tid_c}_result.csv", [("18588801", 7), ("18588802", 8)])
    write_done(bad_ws / "outbox" / "workbuddy" / f"{tid_c}_DONE.json", tid_c, "workbuddy", 2)
    run("verify", bad_ws, tid_c, expect=0)
    run("collect", bad_ws, tid_c, expect=0)
    shutil.rmtree(bad_ws)  # 临时目录用完即删

    print("=" * 20, "全部演练通过", "=" * 20)
    print(f"示例工作区保留在：{DEMO_WS}")
    print(f"比对报告：{DEMO_WS / 'shared' / f'对比_{tid_a}_{tid_b}' / '比对报告.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
