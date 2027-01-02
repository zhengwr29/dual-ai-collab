#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_wlb_offline.py —— wb-lead-collab 离线回归（不碰真实窗口/真实豆包）。

覆盖：init/send 落盘、消息箱方向（assign→to_doubao；say/ask→to_workbuddy 由豆包写）、
模拟豆包交卷 → wait --auto 全链路（verify+collect）、CSV/text/md 验收口径、
退回单+DONE 指纹防重放、blocked→rc5、compare、abort/revise、report 校验、knock 干跑、版本一致。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent
PY = sys.executable


def _cdp_online() -> bool:
    """探测豆包 CDP 通道是否在线（DAB_DOUBAO_PORT，默认 9222）。"""
    import os
    import socket
    import urllib.request
    p = int(os.environ.get("DAB_DOUBAO_PORT", "9222"))
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{p}/json/version", timeout=1.5):
            return True
    except Exception:  # noqa: BLE001
        return False
FAILS: list[str] = []
PASSES = [0]


def run(args, rc=0, contains="", not_contains="", stdin=None, label=""):
    r = subprocess.run([PY, "-X", "utf8", str(SCRIPTS / args[0]), *args[1:]],
                       capture_output=True, text=True, encoding="utf-8", input=stdin, timeout=120)
    out = (r.stdout or "") + (r.stderr or "")
    if r.returncode != rc:
        FAILS.append(f"[{label or ' '.join(args[:2])}] rc={r.returncode} 期望 {rc}\n--- 输出 ---\n{out[-1500:]}")
        return out
    if contains and contains not in out:
        FAILS.append(f"[{label or ' '.join(args[:2])}] 输出缺少 {contains!r}\n--- 输出 ---\n{out[-1500:]}")
    if not_contains and not_contains in out:
        FAILS.append(f"[{label or ' '.join(args[:2])}] 输出不应含 {not_contains!r}\n--- 输出 ---\n{out[-1500:]}")
    if not any(x.startswith(f"[{label}] rc") or "缺少" in x or "不应含" in x for x in FAILS):
        PASSES[0] += 1
    return out


def check(cond, label, detail=""):
    if cond:
        PASSES[0] += 1
    else:
        FAILS.append(f"[{label}] {detail}")


def write_ws_brief(ws: Path, name: str, text: str) -> Path:
    p = ws / f"_{name}.md"
    p.write_text(text, encoding="utf-8")
    return p


def setup_ws() -> Path:
    ws = Path(tempfile.mkdtemp(prefix="wlb_test_"))
    run(["wlb.py", "init", str(ws)], rc=0, contains="新建完成", label="init")
    return ws


def fake_doubao_done(ws: Path, tid: str, rows=3, status="ok", agent="doubao", task=None, notes="测试完成"):
    st = json.loads((ws / "state.json").read_text(encoding="utf-8-sig"))
    t = st["tasks"][tid]
    out_p = ws / t["outputs"][0]["path"]
    kind = t["outputs"][0]["kind"]
    if kind == "csv":
        cols = t["outputs"][0]["required_columns"]
        key = t["outputs"][0]["key"]
        lines = [",".join(cols)]
        for i in range(rows):
            vals = [f"K{i}" if c == key else str(100 - i) for c in cols]
            lines.append(",".join(vals))
        out_p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    else:
        out_p.write_text("\n".join(f"第{i}行 内容足够长的内容内容内容内容" for i in range(rows)) + "\n", encoding="utf-8")
    done_p = ws / t["done_file"]
    done_p.write_text(json.dumps({"task": task or tid, "agent": agent, "status": status,
                                  "rows": rows, "notes": notes}, ensure_ascii=False), encoding="utf-8")
    # 模拟执行方报进度
    (ws / "报告箱").mkdir(exist_ok=True)
    with (ws / "报告箱" / "report.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"agent": "doubao", "task": tid, "pct": 100, "stage": "done",
                            "text": "完成", "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}, ensure_ascii=False) + "\n")


def main():
    print("=" * 60)
    print("wb-lead-collab 离线回归")
    print("=" * 60)

    # ---- A. 版本与编译
    run(["version.py"], rc=0, contains="wb-lead-collab v", label="A1-version")
    for f in ("wlb.py", "knock.py", "sub.py", "msgbox.py", "wait_file.py", "watch_reply.py"):
        r = subprocess.run([PY, "-m", "py_compile", str(SCRIPTS / f)], capture_output=True, text=True)
        check(r.returncode == 0, f"A2-compile-{f}", r.stderr[-500:])
    run(["wlb.py", "--version"], rc=0, contains="wb-lead-collab v1.0.2", label="A3-wlb-ver")
    run(["knock.py", "--version"], rc=0, contains="wb-lead-collab", label="A4-knock-ver")
    run(["sub.py", "--version"], rc=0, contains="wb-lead-collab", label="A5-sub-ver")

    # ---- B. init / send / knock 干跑 / 消息箱方向
    ws = setup_ws()
    brief = write_ws_brief(ws, "brief", "统计输入目录下所有文件，输出密号与得分。")
    out = run(["wlb.py", "send", str(ws), "--title", "测试任务一", "--brief", str(brief),
               "--out", "result.csv", "--columns", "密号,得分", "--key", "密号", "--min-rows", "2"],
              rc=0, contains="已建任务 T", label="B1-send")
    tid = [ln for ln in out.splitlines() if "已建任务" in ln][0].split()[2]
    check((ws / "tasks" / f"{tid}.md").exists(), "B2-card", "任务卡缺失")
    check((ws / "inbox" / "doubao" / f"{tid}.md").exists(), "B3-inbox", "派工单缺失")
    check((ws / "消息箱" / "to_doubao.jsonl").exists(), "B4-assign-box", "assign 未记入 to_doubao")
    box_lines = (ws / "消息箱" / "to_doubao.jsonl").read_text(encoding="utf-8").strip().splitlines()
    m0 = json.loads(box_lines[0])
    check(m0.get("type") == "assign" and m0.get("from") == "workbuddy" and m0.get("to") == "doubao",
          "B5-assign-fields", f"assign 字段异常：{m0}")

    run(["wlb.py", "knock", str(ws), tid], rc=0, contains="干跑（未发送）", label="B6-knock-dry")
    # CDP 在线时 --live 会真发消息进豆包，故仅在离线时验证降级路径
    if not _cdp_online():
        run(["wlb.py", "knock", str(ws), tid, "--live"], rc=2, contains="降级路径",
            label="B7-knock-live-offline")  # CDP 不在线 → 降级指引 rc=2
    else:
        check(True, "B7-knock-live-offline", "跳过（CDP 在线，避免真发测试消息进豆包）")

    run(["wlb.py", "status", str(ws)], rc=0, contains="dispatched", label="B8-status")
    run(["wlb.py", "board", str(ws)], rc=0, contains="尚无进度报告", label="B9-board-warn")

    # ---- B7b. escort 催办路径 mock：_knock_send(ws, nudge) 签名回归（曾漏传 ws 崩溃）
    import argparse as _ap
    sys.path.insert(0, str(SCRIPTS))
    import wlb as _wlb
    _calls = []
    _orig_send = _wlb._knock_send
    _wlb._knock_send = lambda *a, **k: (_calls.append(a), (True, "mock"))[-1]
    try:
        _wlb.cmd_escort(_ap.Namespace(ws=str(ws), tid=tid, timeout=6, interval=2, max_nudges=1,
                                      stuck_sec=3, expect_sha256=""))
        check(len(_calls) >= 1, "B7b-escort-nudge", "护航未触发催办（mock 环境应至少催 1 次）")
        check(all(len(c) >= 2 and Path(str(c[0])).resolve() == ws.resolve() for c in _calls),
              "B7b-escort-nudge-sig", f"催办调用签名缺 ws：{_calls}")
    except TypeError as e:
        check(False, "B7b-escort-nudge-sig", f"催办抛 TypeError（签名回归）：{e}")
    finally:
        _wlb._knock_send = _orig_send

    # ---- C. 主控消息箱：msg 空 → 豆包 say → msg 可见 → ack
    run(["wlb.py", "msg", str(ws)], rc=0, contains="没有未处理消息", label="C1-msg-empty")
    run(["sub.py", "say", str(ws), "--task", tid, "--type", "risk", "--text", "输入目录缺列X", "--urgency", "urgent"],
        rc=0, contains="已写入 to_workbuddy", label="C2-say")
    check((ws / "消息箱" / "to_workbuddy.jsonl").exists(), "C3-wb-box", "to_workbuddy 未创建")
    out = run(["wlb.py", "msg", str(ws)], rc=0, contains="risk", label="C4-msg-see")
    check("URGENT" in out, "C5-urgent-flag", "urgent 标记缺失")
    check((ws / "消息箱" / "URGENT").exists(), "C6-urgent-file", "URGENT 文件未由豆包写入")
    run(["wlb.py", "msg", str(ws), "--ack"], rc=0, label="C7-msg-ack")
    run(["wlb.py", "msg", str(ws)], rc=0, contains="没有未处理消息", label="C8-msg-consumed")

    # ---- D. 模拟豆包交卷 → wait --auto 全链路（verify+collect）
    fake_doubao_done(ws, tid, rows=3)
    run(["wlb.py", "wait", str(ws), tid, "--timeout", "20", "--interval", "1", "--auto"],
        rc=0, contains="已归档", label="D1-wait-auto")
    arch = ws / "shared" / tid
    check((arch / "manifest.json").exists(), "D2-manifest", "manifest 缺失")
    check((arch / "验收摘要.md").exists(), "D3-summary", "验收摘要缺失")
    mf = json.loads((arch / "manifest.json").read_text(encoding="utf-8"))
    check(mf["files"] and mf["files"][0]["source_encoding"] == "utf-8", "D4-encoding", str(mf))
    run(["wlb.py", "status", str(ws)], rc=0, contains="collected", label="D5-collected")
    run(["wlb.py", "verify", str(ws), tid], rc=0, contains="已归档", label="D6-reverify-idempotent")
    run(["wlb.py", "collect", str(ws), tid], rc=0, contains="已归档", label="D7-collect-idempotent")

    # ---- E. CSV 验收失败 → 退回单 + 指纹防重放
    ws2 = setup_ws()
    brief2 = write_ws_brief(ws2, "b", "统计。")
    out = run(["wlb.py", "send", str(ws2), "--title", "失败任务", "--brief", str(brief2),
               "--columns", "密号,得分", "--key", "密号", "--min-rows", "5"], rc=0, label="E1-send2")
    tid2 = [ln for ln in out.splitlines() if "已建任务" in ln][0].split()[2]
    fake_doubao_done(ws2, tid2, rows=2)  # 行数不足
    run(["wlb.py", "verify", str(ws2), tid2], rc=1, contains="少于要求", label="E2-verify-fail")
    check(list((ws2 / "tasks").glob(f"{tid2}_退回单_*.md")), "E3-return-sheet", "退回单缺失")
    run(["wlb.py", "wait", str(ws2), tid2, "--timeout", "5", "--interval", "1", "--auto"],
        rc=2, label="E4-wait-not-rerun")  # DONE 未重写：不重复触发验收
    # 重写 DONE → 再次触发
    time.sleep(0.02)
    fake_doubao_done(ws2, tid2, rows=6, notes="返工后")
    run(["wlb.py", "verify", str(ws2), tid2], rc=0, contains="验收通过", label="E5-verify-pass")
    run(["wlb.py", "collect", str(ws2), tid2], rc=0, label="E6-collect")

    # ---- F. text/md 口径 + expect
    ws3 = setup_ws()
    brief3 = write_ws_brief(ws3, "b", "写分析报告。")
    out = run(["wlb.py", "send", str(ws3), "--title", "md任务", "--brief", str(brief3),
               "--out", "result.md", "--out-kind", "md", "--min-bytes", "500", "--min-rows", "3",
               "--expect", "结论"], rc=0, label="F1-send-md")
    tid3 = [ln for ln in out.splitlines() if "已建任务" in ln][0].split()[2]
    st3 = json.loads((ws3 / "state.json").read_text(encoding="utf-8-sig"))
    out_p = ws3 / st3["tasks"][tid3]["outputs"][0]["path"]
    out_p.write_text("太短", encoding="utf-8")
    done_p = ws3 / st3["tasks"][tid3]["done_file"]
    done_p.write_text(json.dumps({"task": tid3, "agent": "doubao", "status": "ok", "rows": 1, "notes": ""}, ensure_ascii=False), encoding="utf-8")
    run(["wlb.py", "verify", str(ws3), tid3], rc=1, contains="字节", label="F2-md-too-short")
    out_p.write_text("这是一段足够长的分析。\n第二行。\n第三行。\n最终结论：一切正常。\n" * 10, encoding="utf-8")
    done_p.write_text(json.dumps({"task": tid3, "agent": "doubao", "status": "ok", "rows": 40, "notes": ""}, ensure_ascii=False), encoding="utf-8")
    run(["wlb.py", "verify", str(ws3), tid3], rc=0, label="F3-md-pass")
    run(["wlb.py", "collect", str(ws3), tid3], rc=0, label="F4-md-collect")

    # ---- G. blocked → rc5 + 阻塞说明
    ws4 = setup_ws()
    brief4 = write_ws_brief(ws4, "b", "做不了。")
    out = run(["wlb.py", "send", str(ws4), "--title", "阻塞任务", "--brief", str(brief4),
               "--columns", "A", "--key", "A"], rc=0, label="G1-send4")
    tid4 = [ln for ln in out.splitlines() if "已建任务" in ln][0].split()[2]
    fake_doubao_done(ws4, tid4, status="blocked", notes="输入缺失，需要人工提供")
    run(["wlb.py", "verify", str(ws4), tid4], rc=5, contains="blocked", label="G2-blocked")
    check((ws4 / "tasks" / f"{tid4}_阻塞说明.md").exists(), "G3-block-note", "阻塞说明缺失")
    run(["wlb.py", "wait", str(ws4), tid4, "--timeout", "3"], rc=5, label="G4-wait-blocked")

    # ---- H. compare（双评比对）
    out = run(["wlb.py", "send", str(ws4), "--title", "双评A", "--brief", str(brief4),
               "--columns", "密号,得分", "--key", "密号", "--min-rows", "1"], rc=0, label="H1-send-a")
    ta = [ln for ln in out.splitlines() if "已建任务" in ln][0].split()[2]
    out = run(["wlb.py", "send", str(ws4), "--title", "双评B", "--brief", str(brief4),
               "--columns", "密号,得分", "--key", "密号", "--min-rows", "1"], rc=0, label="H2-send-b")
    tb = [ln for ln in out.splitlines() if "已建任务" in ln][0].split()[2]
    st4 = json.loads((ws4 / "state.json").read_text(encoding="utf-8-sig"))
    for t, score_b in ((ta, None), (tb, None)):
        p = ws4 / st4["tasks"][t]["outputs"][0]["path"]
        p.write_text("密号,得分\nK1,90\nK2,80\nK3,70\n", encoding="utf-8" if t == ta else "utf-8")
    (ws4 / st4["tasks"][tb]["outputs"][0]["path"]).write_text("密号,得分\nK1,90\nK2,75\nK3,70\n", encoding="utf-8")
    for t in (ta, tb):
        (ws4 / st4["tasks"][t]["done_file"]).write_text(
            json.dumps({"task": t, "agent": "doubao", "status": "ok", "rows": 3, "notes": ""}, ensure_ascii=False), encoding="utf-8")
    run(["wlb.py", "verify", str(ws4), ta], rc=0, label="H3-verify-a")
    run(["wlb.py", "verify", str(ws4), tb], rc=0, label="H4-verify-b")
    run(["wlb.py", "collect", str(ws4), ta], rc=0, label="H5-collect-a")
    run(["wlb.py", "collect", str(ws4), tb], rc=0, label="H6-collect-b")
    run(["wlb.py", "compare", str(ws4), ta, tb, "--key", "密号", "--value", "得分", "--threshold", "1"],
        rc=4, contains="分歧 1 条", label="H7-compare-diff")
    check((ws4 / "shared" / f"对比_{ta}_{tb}" / "分歧清单.csv").exists(), "H8-compare-out", "分歧清单缺失")

    # ---- I. 消息箱问答闭环：sub ask → wlb msg → wlb answer → sub ask 收到
    ws5 = setup_ws()
    brief5 = write_ws_brief(ws5, "b", "问答测试。")
    out = run(["wlb.py", "send", str(ws5), "--title", "问答任务", "--brief", str(brief5),
               "--columns", "A", "--key", "A"], rc=0, label="I1-send5")
    tid5 = [ln for ln in out.splitlines() if "已建任务" in ln][0].split()[2]
    # 后台先起 ask（阻塞 30s），主控 2s 后 answer
    import threading
    res_holder = {}
    def _ask():
        res_holder["r"] = subprocess.run(
            [PY, "-X", "utf8", str(SCRIPTS / "sub.py"), "ask", str(ws5), "--task", tid5,
             "--text", "选A还是B？", "--options", "A|B", "--default", "A", "--timeout", "30"],
            capture_output=True, text=True, encoding="utf-8", timeout=60)
    th = threading.Thread(target=_ask, daemon=True)
    th.start()
    time.sleep(2.5)
    out = run(["wlb.py", "msg", str(ws5), "--task", tid5], rc=0, contains="ask", label="I2-msg-ask")
    ask_id = ""
    import re as _re
    _m3 = _re.search(r"\[ask\]\s+(DB-\S+)", out)
    if _m3:
        ask_id = _m3.group(1)
    check(bool(ask_id), "I3-ask-id", f"未取到 ask_id\n{out}")
    run(["wlb.py", "answer", str(ws5), ask_id, "选 B"], rc=0, label="I4-answer")
    th.join(timeout=30)
    ao = res_holder.get("r")
    check(ao is not None and ao.returncode == 0, "I5-ask-rc", f"ask rc={getattr(ao, 'returncode', '?')} {getattr(ao, 'stderr', '')[-300:]}")
    aj = {}
    try:
        aj = json.loads((ao.stdout or "").strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        pass
    check(aj.get("answered") is True and aj.get("answer_text") == "选 B", "I6-ask-json", str(aj))
    run(["wlb.py", "answer", str(ws5), ask_id, "再答一次"], rc=1, label="I7-answer-dup")

    # ---- J. ask 超时默认继续 / blocked
    r = subprocess.run([PY, "-X", "utf8", str(SCRIPTS / "sub.py"), "ask", str(ws5), "--task", tid5,
                        "--text", "第二个问题", "--default", "继续", "--timeout", "2"],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    check(r.returncode == 0 and '"used_default": true' in (r.stdout or ""), "J1-ask-timeout-default",
          f"rc={r.returncode} out={r.stdout[-300:]}")
    ws6 = setup_ws()
    brief6 = write_ws_brief(ws6, "b", "阻塞问答。")
    out = run(["wlb.py", "send", str(ws6), "--title", "阻塞问答", "--brief", str(brief6),
               "--columns", "A", "--key", "A"], rc=0, label="J2-send6")
    tid6 = [ln for ln in out.splitlines() if "已建任务" in ln][0].split()[2]
    r = subprocess.run([PY, "-X", "utf8", str(SCRIPTS / "sub.py"), "ask", str(ws6), "--task", tid6,
                        "--text", "没有默认值的问题", "--timeout", "2", "--on-timeout", "blocked"],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    check(r.returncode == 3, "J3-ask-blocked-rc", f"rc={r.returncode}")
    run(["wlb.py", "verify", str(ws6), tid6], rc=5, label="J4-blocked-verify")

    # ---- K. report 校验（pct 越界夹取 / 非数字报错 / stage 非法）
    run(["sub.py", "report", str(ws6), tid6, "--pct", "150", "--stage", "read", "--text", "x"],
        rc=0, contains="夹取", label="K1-pct-clamp")
    run(["sub.py", "report", str(ws6), tid6, "--pct", "abc", "--stage", "read"], rc=1, label="K2-pct-nan")
    r = subprocess.run([PY, "-X", "utf8", str(SCRIPTS / "sub.py"), "report", str(ws6), tid6,
                        "--pct", "50", "--stage", "walking"], capture_output=True, text=True, encoding="utf-8")
    check(r.returncode == 2, "K3-stage-bad", f"rc={r.returncode}（argparse choices 拒绝应为 2）")
    run(["wlb.py", "board", str(ws6)], rc=0, contains="pct=100", label="K4-board-report")

    # ---- L. abort / revise
    run(["wlb.py", "abort", str(ws6), tid6, "--reason", "口径变了"], rc=0, contains="已作废", label="L1-abort")
    check("stop" in (ws6 / "消息箱" / "to_doubao.jsonl").read_text(encoding="utf-8"), "L2-stop-msg", "stop 未记")
    brief_r = write_ws_brief(ws6, "b2", "新口径说明。")
    run(["wlb.py", "revise", str(ws6), tid6, "--brief", str(brief_r), "--reason", "换口径"],
        rc=0, contains="新任务 T", label="L3-revise")
    st6 = json.loads((ws6 / "state.json").read_text(encoding="utf-8-sig"))
    check(st6["tasks"][tid6].get("replaced_by", ""), "L4-replaced-by", "replaced_by 缺失")

    # ---- M. doctor（CDP 不在线也应正常给出信息）
    run(["wlb.py", "doctor"], rc=0, contains="文件协议随时可用", label="M1-doctor")

    # ---- N. 模型切换（离线单测：归一化/匹配/auto 排序/触发器后缀/锁/静默回读）+ 隐藏编辑器真因固化
    import knock as _knock
    import os as _os
    check(_knock._model_norm("DeepSeek-V4.1  flash") == _knock._model_norm("deepseek v4.1 flash"),
          "N1-norm-hyphen", "连字符/大小写归一化不一致")
    check(_knock._model_norm("ＧＬＭ　５．４") == "glm 5.4", "N2-norm-nfkc", _knock._model_norm("ＧＬＭ　５．４"))
    _items = [{"name": "自动", "rate": "", "i": 0}, {"name": "DeepSeek V4.1 Flash", "rate": "0.01x", "i": 2},
              {"name": "Kimi K3.1 Pro 高速", "rate": "1.44x", "i": 6}, {"name": "Kimi K3.1 Pro", "rate": "0.95x", "i": 7},
              {"name": "GLM 5.4", "rate": "0.80x", "i": 9}]
    a, h = _knock._model_match("deepseek-v4.1 flash", _items)
    check(a == "exact" and h["name"] == "DeepSeek V4.1 Flash", "N3-match-exact-norm", f"{a} {h}")
    a, h = _knock._model_match("Kimi", _items)
    check(a == "multi" and len(h) == 2, "N4-match-multi", f"{a} {h}")
    a, h = _knock._model_match("自动", _items)
    check(a == "exact" and h["name"] == "自动", "N5-match-auto-exact", f"{a} {h}")
    a, h = _knock._model_match("自", _items)
    check(a == "none", "N6-match-auto-no-substr", f"{a} {h}")
    _rank = _knock._model_auto_rank([{"name": "自动", "rate": "", "i": 0}, {"name": "无名", "rate": "", "i": 1},
                                     {"name": "GLM 5.3 Flash", "rate": "0.01x", "i": 5},
                                     {"name": "豆包 2.1 Lite", "rate": "0.01x", "i": 3},
                                     {"name": "DeepSeek V4.1 Flash", "rate": "0.01x", "i": 2},
                                     {"name": "Kimi K3.2 Flash", "rate": "0.08x", "i": 6}])
    check([x["name"] for x in _rank] == ["DeepSeek V4.1 Flash", "GLM 5.3 Flash", "豆包 2.1 Lite", "Kimi K3.2 Flash"],
          "N7-auto-rank", str([x["name"] for x in _rank]))
    check(_knock._split_trigger("DeepSeek V4.1 Flash 高") == ("DeepSeek V4.1 Flash", "高"), "N8-split-effort", "")
    check(_knock._split_trigger("豆包 2.1 Lite 自动") == ("豆包 2.1 Lite", "自动"), "N8b-split-auto", "")
    check(_knock._model_trigger_matches("Kimi K3.1 Pro 高速 高", "Kimi K3.1 Pro 高速"), "N8c-match-fast", "")
    check(not _knock._model_trigger_matches("Kimi K3.1 Pro 高速 高", "Kimi K3.1 Pro"), "N8d-no-prefix-match", "")
    check(_knock._model_rate("0.01x") == 0.01 and _knock._model_rate("无倍率") is None, "N9-rate-parse", "")
    check(_knock._model_rate("1.44x") == 1.44 and _knock._model_rate("0.05倍") == 0.05, "N9b-rate-parse2", "")
    # 会话守卫 fail-closed：不带 --chat/--conv-id → rc=2（不触达 CDP）
    run(["knock.py", "model", "get"], rc=2, contains="未指定会话", label="N10-model-get-guard")
    run(["knock.py", "model", "set", "GLM 5.4"], rc=2, contains="未指定会话", label="N11-model-set-guard")
    # 单飞锁：新鲜锁冲突、释放、陈旧锁(>120s)回收
    _orig_lock = _knock.MODEL_LOCK
    _lock_dir = Path(tempfile.mkdtemp(prefix="wlb_lock_"))
    _knock.MODEL_LOCK = _lock_dir / "model_switch.lock"
    try:
        ok1, _ = _knock._model_lock_acquire()
        ok2, why2 = _knock._model_lock_acquire()
        check(ok1 and not ok2 and "另一进程" in why2, "N12-lock-conflict", f"{ok1} {ok2} {why2}")
        _knock._model_lock_release()
        check(not _knock.MODEL_LOCK.exists(), "N12b-lock-release", "锁未释放")
        _knock.MODEL_LOCK.write_text('{"pid": 999999}', encoding="utf-8")
        old = time.time() - _knock.MODEL_LOCK_STALE_SECS - 10
        _os.utime(_knock.MODEL_LOCK, (old, old))
        ok3, _ = _knock._model_lock_acquire()
        check(ok3, "N12c-lock-stale-reclaim", "陈旧锁未回收")
        _knock._model_lock_release()
    finally:
        _knock.MODEL_LOCK = _orig_lock
        shutil.rmtree(_lock_dir, ignore_errors=True)
    # 本次真因固化：隐藏零尺寸编辑器不得被草稿保护/清空校验选中；旧校准文件 TEXTAREA 要回退 contenteditable
    for nm, js in (("send", _knock._SEND_JS_TMPL), ("composer_left", _knock.COMPOSER_LEFT_JS), ("reclick", _knock.RECLICK_JS)):
        check("r.height > 0" in js and "r.width > 0" in js, f"N13-dim-check-{nm}", f"{nm} JS 缺尺寸过滤")
    check("isContentEditable" in _knock.COMPOSER_LEFT_JS and "isContentEditable" in _knock._SEND_JS_TMPL,
          "N13b-prefer-ce", "未优先取 contenteditable")
    check("ownLeftover" in _knock._SEND_JS_TMPL, "N13c-own-leftover", "缺「自己的残留可续发」逻辑")
    _js_old = _knock._send_js("hello", {"editor": {"tag": "TEXTAREA", "rect": [833, 0]}}, "")
    check('contenteditable=\\"true\\"' in _js_old, "N14-legacy-textarea-fallback", "旧 TEXTAREA 校准未回退 contenteditable")
    _js_new = _knock._send_js("hello", {"editor": {"tag": "DIV", "cls": "tiptap ProseMirror", "rect": [802, 22]}}, "")
    check('"div.tiptap"' in _js_new, "N14b-tiptap-selector", "未使用 div.tiptap")

    class _FakeC:
        def __init__(self, states):
            self.calls = []
            self.states = list(states)

        def call(self, method, **params):
            self.calls.append((method, params))
            return {}

        def ev(self, js, await_promise=False):
            if "scrollIntoView" in js:
                return json.dumps({"ok": True})
            if "elementFromPoint" in js:
                return json.dumps({"ok": True, "cx": 10, "cy": 20})
            st = self.states.pop(0) if self.states else {"ok": True, "triggerText": "目标模型 高", "menuOpen": False, "items": []}
            return json.dumps(st)

    _fc = _FakeC([])
    _knock._cdp_key_esc(_fc)
    check([c[0] for c in _fc.calls] == ["Input.dispatchKeyEvent", "Input.dispatchKeyEvent"]
          and _fc.calls[0][1].get("type") == "rawKeyDown" and _fc.calls[0][1].get("key") == "Escape",
          "N15-esc-real-key", str(_fc.calls))
    # 点击耗时 > 回读窗口时，回读计时必须从点击完成后起算（曾导致真实切换后误报 rc=7）
    _fc2 = _FakeC([{"ok": True, "triggerText": "目标模型 高", "menuOpen": False, "items": []}])
    _orig_click = _knock._cdp_click
    _n1 = {"n": 0}

    def _slow_click(c, x, y):
        _n1["n"] += 1
        time.sleep(1.6)

    _knock._cdp_click = _slow_click
    try:
        rb, _el = _knock._model_click_item(_fc2, "目标模型")
        check(rb == "目标模型 高" and _n1["n"] == 1, "N16-readback-after-slow-click", f"rb={rb!r} clicks={_n1['n']}")
    except Exception as e:  # noqa: BLE001
        check(False, "N16-readback-after-slow-click", f"{type(e).__name__}: {e}")
    finally:
        _knock._cdp_click = _orig_click
    # 回读不一致 → rc=7 且只点一次（绝不二次点击）
    _fc3 = _FakeC([])
    _n2 = {"n": 0}

    def _fast_click(c, x, y):
        _n2["n"] += 1

    _knock._cdp_click = _fast_click
    try:
        try:
            _knock._model_click_item(_fc3, "别的模型")
            check(False, "N17-readback-mismatch-rc7", "应抛 ModelError(7)")
        except _knock.ModelError as e:
            check(e.rc == 7 and _n2["n"] == 1, "N17-readback-mismatch-rc7", f"rc={e.rc} clicks={_n2['n']}")
    finally:
        _knock._cdp_click = _orig_click
    check('data-testid="chat_input_action_model"' in _knock.MODEL_STATE_JS and
          'data-testid="model-menu-v4"' in _knock.MODEL_STATE_JS, "N18-anchor-testid", "模型锚点选择器缺失")
    check("elementFromPoint" in _knock.MODEL_POINT_JS and "scrollIntoView" in _knock.MODEL_SCROLL_JS,
          "N18b-hit-and-scroll", "命中/滚动检查缺失")
    # set 自动 → rc=7 明确拒绝（不连 CDP、不点菜单）
    _ns_auto = _ap.Namespace(name="自动", max_rate=0.1, allow_paid=True, unsafe_busy=False, as_json=False)
    check(_knock._model_do_set(_ns_auto, {"webSocketDebuggerUrl": "ws://127.0.0.1:9/none"}) == 7,
          "N19-set-auto-rejected", "set 自动 应被拒绝 rc=7")
    # 回读期间会话被切走 → rc=7（不当作成功）
    _fc4 = _FakeC([{"ok": True, "conv": "111", "triggerText": "甲 高", "menuOpen": True, "items": []},
                   {"ok": True, "conv": "222", "triggerText": "目标模型 高", "menuOpen": False, "items": []}])
    _knock._cdp_click = _fast_click
    try:
        try:
            _knock._model_click_item(_fc4, "目标模型")
            check(False, "N20-conv-switched-rc7", "会话被切走应抛 ModelError(7)")
        except _knock.ModelError as e:
            check(e.rc == 7 and "会话" in str(e), "N20-conv-switched-rc7", f"rc={e.rc} {e}")
    finally:
        _knock._cdp_click = _orig_click

    # ---- O：会话管理 chat（页面状态机 / 锚点 / switch 原子性 / newchat 锚点） ----
    _cl = _knock._chat_classify
    check(_cl({"ed": 1, "conv": "123", "modal": 0, "busy": False}).get("stage") == "ready"
          and _cl({"ed": 1, "conv": "123", "modal": 0}).get("ok") is True, "O1-ready", "ed+conv 应判 ready")
    _c_home = _cl({"ed": 1, "conv": "", "modal": 0})
    check(_c_home.get("stage") == "home" and _c_home.get("ok") is False, "O2-home", f"无 conv 应判 home：{_c_home}")
    check(_cl({"ed": 0, "conv": "123", "modal": 0}).get("stage") == "loading", "O3-loading", "有 conv 无编辑器应判 loading")
    check(_cl({"ed": 0, "conv": "", "modal": 0, "login_ui": True}).get("stage") == "login", "O4-login", "登录文案应判 login")
    check(_cl({"ed": 0, "conv": "", "modal": 1, "modal_cls": "Dialog_x"}).get("stage") == "modal",
          "O5-modal", "有 dialog 应判 modal（优先于其它）")
    check(_cl({"ed": 0, "conv": "", "modal": 0}).get("stage") == "unknown", "O6-unknown", "无依据应判 unknown")
    check(_cl({}).get("stage") == "unknown", "O6b-empty-safe", "空采样不应抛异常")
    # 锚点固化（防止日后改坏）
    check('conversation-list-v2-item' in _knock.CHAT_ITEMS_JS and 'data-conversation-id' in _knock.CHAT_ITEMS_JS
          and 'data-conversation-active' in _knock.CHAT_ITEMS_JS, "O7-item-anchors", "会话项锚点缺失")
    check("scrollIntoView" in _knock.CHAT_SCROLL_JS and "elementFromPoint" in _knock.CHAT_POINT_JS,
          "O7b-hit-scroll", "滚动/命中检查缺失")
    check("停止生成" in _knock.CHAT_STATE_JS and "停止回答" in _knock.CHAT_STATE_JS and 'role="dialog"' in _knock.CHAT_STATE_JS,
          "O7c-state-anchors", "状态机锚点（停止按钮/弹窗）缺失")
    check("新工作任务" in _knock.CHAT_NEWCHAT_JS and "sidebar_nav_item" in _knock.CHAT_NEWCHAT_JS,
          "O7d-newchat-anchor", "newchat 锚点缺失")
    # 关键词注入安全：含引号/换行的关键词必须被 json.dumps 转义
    _j = _knock._chat_match_js(_knock.CHAT_SCROLL_JS, "", '通道"测试\n', False)
    check('"通道\\"测试\\n"' in _j, "O8-json-quote-safe", "关键词未按 JSON 字符串转义")
    # target ok 判定
    check(_knock._chat_target_ok({"ok": True, "conv": "222", "title": "x"}, "222", "目标", False) is True
          and _knock._chat_target_ok({"ok": True, "conv": "111", "title": "目标"}, "222", "目标", False) is False
          and _knock._chat_target_ok({"ok": False, "conv": "222"}, "222", "目标", False) is False,
          "O9-target-ok", "_chat_target_ok 判定错误")
    check(_knock._chat_target_ok({"ok": True, "conv": "222", "title": "通道测试 - 副"}, "", "通道测试", False) is True
          and _knock._chat_target_ok({"ok": True, "conv": "222", "title": "通道测试 - 副"}, "", "通道测试", True) is False,
          "O9b-target-ok-by-title", "无 id 时应按标题（exact 语义）判定")

    class _FakeChatC:
        def __init__(self, states, scroll=None, point=None, items=None):
            self.calls = []
            self.states = list(states)
            self.scroll = scroll or {"ok": True, "count": 1, "id": "222", "name": "目标会话"}
            self.point = point or {"ok": True, "id": "222", "name": "目标会话", "x": 10, "y": 20}
            self.items = items if items is not None else [
                {"id": "111", "t": "甲", "active": True}, {"id": "222", "t": "目标会话", "active": False}]

        def call(self, method, **params):
            self.calls.append((method, params))
            return {}

        def close(self):
            pass

        def ev(self, js, await_promise=False):
            if "scrollIntoView" in js:
                return json.dumps(self.scroll)
            if "elementFromPoint" in js:
                return json.dumps(self.point)
            if "conversation-list-v2-item" in js:
                return json.dumps({"conv": "111", "items": self.items})
            st = self.states.pop(0) if self.states else {"ed": 1, "conv": "222", "modal": 0,
                                                         "title": "目标会话", "busy": False}
            return json.dumps(st)

    # 采样态必须是 CHAT_STATE_JS 的原始字段（ed/conv/modal/title/busy），由 _chat_classify 归类
    _st_ready = {"ed": 1, "conv": "111", "modal": 0, "title": "甲", "busy": False}
    _st_tgt = {"ed": 1, "conv": "222", "modal": 0, "title": "目标会话", "busy": False}
    _clicks = {"n": 0}
    _orig_click2 = _knock._cdp_click
    _orig_open = _knock._chat_open

    def _cnt_click(c, x, y):
        _clicks["n"] += 1

    _knock._cdp_click = _cnt_click
    try:
        # O10 正常切换：点一次，轮询到 conv=目标 → rc=0
        fc = _FakeChatC([_st_ready, _st_tgt])
        _knock._chat_open = lambda p: (fc, {"url": "doubaowork://doubaowork-chat/chat/111", "title": "甲"}, "")
        _clicks["n"] = 0
        _rc = _knock._chat_cmd_switch(_ap.Namespace(keyword="目标", conv_id="", exact=False, timeout=2))
        check(_rc == 0 and _clicks["n"] == 1, "O10-switch-ok", f"rc={_rc} clicks={_clicks['n']}")
        # O11 空关键词/空 conv-id → rc=1 且不点击
        _clicks["n"] = 0
        _rc = _knock._chat_cmd_switch(_ap.Namespace(keyword="", conv_id="", exact=False, timeout=1))
        check(_rc == 1 and _clicks["n"] == 0, "O11-empty-guard", f"rc={_rc} clicks={_clicks['n']}")
        # O12 多命中 → rc=2 不点击
        fc = _FakeChatC([_st_ready], scroll={"ok": False, "count": 2, "matches": ["A", "B"]})
        _knock._chat_open = lambda p: (fc, {"url": "doubaowork://doubaowork-chat/chat/111", "title": "甲"}, "")
        _clicks["n"] = 0
        _rc = _knock._chat_cmd_switch(_ap.Namespace(keyword="双AI协作", conv_id="", exact=False, timeout=1))
        check(_rc == 2 and _clicks["n"] == 0, "O12-ambiguous", f"rc={_rc} clicks={_clicks['n']}")
        # O13 被遮挡（elementFromPoint 不中）→ rc=2 不点击
        fc = _FakeChatC([_st_ready], point={"ok": False, "err": "OCCLUDED", "hit_tag": "DIV"})
        _knock._chat_open = lambda p: (fc, {"url": "doubaowork://doubaowork-chat/chat/111", "title": "甲"}, "")
        _clicks["n"] = 0
        _rc = _knock._chat_cmd_switch(_ap.Namespace(keyword="目标", conv_id="", exact=False, timeout=1))
        check(_rc == 2 and _clicks["n"] == 0, "O13-occluded", f"rc={_rc} clicks={_clicks['n']}")
        # O14 已在目标会话（active 标题匹配）→ rc=0 不点击
        fc = _FakeChatC([_st_ready], items=[{"id": "111", "t": "目标会话", "active": True}])
        _knock._chat_open = lambda p: (fc, {"url": "doubaowork://doubaowork-chat/chat/111", "title": "目标会话"}, "")
        _clicks["n"] = 0
        _rc = _knock._chat_cmd_switch(_ap.Namespace(keyword="目标会话", conv_id="", exact=False, timeout=1))
        check(_rc == 0 and _clicks["n"] == 0, "O14-already", f"rc={_rc} clicks={_clicks['n']}")
        # O15 点击后目标始终未到位（超时）→ rc=2，且只点一次
        fc = _FakeChatC([_st_ready] + [{"ed": 1, "conv": "333", "modal": 0, "title": "别的", "busy": False}] * 8)
        _knock._chat_open = lambda p: (fc, {"url": "doubaowork://doubaowork-chat/chat/111", "title": "甲"}, "")
        _clicks["n"] = 0
        _rc = _knock._chat_cmd_switch(_ap.Namespace(keyword="目标会话", conv_id="", exact=False, timeout=0.6))
        check(_rc == 2 and _clicks["n"] == 1, "O15-not-confirmed", f"rc={_rc} clicks={_clicks['n']}")
        # O16 需要点击时才走真实鼠标事件（Input.dispatchMouseEvent 三步：Moved/Pressed/Released）
        _fc16 = _FakeChatC([_st_ready, _st_tgt])
        _knock._chat_open = lambda p: (_fc16, {"url": "doubaowork://doubaowork-chat/chat/111", "title": "甲"}, "")
        _knock._cdp_click = _orig_click2
        _rc = _knock._chat_cmd_switch(_ap.Namespace(keyword="目标会话", conv_id="", exact=False, timeout=2))
        _mm = [p.get("type") for m, p in _fc16.calls if m == "Input.dispatchMouseEvent"]
        check(_rc == 0 and _mm == ["mouseMoved", "mousePressed", "mouseReleased"], "O16-real-mouse",
              f"rc={_rc} mouse_events={_mm}")
    finally:
        _knock._cdp_click = _orig_click2
        _knock._chat_open = _orig_open

    # ---- P. chat 同步 chat.json / run 串行队列 / revise --stop|--live / home 发送（mock，不碰真实窗口）
    def _mk_run_ns(w, **kw):
        d = dict(ws=str(w), tasks="", timeout=5, interval=1, max_nudges=1, stuck_sec=3,
                 report_stale_sec=180.0, idle_wait=0.0, resume=False, newchat=False, chat="",
                 conv_id="", model="", allow_paid_model=False, chat_strict=False,
                 chat_wait_sec=5.0, auto_stop=False, dry_run=False)
        d.update(kw)
        return _ap.Namespace(**d)

    def _mk_task(w, title):
        br = write_ws_brief(w, "b_" + title, "测试。")
        o = run(["wlb.py", "send", str(w), "--title", title, "--brief", str(br),
                 "--columns", "密号,得分", "--key", "密号"], rc=0)
        return [ln for ln in o.splitlines() if "已建任务" in ln][0].split()[2]

    def _mark_collected(w, tid):
        def _fn(fresh):
            tt = (fresh.get("tasks") or {}).get(tid)
            if tt is not None:
                tt["status"] = "collected"
                tt.setdefault("history", []).append({"ts": "2027-01-02T00:00:00", "event": "collected", "note": "mock"})
        _wlb.update_state(w, _fn)

    ws7 = setup_ws()
    (ws7 / "chat.json").write_text(json.dumps({"conv_id": "111", "title_keyword": "旧会话"}), encoding="utf-8")
    _orig_cs = _knock.chat_switch
    _orig_nc = _knock.chat_newchat
    try:
        # P1 switch 成功 → 同步 chat.json 并打印「已锁定到」
        _knock.chat_switch = lambda **k: (0, {"ok": True, "conv": "222", "title": "通道测试", "already": False})
        _rc = _wlb.cmd_chat(_ap.Namespace(ws=str(ws7), action="switch", keyword="通道测试", conv_id="", exact=False,
                                         timeout=1, tail=0, as_json=False))
        _cfg = json.loads((ws7 / "chat.json").read_text(encoding="utf-8"))
        check(_rc == 0 and _cfg.get("conv_id") == "222" and _cfg.get("title_keyword") == "通道测试",
              "P1-chat-switch-sync", f"rc={_rc} cfg={_cfg}")
        # P2 幂等（already）→ 仍 rc=0 且 chat.json 指向同会话
        _knock.chat_switch = lambda **k: (0, {"ok": True, "conv": "222", "title": "通道测试", "already": True})
        _rc = _wlb.cmd_chat(_ap.Namespace(ws=str(ws7), action="switch", keyword="通道测试", conv_id="", exact=False,
                                         timeout=1, tail=0, as_json=False))
        check(_rc == 0, "P2-chat-switch-already", f"rc={_rc}")
        # P3 空关键词/空 conv-id → rc=1 且不改 chat.json
        _rc = _wlb.cmd_chat(_ap.Namespace(ws=str(ws7), action="switch", keyword="", conv_id="", exact=False,
                                         timeout=1, tail=0, as_json=False))
        _cfg2 = json.loads((ws7 / "chat.json").read_text(encoding="utf-8"))
        check(_rc == 1 and _cfg2.get("conv_id") == "222", "P3-chat-switch-empty-guard", f"rc={_rc} cfg={_cfg2}")
        # P4 newchat → chat.json 置 home（conv_id/title_keyword 清空，home=true），resolve_chat 返回空（fail-closed）
        _knock.chat_newchat = lambda timeout=15.0: (0, {"ok": True, "conv": "", "stage": "home", "already_home": True})
        _rc = _wlb.cmd_chat(_ap.Namespace(ws=str(ws7), action="newchat", keyword="", conv_id="", exact=False,
                                         timeout=1, tail=0, as_json=False))
        _cfg3 = json.loads((ws7 / "chat.json").read_text(encoding="utf-8"))
        check(_rc == 0 and _cfg3.get("conv_id") == "" and _cfg3.get("title_keyword") == "" and _cfg3.get("home") is True,
              "P4-chat-newchat-home", f"rc={_rc} cfg={_cfg3}")
        check(_wlb.resolve_chat(str(ws7)) == ("", ""), "P4b-resolve-home-empty", str(_wlb.resolve_chat(str(ws7))))
        # P5 子命令可达：空关键词 fail-closed rc=1
        run(["wlb.py", "chat", str(ws7), "switch"], rc=1, contains="fail-closed", label="P5-chat-cli-guard")
    finally:
        _knock.chat_switch = _orig_cs
        _knock.chat_newchat = _orig_nc

    # P6 模型 home 哨兵：只在首页放行；空归属仍 fail-closed
    _orig_ghp, _orig_alive = _knock.find_home_page, _knock.cdp_alive
    try:
        _knock.cdp_alive = lambda p=None: True
        _knock.find_home_page = lambda p=None: {"url": "doubaowork://doubaowork-launcher/chat/?viewId=101"}
        _rc, _t, _err = _knock._model_guard_and_page(_ap.Namespace(conv_id=_knock.HOME_CONV, chat=""))
        check(_rc == 0 and _t and "launcher/chat" in _t.get("url", ""), "P6-model-home-sentinel",
              f"rc={_rc} t={_t} err={_err}")
        _knock.find_home_page = lambda p=None: None
        _rc, _t, _err = _knock._model_guard_and_page(_ap.Namespace(conv_id=_knock.HOME_CONV, chat=""))
        check(_rc == 2 and "首页" in _err, "P6b-model-home-missing", f"rc={_rc} err={_err}")
        _rc, _t, _err = _knock._model_guard_and_page(_ap.Namespace(conv_id="", chat=""))
        check(_rc == 2 and "未指定会话" in _err, "P6c-model-empty-guard", f"rc={_rc} err={_err}")
    finally:
        _knock.find_home_page, _knock.cdp_alive = _orig_ghp, _orig_alive

    # P7 发送 JS：ALLOW_HOME 闸只影响首页模式；send_from_home 离线明确失败不误发
    _js_home = _knock._send_js("hi", {}, "", "", allow_home=True)
    _js_norm = _knock._send_js("hi", {}, "123", "", allow_home=False)
    check("const ALLOW_HOME = true;" in _js_home and "if (ALLOW_HOME) {" in _js_home
          and "if (ALLOW_HOME && convNow)" in _js_home and "if (ALLOW_HOME && convLast)" in _js_home,
          "P7-send-js-home-gate", "ALLOW_HOME 闸缺失")
    check("const ALLOW_HOME = false;" in _js_norm, "P7b-send-js-normal", "默认必须 false")
    _orig_alive2 = _knock.cdp_alive
    try:
        _knock.cdp_alive = lambda p=None: False
        _okh, _whyh, _convh = _knock.send_from_home("x", wait_conv=0.1)
        check(_okh is False and "不在线" in _whyh and _convh == "", "P7c-send-home-offline", f"{_okh} {_whyh}")
    finally:
        _knock.cdp_alive = _orig_alive2

    # P8 escort 首轮页面不可用 → 短重试后立即 rc=2（不熬到超时）
    ws8 = setup_ws()
    (ws8 / "chat.json").write_text(json.dumps({"conv_id": "38463420128668674", "title_keyword": "通道测试"}),
                                   encoding="utf-8")
    tid8 = _mk_task(ws8, "护航页面守卫")
    _orig_probe = _knock.chat_probe
    _probes = {"n": 0}
    _probe_bad = {"ok": False, "locked": False, "busy": False, "stage": "home", "conv": "", "text_len": 0,
                  "why": "当前页面不在目标会话"}
    _probe_ok = {"ok": True, "locked": True, "busy": False, "stage": "ready", "conv": "38463420128668674",
                 "text_len": 5, "why": ""}

    def _probe_count(conv_id="", kw=""):
        _probes["n"] += 1
        return dict(_probe_bad)

    _knock.chat_probe = _probe_count
    try:
        _t0 = time.time()
        _rc = _wlb.cmd_escort(_ap.Namespace(ws=str(ws8), tid=tid8, timeout=20, interval=0.5, max_nudges=1,
                                           stuck_sec=30, report_stale_sec=180.0, chat="", conv_id="",
                                           chat_strict=False, allow_any_chat=False, chat_wait_sec=5.0,
                                           auto_stop=False, inbox=False))
        check(_rc == 2 and _probes["n"] >= 2 and time.time() - _t0 < 8, "P8-escort-first-probe-fail",
              f"rc={_rc} probes={_probes['n']} 用时={time.time() - _t0:.1f}s")
        # P9 --chat-strict：首轮 ok、随后页面不可用 → 立即 rc=3（不等 chat-wait-sec）
        _probes["n"] = 0

        def _probe_seq(conv_id="", kw=""):
            _probes["n"] += 1
            return dict(_probe_ok) if _probes["n"] == 1 else dict(_probe_bad)

        _knock.chat_probe = _probe_seq
        _t0 = time.time()
        _rc = _wlb.cmd_escort(_ap.Namespace(ws=str(ws8), tid=tid8, timeout=20, interval=1, max_nudges=1,
                                           stuck_sec=30, report_stale_sec=180.0, chat="", conv_id="",
                                           chat_strict=True, allow_any_chat=False, chat_wait_sec=60.0,
                                           auto_stop=False, inbox=False))
        check(_rc == 3 and time.time() - _t0 < 6, "P9-escort-chat-strict", f"rc={_rc} 用时={time.time() - _t0:.1f}s")
    finally:
        _knock.chat_probe = _orig_probe

    # P26 生成中锚点（实测）：停止按钮是 div[data-testid=chat_input_local_break_button]（图标无文本），
    # 状态机/发送闸/读回复/stop 四处都必须认这个锚点，否则生成中 busy 恒 False（ABORT_BUSY 失效、stop 说“不在生成”）
    check("chat_input_local_break_button" in _knock.CHAT_STATE_JS and "chat_input_local_break_button" in _knock.STOP_JS
          and "chat_input_local_break_button" in _knock.STOP_POINT_JS and "chat_input_local_break_button" in _knock.READ_JS_TMPL
          and "chat_input_local_break_button" in _knock._send_js("x", {}, "123", ""),
          "P26-break-btn-anchor", "生成中锚点 chat_input_local_break_button 缺失")
    check("%STOP_FIND%" not in _knock.STOP_JS and "%STOP_FIND%" not in _knock.STOP_POINT_JS,
          "P26b-stop-find-injected", "STOP JS 占位符未替换")

    # P10 _page_fail 判定
    check(_wlb._page_fail("ABORT_BUSY：豆包正在生成") and _wlb._page_fail("ABORT_COMPOSER_DIRTY：草稿")
          and _wlb._page_fail("豆包 CDP（127.0.0.1:9222）不在线") and not _wlb._page_fail("ABORT_UNKNOWN：空返回"),
          "P10-page-fail", "_page_fail 判定异常")

    # P11 run 队列：默认复用 chat.json 会话，3 条串行（mock 敲门 + 护航）
    ws9 = setup_ws()
    (ws9 / "chat.json").write_text(json.dumps({"conv_id": "38463420128668674", "title_keyword": "通道测试"}),
                                   encoding="utf-8")
    ta, tb, tc = _mk_task(ws9, "队列A"), _mk_task(ws9, "队列B"), _mk_task(ws9, "队列C")
    seq = []
    _orig_once = _wlb._knock_once
    _orig_esc = _wlb.cmd_escort

    def _fake_once(w, tid, chat, model_req="", allow_paid=False, allow_home=False):
        seq.append(("knock", tid, tuple(chat), bool(allow_home)))
        return 0, "ok", ""

    def _fake_esc(a2):
        seq.append(("escort", a2.tid, a2.conv_id))
        _mark_collected(a2.ws, a2.tid)
        return 0

    _wlb._knock_once = _fake_once
    _wlb.cmd_escort = _fake_esc
    try:
        _rc = _wlb.cmd_run(_mk_run_ns(ws9, tasks=f"{ta},{tb},{tc}"))
        _qs = json.loads((ws9 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
        check(_rc == 0 and _qs.get("rc") == 0 and _qs.get("pending") == [] and len(_qs.get("done", [])) == 3,
              "P11-run-ok", f"rc={_rc} qs.rc={_qs.get('rc')} pending={_qs.get('pending')} done={_qs.get('done')}")
        check([x[0] for x in seq] == ["knock", "escort"] * 3
              and [x[1] for x in seq if x[0] == "knock"] == [ta, tb, tc],
              "P11b-run-order", f"seq={seq}")
        check(all(x[2] == ("38463420128668674", "通道测试") for x in seq if x[0] == "knock"),
              "P11c-run-chat-lock", f"seq={seq}")
        # P12 完成后再 --resume → 幂等 rc=0
        _rc = _wlb.cmd_run(_mk_run_ns(ws9, resume=True))
        check(_rc == 0, "P12-run-resume-done", f"rc={_rc}")
        # P13 --dry-run 不发不做
        seq.clear()
        _rc = _wlb.cmd_run(_mk_run_ns(ws9, tasks=ta, dry_run=True))
        check(_rc == 0 and seq == [], "P13-run-dry", f"rc={_rc} seq={seq}")
    finally:
        _wlb._knock_once = _orig_once
        _wlb.cmd_escort = _orig_esc

    # P14 暂停（blocked→6）→ pending 保留、进度记 phase=sent；--resume 不重发敲门
    ws10 = setup_ws()
    (ws10 / "chat.json").write_text(json.dumps({"conv_id": "38463420128668674", "title_keyword": "通道测试"}),
                                    encoding="utf-8")
    t1, t2 = _mk_task(ws10, "暂停1"), _mk_task(ws10, "暂停2")
    seq2 = []
    _st2 = {"esc_rc": 5}

    def _fake_once2(w, tid, chat, model_req="", allow_paid=False, allow_home=False):
        seq2.append(("knock", tid))
        return 0, "ok", ""

    def _fake_esc2(a2):
        seq2.append(("escort", a2.tid))
        if a2.tid == t1 or _st2["esc_rc"] == 0:
            _mark_collected(a2.ws, a2.tid)
            return 0
        return _st2["esc_rc"]

    _wlb._knock_once = _fake_once2
    _wlb.cmd_escort = _fake_esc2
    try:
        _rc = _wlb.cmd_run(_mk_run_ns(ws10, tasks=f"{t1},{t2}"))
        _qs = json.loads((ws10 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
        check(_rc == 6 and _qs.get("rc") == 6 and _qs.get("pause_reason") == "TASK_BLOCKED"
              and _qs.get("pending") == [t2] and _qs.get("done") == [t1]
              and (_qs.get("progress") or {}).get(t2, {}).get("phase") == "sent",
              "P14-run-pause-blocked", f"rc={_rc} qs={ {k: _qs.get(k) for k in ('rc', 'pause_reason', 'pending', 'done')} }")
        _st2["esc_rc"] = 0
        seq2.clear()
        _rc = _wlb.cmd_run(_mk_run_ns(ws10, resume=True))
        _qs2 = json.loads((ws10 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
        check(_rc == 0 and _qs2.get("pending") == [] and len(_qs2.get("done", [])) == 2, "P14b-run-resume-ok",
              f"rc={_rc} pending={_qs2.get('pending')} done={_qs2.get('done')}")
        check(("knock", t2) not in seq2 and ("escort", t2) in seq2, "P14c-run-resume-nosend", f"seq={seq2}")
    finally:
        pass

    # P15 模型未就绪 / 通道异常 / 页面拒绝 三种失败分码
    ws11 = setup_ws()
    (ws11 / "chat.json").write_text(json.dumps({"conv_id": "38463420128668674", "title_keyword": "通道测试"}),
                                    encoding="utf-8")
    tm = _mk_task(ws11, "模型未就绪")
    try:
        _wlb._knock_once = lambda w, tid, chat, model_req="", allow_paid=False, allow_home=False: (7, "超倍率阈值", "")
        _wlb.cmd_escort = lambda a2: (_ for _ in ()).throw(AssertionError("模型未就绪不应进入 escort"))
        _rc = _wlb.cmd_run(_mk_run_ns(ws11, tasks=tm))
        _qs = json.loads((ws11 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
        check(_rc == 6 and _qs.get("pause_reason") == "MODEL_NOT_READY" and _qs.get("pending") == [tm]
              and not (_qs.get("progress") or {}).get(tm), "P15-run-model-not-ready",
              f"rc={_rc} reason={_qs.get('pause_reason')} prog={_qs.get('progress')}")
        _wlb.cmd_escort = _fake_esc2
        _wlb._knock_once = lambda w, tid, chat, model_req="", allow_paid=False, allow_home=False: (
            2, "豆包 CDP（127.0.0.1:9222）不在线；python knock.py status 看指引", "")
        _rc = _wlb.cmd_run(_mk_run_ns(ws11, tasks=tm))
        _qs = json.loads((ws11 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
        check(_rc == 4 and _qs.get("rc") == 4, "P16-run-channel-fail", f"rc={_rc} qs.rc={_qs.get('rc')}")
        _wlb._knock_once = lambda w, tid, chat, model_req="", allow_paid=False, allow_home=False: (
            2, "ABORT_BUSY：豆包正在生成（未写入未点击，稍后重试）", "")
        _rc = _wlb.cmd_run(_mk_run_ns(ws11, tasks=tm))
        _qs = json.loads((ws11 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
        check(_rc == 6 and _qs.get("pause_reason") == "SEND_REJECTED" and _qs.get("pending") == [tm],
              "P17-run-send-rejected", f"rc={_rc} reason={_qs.get('pause_reason')}")
    finally:
        _wlb._knock_once = _orig_once
        _wlb.cmd_escort = _orig_esc

    # P18 --newchat：newchat → home 首条 → 抓新 conv id 回写 chat.json + 任务 state → 该会话护航
    ws12 = setup_ws()
    (ws12 / "chat.json").write_text(json.dumps({"conv_id": "111", "title_keyword": "旧会话"}), encoding="utf-8")
    tn = _mk_task(ws12, "新会话任务")
    seqn = []
    _orig_send_home = _wlb._knock_send_home
    _orig_nc2 = _knock.chat_newchat
    _orig_esc3 = _wlb.cmd_escort
    _knock.chat_newchat = lambda timeout=15.0: (seqn.append(("newchat", "")) or
                                                (0, {"ok": True, "conv": "", "stage": "home", "already_home": False}))
    _wlb._knock_send_home = lambda w, text, tid="": (seqn.append(("home", tid)) or
                                                     (True, "已发送（首页首条）→ 新会话 conv=999001", "999001"))
    _wlb._knock_once = _orig_once
    _wlb.cmd_escort = lambda a2: (seqn.append(("escort", a2.tid, a2.conv_id)) or _mark_collected(a2.ws, a2.tid) or 0)
    try:
        _rc = _wlb.cmd_run(_mk_run_ns(ws12, tasks=tn, newchat=True))
        _cfg = json.loads((ws12 / "chat.json").read_text(encoding="utf-8"))
        _stn = json.loads((ws12 / "state.json").read_text(encoding="utf-8-sig"))
        _qs = json.loads((ws12 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
        check(_rc == 0 and _cfg.get("conv_id") == "999001" and _stn["tasks"][tn].get("conv_id") == "999001"
              and _qs.get("mode") == "newchat",
              "P18-run-newchat-capture", f"rc={_rc} cfg={_cfg} conv={_stn['tasks'][tn].get('conv_id')}")
        check(seqn[:2] == [("newchat", ""), ("home", tn)] and ("escort", tn, "999001") in seqn,
              "P18b-run-newchat-order", f"seq={seqn}")
    finally:
        _wlb._knock_send_home = _orig_send_home
        _knock.chat_newchat = _orig_nc2
        _wlb.cmd_escort = _orig_esc3

    # P19 --newchat 首页发出但没抓到 conv id → 暂停 NO_CONV_AFTER_HOME（不重发）；人工锁定后 --resume 直接护航
    ws13 = setup_ws()
    tn2 = _mk_task(ws13, "抓不到会话")
    seqm = []
    _wlb._knock_send_home = lambda w, text, tid="": (seqm.append(("home", tid)) or
                                                     (True, "已发送（首页首条）；⚠ 5s 内未抓到新 conv id", ""))
    _knock.chat_newchat = lambda timeout=15.0: (seqm.append(("newchat", "")) or
                                                (0, {"ok": True, "conv": "", "stage": "home", "already_home": True}))
    _wlb.cmd_escort = lambda a2: (seqm.append(("escort", a2.tid, a2.conv_id)) or _mark_collected(a2.ws, a2.tid) or 0)
    try:
        _rc = _wlb.cmd_run(_mk_run_ns(ws13, tasks=tn2, newchat=True))
        _qs = json.loads((ws13 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
        check(_rc == 6 and _qs.get("pause_reason") == "NO_CONV_AFTER_HOME" and _qs.get("pending") == [tn2]
              and (_qs.get("progress") or {}).get(tn2, {}).get("phase") == "unknown_conv",
              "P19-run-newchat-no-conv", f"rc={_rc} reason={_qs.get('pause_reason')} prog={_qs.get('progress')}")
        seqm.clear()
        _rc = _wlb.cmd_run(_mk_run_ns(ws13, resume=True))
        check(_rc == 6 and not any(x[0] in ("newchat", "home") for x in seqm), "P19b-run-resume-still-unknown",
              f"rc={_rc} seq={seqm}")
        (ws13 / "chat.json").write_text(json.dumps({"conv_id": "777", "title_keyword": ""}), encoding="utf-8")
        seqm.clear()
        _rc = _wlb.cmd_run(_mk_run_ns(ws13, resume=True))
        check(_rc == 0 and seqm == [("escort", tn2, "777")], "P19c-run-resume-after-lock", f"rc={_rc} seq={seqm}")
    finally:
        _wlb._knock_send_home = _orig_send_home
        _knock.chat_newchat = _orig_nc2
        _wlb.cmd_escort = _orig_esc3

    # P20 run CLI 守卫：未配置会话 fail-closed rc=1；--dry-run / --resume 空 / 任务不存在
    ws14 = setup_ws()
    tq = _mk_task(ws14, "队列守卫")
    run(["wlb.py", "run", str(ws14), "--tasks", tq], rc=1, contains="未配置会话归属", label="P20-run-no-chat-guard")
    (ws14 / "chat.json").write_text(json.dumps({"conv_id": "222", "title_keyword": "x"}), encoding="utf-8")
    run(["wlb.py", "run", str(ws14), "--tasks", tq, "--dry-run"], rc=0, contains="--dry-run", label="P21-run-dry-cli")
    run(["wlb.py", "run", str(ws14), "--resume"], rc=1, contains="没有可续跑的队列", label="P22-run-resume-none")
    run(["wlb.py", "run", str(ws14), "--tasks", "T9999-999", "--dry-run"], rc=1, contains="任务不存在",
        label="P23-run-missing-task")

    # P24 revise --stop / --live：先停旧生成再派新卡；--live 才敲门；audit 记 revise_stop
    ws15 = setup_ws()
    (ws15 / "chat.json").write_text(json.dumps({"conv_id": "38463420128668674", "title_keyword": "通道测试"}),
                                    encoding="utf-8")
    tr = _mk_task(ws15, "旧任务")
    br_new = write_ws_brief(ws15, "new_brief", "新任务说明：改口径。")
    seqr = []
    _orig_stop2 = _knock.chat_stop
    _orig_once2 = _wlb._knock_once
    _knock.chat_stop = lambda conv_id="", kw="", wait=15.0: (seqr.append(("stop", conv_id)) or (True, "已停止（文本 10 字稳定）"))
    _wlb._knock_once = lambda w, tid, chat, model_req="", allow_paid=False, allow_home=False: (
        seqr.append(("knock", tid, tuple(chat))) or (0, "ok", ""))
    try:
        _audp = ws15 / "logs" / "audit.jsonl"
        _bef = len(_audp.read_text(encoding="utf-8").splitlines()) if _audp.exists() else 0
        _rc = _wlb.cmd_revise(_ap.Namespace(ws=str(ws15), tid=tr, brief=str(br_new), title="", reason="换口径",
                                           stop=True, live=True, model="", allow_paid_model=False,
                                           chat="", conv_id="", wait=5.0))
        _st5 = json.loads((ws15 / "state.json").read_text(encoding="utf-8-sig"))
        _new_tids = [x for x in _st5["tasks"] if x != tr]
        _new_tid = _new_tids[0] if _new_tids else ""
        check(_rc == 0 and _st5["tasks"][tr]["status"] == "aborted" and len(_new_tids) == 1,
              "P24-revise-stop-live", f"rc={_rc} status={_st5['tasks'][tr]['status']} new={_new_tids}")
        check(bool(seqr) and seqr[0] == ("stop", "38463420128668674")
              and ("knock", _new_tid, ("38463420128668674", "通道测试")) in seqr,
              "P24b-revise-order", f"seq={seqr}")
        _lines = _audp.read_text(encoding="utf-8").splitlines()[_bef:]
        check(any('"revise_stop"' in x for x in _lines), "P24c-revise-audit", f"audit={_lines}")
        # 仅 --stop（不 --live）→ 中断 + 派新卡，但不敲门
        tr2 = _mk_task(ws15, "旧任务2")
        br2 = write_ws_brief(ws15, "new_brief2", "又改。")
        seqr.clear()
        _rc = _wlb.cmd_revise(_ap.Namespace(ws=str(ws15), tid=tr2, brief=str(br2), title="", reason="",
                                           stop=True, live=False, model="", allow_paid_model=False,
                                           chat="", conv_id="", wait=5.0))
        check(_rc == 0 and seqr == [("stop", "38463420128668674")], "P24d-revise-stop-only", f"rc={_rc} seq={seqr}")
        # --live 但无会话配置 → 新卡已建、rc=2、不敲门
        ws16 = setup_ws()
        tr3 = _mk_task(ws16, "旧任务3")
        br3 = write_ws_brief(ws16, "nb3", "改。")
        seqr.clear()
        _knock.chat_stop = lambda conv_id="", kw="", wait=15.0: (seqr.append(("stop", conv_id, kw)) or
                                                                 (False, "ABORT_WRONG_CHAT：未找到匹配的会话页"))
        _rc = _wlb.cmd_revise(_ap.Namespace(ws=str(ws16), tid=tr3, brief=str(br3), title="", reason="",
                                           stop=False, live=True, model="", allow_paid_model=False,
                                           chat="", conv_id="", wait=5.0))
        check(_rc == 2 and not any(x[0] == "knock" for x in seqr), "P24e-revise-live-nochat",
              f"rc={_rc} seq={seqr}")
    finally:
        _knock.chat_stop = _orig_stop2
        _wlb._knock_once = _orig_once2

    # P25 _knock_once 对已归档/作废任务拒绝重复投递
    _tr_done = tr
    _wlb._knock_once = _orig_once
    try:
        _wlb._knock_once(ws15, _tr_done, ("38463420128668674", "通道测试"))
        check(False, "P25-knock-once-aborted", "作废任务未拒绝")
    except _wlb.WlbError as e:
        check("aborted" in str(e), "P25-knock-once-aborted", str(e))

    # P27 run 单飞锁：活 pid 持锁 → 拒绝；正常跑完锁释放
    _orig_pa = _wlb._pid_alive
    _wlb._pid_alive = lambda pid: True
    try:
        (ws9 / "logs" / "run.lock").write_text(json.dumps({"pid": 12345, "started": "x"}), encoding="utf-8")
        try:
            _wlb.cmd_run(_mk_run_ns(ws9, tasks=ta, dry_run=True))
            check(False, "P27-run-lock-busy", "并发 run 未拒绝")
        except _wlb.WlbError as e:
            check("已有 run 实例" in str(e), "P27-run-lock-busy", str(e))
    finally:
        _wlb._pid_alive = _orig_pa
        (ws9 / "logs" / "run.lock").unlink(missing_ok=True)
    check(not (ws9 / "logs" / "run.lock").exists(), "P27b-run-lock-released", "run.lock 未清理")

    # P28 --resume 忽略 --tasks（提示）；resume 时提示计数清零
    import io as _io
    import contextlib as _cl
    _buf = _io.StringIO()
    _wlb._knock_once = _fake_once
    _wlb.cmd_escort = _fake_esc
    try:
        with _cl.redirect_stdout(_buf):
            _rc = _wlb.cmd_run(_mk_run_ns(ws10, resume=True, tasks=t1))
        _out28 = _buf.getvalue()
        check("忽略 --tasks" in _out28, "P28-resume-ignore-tasks", _out28[-300:])
        _st28 = json.loads((ws10 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
        check(_st28.get("pending") == [] and len(_st28.get("done", [])) == 2, "P28b-resume-not-restart-tasks",
              f"pending={_st28.get('pending')} done={_st28.get('done')}")
    finally:
        _wlb._knock_once = _orig_once
        _wlb.cmd_escort = _orig_esc

    # P29 生成中锚点口径统一 + WB_BUSY_ANCHOR=text 回退开关
    check("const USE_BRK = true;" in _knock.CHAT_STATE_JS and "const USE_BRK = true;" in _knock.READ_JS_TMPL
          and "const USE_BRK = true;" in _knock.STOP_JS and "USE_BRK ?" in _knock.CHAT_STATE_JS
          and "USE_BRK &&" in _knock._send_js("x", {}, "1", "") and "USE_BRK ?" in _knock.STOP_JS
          and "%USE_BRK%" not in _knock.CHAT_STATE_JS,
          "P29-use-brk-default", "USE_BRK 开关注入异常")
    _r29 = subprocess.run([PY, "-X", "utf8", "-c",
                           "import sys; sys.path.insert(0, r'%s'); import knock; "
                           "print(knock._USE_BRK); print('const USE_BRK = false;' in knock.CHAT_STATE_JS and "
                           "'const USE_BRK = false;' in knock.STOP_JS and 'const USE_BRK = false;' in knock._send_js('x', {}, '1', ''))"
                           % str(SCRIPTS)],
                          capture_output=True, text=True, env={**__import__("os").environ, "WB_BUSY_ANCHOR": "text"})
    _o29 = (_r29.stdout or "") + (_r29.stderr or "")
    check(_r29.returncode == 0 and "false" in _o29 and "True" in _o29, "P29b-use-brk-text-fallback", _o29[-300:])
    check("offsetParent !== null && (() => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; })()" in _knock.READ_JS_TMPL,
          "P29c-read-brk-realvis", "READ_JS brk 未用尺寸>0 的可见性口径")

    # P30 newchat 兜底：重新定位 + elementFromPoint 命中检查（不用旧坐标）；probe 带 break 计数
    check("elementFromPoint" in _knock.CHAT_NEWCHAT_POINT_JS and "sidebar_nav_item" in _knock.CHAT_NEWCHAT_POINT_JS
          and "CHAT_NEWCHAT_POINT_JS" in Path(SCRIPTS / "knock.py").read_text(encoding="utf-8").split("def chat_newchat")[1][:4000],
          "P30-newchat-point-js", "兜底未重新定位/命中检查")
    check("'brk'" in Path(SCRIPTS / "knock.py").read_text(encoding="utf-8") or "brk: " in _knock.PROBE_JS or "brk}" in _knock.PROBE_JS,
          "P30b-probe-brk", "PROBE_JS 未上报 break 锚点")

    # ================= Q. 第三批：消息箱命令面 / 双向问答 / --live / 页面状态机 =================
    import msgbox as _msgbox
    ws17 = Path(tempfile.mkdtemp(prefix="wlb_q_"))
    run(["wlb.py", "init", str(ws17)], rc=0, label="Q0-init")
    _qout = run(["wlb.py", "send", str(ws17), "--title", "第三批测试", "--brief", "-",
                 "--columns", "A", "--key", "A"],
                rc=0, stdin="第三批消息箱与页面状态机测试说明。\n", label="Q1-send")
    qtid = [ln for ln in _qout.splitlines() if "已建任务" in ln][0].split()[2]

    # Q2 主控 ask（--no-live，超时按默认继续）→ stdout 只输出 JSON
    out = run(["wlb.py", "ask", str(ws17), "--task", qtid, "--text", "选A还是B？",
               "--options", "A|B", "--default", "A", "--timeout", "1", "--no-live"],
              rc=0, label="Q2-ask-default")
    try:
        qj = json.loads(out.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        qj = {}
    check(qj.get("answered") is False and qj.get("used_default") is True
          and qj.get("answer_text") == "A" and str(qj.get("ask_id", "")).startswith("WB-"),
          "Q2b-ask-default-json", str(qj))
    qask_id = str(qj.get("ask_id") or "")
    check(bool(qask_id) and any(m.get("type") == "timeout" and m.get("reply_to") == qask_id
                                 for m in _msgbox.all_msgs(ws17, "to_doubao")),
          "Q2c-ask-timeout-line", "to_doubao 缺 ask 或 timeout 记录")

    # Q3 主控 ask（--no-live，豆包侧 sub.py answer 实时答复）
    import threading as _th
    qres = {}
    def _qask():
        qres["r"] = subprocess.run([PY, "-X", "utf8", str(SCRIPTS / "wlb.py"), "ask", str(ws17),
                                    "--task", qtid, "--text", "确认口径？", "--default", "A",
                                    "--timeout", "15", "--no-live"],
                                   capture_output=True, text=True, encoding="utf-8", timeout=40)
    _t3 = _th.Thread(target=_qask, daemon=True); _t3.start()
    time.sleep(1.5)
    _asks = [m for m in _msgbox.all_msgs(ws17, "to_doubao")
             if m.get("type") == "ask" and m.get("from") == "workbuddy"
             and not _msgbox.has_reply(ws17, str(m.get("id")), "timeout")]
    check(len(_asks) >= 1, "Q3-open-ask", "未找到待答 ask")
    _aid = str(_asks[-1].get("id") or "")
    run(["sub.py", "answer", str(ws17), _aid, "按 B 口径"], rc=0, contains="to_workbuddy", label="Q3b-sub-answer")
    _t3.join(timeout=25)
    try:
        q3j = json.loads((qres.get("r").stdout or "").strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        q3j = {}
    check(q3j.get("answered") is True and q3j.get("answer_text") == "按 B 口径", "Q3c-ask-answered", str(q3j))
    run(["sub.py", "answer", str(ws17), _aid, "重复答复"], rc=1, label="Q3d-sub-answer-dup")

    # Q4 豆包 sub.py notify（note/close）→ 主控 msg --new/--summary/--unread/--ack/--watch
    run(["sub.py", "notify", str(ws17), "--task", qtid, "--type", "note", "--text", "进度提醒"],
        rc=0, contains="to_workbuddy", label="Q4-sub-notify")
    out = run(["wlb.py", "msg", str(ws17), "--new", "--json"], rc=0, label="Q5-msg-new-json")
    try:
        q5 = json.loads(out.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        q5 = {}
    check(q5.get("mode") == "new" and q5.get("count", 0) >= 1 and "summary" in q5,
          "Q5b-msg-new-shape", str(q5)[:300])
    run(["wlb.py", "msg", str(ws17), "--summary"], rc=0, contains="摘要", label="Q6-msg-summary")
    run(["wlb.py", "msg", str(ws17), "--unread", "--ack"], rc=0, contains="已回执", label="Q7-msg-ack")
    out = run(["wlb.py", "msg", str(ws17), "--watch", "--timeout", "0"], rc=2, contains="超时", label="Q8-msg-watch-timeout")
    check("mode" not in out, "Q8b-watch-no-json", out[-200:])

    # Q9 主控 answer --live 无会话守卫 → rc=3（fail-closed），但文件已答不回滚
    _db_ask = _msgbox.make_msg("doubao", qtid, "ask", "主控请确认？")
    _r = _msgbox.append(ws17, _db_ask)
    _dbid = str(_r["msg"]["id"])
    out = run(["wlb.py", "answer", str(ws17), _dbid, "确认 B", "--live"], rc=3,
              contains="ABORT_NO_CHAT_GUARD", label="Q9-answer-live-guard")
    check("文件已答" in out and any(m.get("type") == "answer" and m.get("reply_to") == _dbid
                                   for m in _msgbox.all_msgs(ws17, "to_doubao")),
          "Q9b-answer-file-kept", out[-300:])
    run(["wlb.py", "answer", str(ws17), _dbid, "再答"], rc=1, label="Q9c-answer-dup")

    # Q10 主控 notify --type close（自动挂未关闭 ask）+ --live fail-closed
    _wb_open = _msgbox.append(ws17, _msgbox.make_msg("workbuddy", qtid, "ask", "待关闭提问"))
    out = run(["wlb.py", "notify", str(ws17), "--task", qtid, "--type", "close",
               "--text", "无需继续等待", "--live"], rc=3, contains="ABORT_NO_CHAT_GUARD", label="Q10-notify-close-live")
    check("文件事实不变" in out, "Q10b-notify-file-kept", out[-300:])

    # Q11 双向类型集合：主控可写 ask/timeout/stop，豆包可写 answer/close，但不可写主控叫停指令 stop
    try:
        _msgbox.make_msg("workbuddy", qtid, "ask", "x")
        _msgbox.make_msg("workbuddy", qtid, "timeout", "x")
        _msgbox.make_msg("workbuddy", qtid, "stop", "x")
        _msgbox.make_msg("doubao", qtid, "answer", "x")
        _msgbox.make_msg("doubao", qtid, "close", "x")
        check(True, "Q11-msg-types", "")
    except ValueError as e:
        check(False, "Q11-msg-types", str(e))
    try:
        _msgbox.make_msg("doubao", qtid, "stop", "x")
        check(False, "Q11b-db-no-stop", "豆包不应可写主控叫停指令 stop")
    except ValueError:
        check(True, "Q11b-db-no-stop", "")

    # Q12 _live_send 页面状态机守卫（ready/busy/wrong_chat 三态，不实际发消息）
    import argparse as _ap
    _orig_pp = _knock.page_ping
    _orig_st = _knock.send_text
    _sent = []
    try:
        _knock.page_ping = lambda c, k: {"ok": False, "stage": "wrong_chat", "detail": "切窗"}
        _knock.send_text = lambda *a, **k: (_sent.append(1), (True, "ok"))[-1]
        rc, det = _wlb._live_send(ws17, "hi", _ap.Namespace(chat="通道测试", conv_id="", allow_any_chat=False))
        check(rc == 3 and "STATE=wrong_chat" in det and not _sent, "Q12-live-wrong-chat", f"rc={rc} det={det}")
        _knock.page_ping = lambda c, k: {"ok": True, "stage": "ready", "busy": True, "detail": ""}
        rc, det = _wlb._live_send(ws17, "hi", _ap.Namespace(chat="通道测试", conv_id="", allow_any_chat=False))
        check(rc == 3 and "ABORT_BUSY" in det and not _sent, "Q12b-live-busy", f"rc={rc} det={det}")
        _knock.page_ping = lambda c, k: {"ok": True, "stage": "ready", "busy": False, "detail": ""}
        rc, det = _wlb._live_send(ws17, "hi", _ap.Namespace(chat="通道测试", conv_id="", allow_any_chat=False))
        check(rc == 0 and len(_sent) == 1, "Q12c-live-ready", f"rc={rc} sent={len(_sent)}")
    finally:
        _knock.page_ping = _orig_pp
        _knock.send_text = _orig_st

    # Q13 knock.py ping/reply/newchat 子命令存在且输出状态机字段
    _rp = subprocess.run([PY, "-X", "utf8", str(SCRIPTS / "knock.py"), "ping", "--json"],
                         capture_output=True, text=True, encoding="utf-8", timeout=30)
    try:
        _pg = json.loads(_rp.stdout.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        _pg = {}
    check(_rp.returncode in (0, 2) and "stage" in _pg and "ok" in _pg, "Q13-ping-json", _rp.stdout[-300:])
    _rr = subprocess.run([PY, "-X", "utf8", str(SCRIPTS / "knock.py"), "reply", "--json"],
                         capture_output=True, text=True, encoding="utf-8", timeout=30)
    check(_rr.returncode in (0, 2), "Q13b-reply-rc", (_rr.stdout + _rr.stderr)[-300:])
    run(["knock.py", "--help"], rc=0, contains="newchat", label="Q13c-newchat-help")

    # Q14 status/board JSON 带页面状态机快照
    _st_out = run(["wlb.py", "status", str(ws17), "--json"], rc=0, label="Q14-status-json")
    _bd_out = run(["wlb.py", "board", str(ws17), "--json"], rc=0, label="Q14b-board-json")
    try:
        _sp = json.loads(_st_out).get("page", {})
        _bp = json.loads(_bd_out).get("page", {})
        check("stage" in _sp, "Q14c-status-page", _st_out[-200:])
        check("stage" in _bp, "Q14d-board-page", _bd_out[-200:])
    except Exception as e:  # noqa: BLE001
        check(False, "Q14c-status-page", str(e))

    # Q15 --watch 参数与 _wb_msg_summary 摘要字段
    _sm = _wlb._wb_msg_summary(ws17, qtid)
    check(isinstance(_sm, dict) and all(k in _sm for k in ("box", "unread", "pending_ask", "unacked", "urgent", "pending_urgent")),
          "Q15-summary-keys", str(_sm))
    check("[URGENT]" in _wlb._msg_line({"type": "risk", "id": "DB-x", "task": qtid, "from": "doubao",
                                        "urgency": "urgent", "ts": "t", "text": "x"}),
          "Q15b-msg-line-urgent", "")

    # ================= R. 豆包第三批复核四项修正 =================
    # R1 chat_stop 归属 fail-closed（无 --chat/--conv-id 不点当前页的停止键）
    _ok_r1, _why_r1 = _knock.chat_stop("", "")
    check(not _ok_r1 and "ABORT_NO_CHAT_GUARD" in _why_r1, "R1-stop-guard", f"{_ok_r1} {_why_r1}")

    # R2 ask live 失败 → 补 timeout 收尾（游标不被 pending 挡住），--on-timeout blocked 时写 blocked DONE
    ws18 = Path(tempfile.mkdtemp(prefix="wlb_r_"))
    run(["wlb.py", "init", str(ws18)], rc=0, label="R0-init")
    _r2out = run(["wlb.py", "send", str(ws18), "--title", "复核修正", "--brief", "-",
                  "--columns", "A", "--key", "A"], rc=0, stdin="修正复核说明。\n", label="R2-send")
    rtid = [ln for ln in _r2out.splitlines() if "已建任务" in ln][0].split()[2]
    (ws18 / "chat.json").write_text(json.dumps({"conv_id": "1", "title_keyword": "通道测试"}), encoding="utf-8")
    _orig_live = _wlb._live_send
    _ap2 = __import__("argparse")
    import io as _io2
    import contextlib as _cl2
    try:
        _wlb._live_send = lambda w, text, a, tid="": (3, "模拟 live 失败：切窗")
        def _ask_ns(**kw):
            d = {"ws": str(ws18), "task": rtid, "text": "复核提问", "default": "A", "options": "",
                 "timeout": 0.2, "on_timeout": "", "urgency": "normal", "live": True,
                 "chat": "通道测试", "conv_id": "", "allow_any_chat": False, "chat_strict": False}
            d.update(kw)
            return _ap2.Namespace(**d)
        buf = _io2.StringIO()
        with _cl2.redirect_stdout(buf):
            rc = _wlb.cmd_ask(_ask_ns())
        out = buf.getvalue()
        check(rc == 3, "R2b-ask-live-rc", f"rc={rc} {out[-300:]}")
        j = json.loads(out.strip().splitlines()[-1])
        check(j.get("live_failed") is True, "R2c-ask-live-json", out[-300:])
        _asks = [m for m in _msgbox.all_msgs(ws18, "to_doubao")
                 if m.get("type") == "ask" and m.get("from") == "workbuddy"]
        check(bool(_asks) and any(m.get("type") == "timeout" and m.get("reply_to") == _asks[-1]["id"]
                                  and "live 投递失败" in str(m.get("text", ""))
                                  for m in _msgbox.all_msgs(ws18, "to_doubao")),
              "R2d-ask-live-timeout-tail", str(_msgbox.all_msgs(ws18, "to_doubao"))[-400:])
        buf2 = _io2.StringIO()
        with _cl2.redirect_stdout(buf2):
            rc2 = _wlb.cmd_ask(_ask_ns(text="复核提问2", default="blocked"))
        j2 = json.loads(buf2.getvalue().strip().splitlines()[-1])
        check(rc2 == 3 and j2.get("blocked") is True, "R2f-ask-blocked-done", buf2.getvalue()[-300:])
    finally:
        _wlb._live_send = _orig_live

    # R3 notify 10 分钟内容指纹去重 + --force 绕过
    out = run(["wlb.py", "notify", str(ws18), "--task", rtid, "--type", "note", "--text", "去重复核"],
              rc=0, contains="已写入", label="R3-notify-1")
    out = run(["wlb.py", "notify", str(ws18), "--task", rtid, "--type", "note", "--text", "去重复核"],
              rc=0, contains="幂等跳过", label="R3b-notify-dedup")
    out = run(["wlb.py", "notify", str(ws18), "--task", rtid, "--type", "note", "--text", "去重复核", "--force"],
              rc=0, contains="已写入", label="R3c-notify-force")
    _notes = [m for m in _msgbox.all_msgs(ws18, "to_doubao") if m.get("type") == "note"
              and m.get("text") == "去重复核"]
    check(len(_notes) == 2, "R3d-notify-two-records", f"期望 2 条（去重+force），实际 {len(_notes)}")

    # R4 sub.py notify 不接受 stop；msg --help 标明只读/游标语义
    run(["sub.py", "notify", str(ws18), "--task", rtid, "--type", "stop", "--text", "x"],
        rc=1, contains="stop 是主控叫停指令", label="R4-sub-no-stop")
    _h = run(["wlb.py", "msg", "--help"], rc=0, label="R4b-msg-help")
    check("不推进游标" in _h and "只读" in _h, "R4c-msg-help-semantics", _h[-300:])

    shutil.rmtree(ws18, ignore_errors=True)
    # ================= S. 第四批：report/reports/watch/serve/guard/autostart/collect sha/测试体系 =================
    import hashlib as _hl
    import socket as _sock
    import urllib.request as _ur
    import urllib.error as _ur_err
    import urllib.parse as _urp
    ws19 = Path(tempfile.mkdtemp(prefix="wlb_s_"))
    run(["wlb.py", "init", str(ws19)], rc=0, label="S0-init")
    _so = run(["wlb.py", "send", str(ws19), "--title", "第四批测试", "--brief", "-",
               "--columns", "A", "--key", "A"], rc=0, stdin="第四批说明。\n", label="S1-send")
    stid = [ln for ln in _so.splitlines() if "已建任务" in ln][0].split()[2]

    # S2 report：agent=workbuddy + pct 夹取 warning；非法参数 rc=1 不落盘
    out = run(["wlb.py", "report", str(ws19), "--task", stid, "--pct", "150",
               "--stage", "parse", "--text", "主控补报"], rc=0, contains="WARNING", label="S2-report-clamp")
    _reps = _wlb._read_reports(ws19)
    check(bool(_reps) and _reps[-1]["agent"] == "workbuddy" and _reps[-1]["pct"] == 100
          and _reps[-1].get("limit_warning"), "S2b-report-agent-clamp", str(_reps[-1:]))
    _n0 = len(_reps)
    run(["wlb.py", "report", str(ws19), "--task", stid, "--pct", "12.5", "--stage", "read"], rc=1, label="S2c-bad-pct")
    run(["wlb.py", "report", str(ws19), "--task", stid, "--pct", "10", "--stage", "nope"], rc=1, label="S2d-bad-stage")
    run(["wlb.py", "report", str(ws19), "--pct", "10", "--stage", "read"], rc=1, label="S2e-no-task")
    check(len(_wlb._read_reports(ws19)) == _n0, "S2f-no-write-on-error", "非法参数仍落盘")
    for _i in range(3):
        run(["wlb.py", "report", str(ws19), "--task", stid, "--pct", str(10 + _i),
             "--stage", "read", "--text", f"补报{_i}"], rc=0, label=f"S3-prep-{_i}")
    out = run(["wlb.py", "reports", str(ws19), "3", "--json"], rc=0, contains="reports", label="S3-reports-json")
    check(len(json.loads(out.strip().splitlines()[-1])["reports"]) == 3, "S3b-reports-limit", out[-200:])

    # S4 watch：报告箱新增 → kind=report 事件（--json）
    import threading as _th2
    wbuf = {}
    def _watch():
        wbuf["r"] = subprocess.run([PY, "-X", "utf8", str(SCRIPTS / "wlb.py"), "watch", str(ws19),
                                    "--duration", "3", "--interval", "0.2", "--json"],
                                   capture_output=True, text=True, encoding="utf-8", timeout=30)
    _tw = _th2.Thread(target=_watch, daemon=True); _tw.start()
    time.sleep(0.6)
    run(["wlb.py", "report", str(ws19), "--task", stid, "--pct", "30", "--stage", "write", "--text", "watch事件"],
        rc=0, label="S4a-report-for-watch")
    _tw.join(timeout=20)
    _wlines = [ln for ln in (wbuf["r"].stdout or "").splitlines() if ln.strip().startswith("{")]
    check(any(json.loads(ln).get("kind") == "report" and "watch事件" in str(json.loads(ln).get("data", {}))
              for ln in _wlines), "S4-watch-report-event", str(_wlines)[-400:])

    # S5 serve：127.0.0.1 + 403 未接管 + 400 非法 + pct 夹取 warning + GET /reports
    _sck = _sock.socket(); _sck.bind(("127.0.0.1", 0)); _sport = _sck.getsockname()[1]; _sck.close()
    sp = subprocess.Popen([PY, "-X", "utf8", str(SCRIPTS / "wlb.py"), "serve",
                           "--port", str(_sport), "--ws", str(ws19)],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
    try:
        for _ in range(30):
            try:
                with _ur.urlopen(f"http://127.0.0.1:{_sport}/health", timeout=0.5) as r:
                    if r.status == 200:
                        break
            except Exception:  # noqa: BLE001
                time.sleep(0.2)

        def _http(path, payload=None):
            data = json.dumps(payload).encode("utf-8") if payload is not None else None
            req = _ur.Request(f"http://127.0.0.1:{_sport}{path}", data=data,
                              headers={"Content-Type": "application/json"}, method="POST" if data else "GET")
            try:
                with _ur.urlopen(req, timeout=3) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except _ur_err.HTTPError as e:
                return e.code, json.loads(e.read().decode("utf-8"))

        c1, d1 = _http("/report", {"agent": "doubao", "task": stid, "pct": 40, "stage": "read",
                                   "text": "HTTP 上报", "ws": str(ws19)})
        check(c1 == 200 and d1.get("ok"), "S5-serve-post", f"{c1} {d1}")
        c2, _ = _http("/report", {"task": stid, "pct": "12.5", "stage": "read", "ws": str(ws19)})
        c3, _ = _http("/report", {"task": stid, "pct": 10, "stage": "bad", "ws": str(ws19)})
        c4, _ = _http("/report", {"pct": 10, "stage": "read", "ws": str(ws19)})
        check(c2 == 400 and c3 == 400 and c4 == 400, "S5b-serve-400", f"{c2} {c3} {c4}")
        c5, d5 = _http("/report", {"task": stid, "pct": 180, "stage": "write", "text": "越界", "ws": str(ws19)})
        check(c5 == 200 and d5.get("pct") == 100 and "warning" in d5, "S5c-serve-clamp", f"{c5} {d5}")
        c6, _ = _http(f"/reports?ws={_urp.quote(str(Path(tempfile.mkdtemp(prefix='wlb_unserved_'))))}")
        check(c6 == 403, "S5d-serve-403", str(c6))
        c7, d7 = _http(f"/reports?ws={_urp.quote(str(ws19))}&n=5")
        check(c7 == 200 and any(r.get("text") == "HTTP 上报" for r in d7.get("reports", [])),
              "S5e-serve-get-reports", f"{c7} {str(d7)[-200:]}")
    finally:
        sp.terminate()
        try:
            sp.wait(timeout=5)
        except subprocess.TimeoutExpired:
            sp.kill()

    # S6 guard：ready 不拉起；home 只告警不拉起；autostart status 只读 + 标记检查
    _orig_pp4 = _knock.page_ping
    _spawn_calls = []
    _orig_spawn = _wlb.subprocess.run
    try:
        _knock.page_ping = lambda: {"ok": True, "stage": "ready", "conv": "1", "busy": False}
        _rc6 = _wlb.cmd_guard(_ap.Namespace(watch=False, interval=1.0, log=str(ws19 / "logs" / "guard.log")))
        check(_rc6 == 0 and (ws19 / "logs" / "guard.log").exists(), "S6-guard-ready", f"rc={_rc6}")
        _knock.page_ping = lambda: {"ok": False, "stage": "home", "detail": "首页"}
        _rc6b = _wlb.cmd_guard(_ap.Namespace(watch=False, interval=1.0, log=str(ws19 / "logs" / "guard.log")))
        check(_rc6b == 2 and "spawn" not in (ws19 / "logs" / "guard.log").read_text(encoding="utf-8"),
              "S6b-guard-home-no-kill", f"rc={_rc6b}")
    finally:
        _knock.page_ping = _orig_pp4
    run(["wlb.py", "autostart", "status"], rc=0, contains="启动项", label="S7-autostart-status")
    run(["wlb.py", "autostart", "bogus"], rc=1, label="S7b-autostart-bad")
    check("wb-lead-collab" in _wlb._autostart_content() and "guard --watch" in _wlb._autostart_content(),
          "S7c-autostart-marker", "")

    # S8 doctor --anchors（静态清单不含不存在的 _ONE.json）
    _da = run(["wlb.py", "doctor", "--anchors"], rc=None, label="S8-doctor-anchors") if False else ""
    _r8 = subprocess.run([PY, "-X", "utf8", str(SCRIPTS / "wlb.py"), "doctor", "--anchors"],
                         capture_output=True, text=True, encoding="utf-8", timeout=60)
    check(_r8.returncode in (0, 2) and "锚点自检" in (_r8.stdout or "") and "_ONE.json" not in (_r8.stdout or ""),
          "S8-doctor-anchors", f"rc={_r8.returncode} {(_r8.stdout or '')[-300:]}")

    # S9 collect --expect-sha256：错误 sha 拒绝且保持 passed/DONE 不变；正确 sha 归档
    fake_doubao_done(ws19, stid, rows=3)
    run(["wlb.py", "verify", str(ws19), stid], rc=0, label="S9-verify")
    _done_p = ws19 / json.loads((ws19 / "state.json").read_text(encoding="utf-8-sig"))["tasks"][stid]["done_file"]
    _done_before = _done_p.read_bytes()
    _out_p = ws19 / json.loads((ws19 / "state.json").read_text(encoding="utf-8-sig"))["tasks"][stid]["outputs"][0]["path"]
    _sha = _hl.sha256(_out_p.read_bytes()).hexdigest()
    run(["wlb.py", "collect", str(ws19), stid, "--expect-sha256", "0" * 64], rc=1,
        contains="期望", label="S9b-collect-bad-sha")
    _st9 = json.loads((ws19 / "state.json").read_text(encoding="utf-8-sig"))
    check(_st9["tasks"][stid]["status"] == "passed" and _done_p.read_bytes() == _done_before
          and not (ws19 / "shared" / stid).exists(), "S9c-collect-keeps-passed", "失败时改了状态/DONE/归档")
    run(["wlb.py", "collect", str(ws19), stid, "--expect-sha256", "  " + _sha.upper() + " "], rc=0,
        contains="校验通过", label="S9d-collect-good-sha")
    check((ws19 / "shared" / stid).is_dir(), "S9e-collect-archived", "正确 sha 未归档")

    # S10 live_run.py 安全闸：缺 --live-chat-json / 指向协作会话 → rc=2
    _r10a = subprocess.run([PY, "-X", "utf8", str(SCRIPTS / "tests" / "live" / "live_run.py")],
                           capture_output=True, text=True, encoding="utf-8", timeout=30)
    check(_r10a.returncode == 2, "S10-live-requires-chat-json", (_r10a.stdout + _r10a.stderr)[-200:])
    _badcj = ws19 / "main_chat.json"
    _badcj.write_text(json.dumps({"conv_id": "38463420128668674", "title_keyword": "通道测试"}), encoding="utf-8")
    _r10b = subprocess.run([PY, "-X", "utf8", str(SCRIPTS / "tests" / "live" / "live_run.py"),
                            "--live-chat-json", str(_badcj)],
                           capture_output=True, text=True, encoding="utf-8", timeout=30)
    check(_r10b.returncode == 2 and "禁止操作" in (_r10b.stdout + _r10b.stderr),
          "S10b-live-rejects-main-chat", (_r10b.stdout + _r10b.stderr)[-200:])

    # S11 两次采样锚点漂移判据（豆包终审可选改进）
    h1, w1, _ = _wlb._doctor_anchor_drift({"both": True, "brk": True, "send": True, "text_len": 10},
                                           {"both": False, "brk": False, "send": True, "text_len": 10})
    h2, w2, _ = _wlb._doctor_anchor_drift({"both": False, "brk": True, "send": False, "text_len": 10},
                                           {"both": False, "brk": True, "send": False, "text_len": 10})
    h3, w3, _ = _wlb._doctor_anchor_drift({"both": False, "brk": False, "send": False, "text_len": 10},
                                           {"both": False, "brk": False, "send": False, "text_len": 10})
    h4, w4, _ = _wlb._doctor_anchor_drift({"both": False, "brk": True, "send": False, "text_len": 10},
                                           {"both": False, "brk": True, "send": False, "text_len": 20})
    check(h1 and not w1, "S11-hard-conflict", "send+break 同时可见未标红")
    check(not h2 and w2, "S11b-soft-drift", "两次 break 可见且文本未增长未告警")
    check(not h3 and not w3, "S11c-no-conflict", "空闲态误报")
    check(not h4 and not w4, "S11d-growing-not-drift", "文本在增长时误告警")

    shutil.rmtree(ws19, ignore_errors=True)
    # ================= T. 联合 bug 检测：B1/B2 回归 + 坏数据边界 + 开关有效性 =================
    import io as _io3
    import contextlib as _cl3
    ws20 = Path(tempfile.mkdtemp(prefix="wlb_t_"))
    run(["wlb.py", "init", str(ws20)], rc=0, label="T0-init")

    # T1 B1 正向：--allow-any-chat 无 chat.json → 临时锁定当前页 conv，成功发送、不回写 chat.json、audit 留痕
    _orig_pp5, _orig_send5 = _knock.page_ping, _knock.send_text
    _sent5 = []
    try:
        _knock.page_ping = lambda *a, **k: {"ok": True, "stage": "ready", "conv": "888001",
                                            "title": "当前页", "busy": False, "ed": 1}
        _knock.send_text = lambda text, want_conv="", kw="": (_sent5.append((want_conv, kw)), (True, "ok"))[-1]
        _buf5 = _io3.StringIO()
        with _cl3.redirect_stdout(_buf5):
            rct, _dett = _wlb._live_send(ws20, "hello", _ap.Namespace(chat="", conv_id="", allow_any_chat=True,
                                                                       chat_strict=False))
        check(rct == 0 and _sent5 == [("888001", "")], "T1-B1-lock-current", f"rc={rct} sent={_sent5}")
        check(not (ws20 / "chat.json").exists(), "T1b-B1-no-chat-json-write", "不应回写 chat.json")
        _aud5 = (ws20 / "logs" / "audit.jsonl").read_text(encoding="utf-8")
        check('"event": "allow_any_chat"' in _aud5 and '"conv": "888001"' in _aud5,
              "T1c-B1-audit", _aud5[-300:])
        # T2 B1 负向：当前页 home 或无 conv → 拒绝盲发（send_text 不被调用）
        _sent5.clear()
        _knock.page_ping = lambda *a, **k: {"ok": False, "stage": "home", "conv": "", "detail": "首页"}
        with _cl3.redirect_stdout(_io3.StringIO()):
            rc2t, det2t = _wlb._live_send(ws20, "hello", _ap.Namespace(chat="", conv_id="", allow_any_chat=True,
                                                                        chat_strict=False))
        check(rc2t == 3 and not _sent5 and "拒绝盲发" in det2t, "T2-B1-reject-home", f"rc={rc2t} sent={_sent5}")
    finally:
        _knock.page_ping, _knock.send_text = _orig_pp5, _orig_send5

    # T3 B2 no_page 分类：无归属 + CDP 在线但无聊天页 → no_page；带归属 → wrong_chat 且显示目标
    _orig_alive, _orig_any = _knock.cdp_alive, _knock.find_any_chat_page
    try:
        _knock.cdp_alive = lambda p: True
        _knock.find_any_chat_page = lambda p: None
        pg_np = _knock.page_ping()
        pg_wc = _knock.page_ping("123", "")
        check(pg_np.get("stage") == "no_page" and "目标 conv=-" not in str(pg_np.get("detail", "")),
              "T3-B2-no-page", str(pg_np))
        check(pg_wc.get("stage") == "wrong_chat" and "目标 conv=123" in str(pg_wc.get("detail", "")),
              "T3b-B2-wrong-chat-target", str(pg_wc))
        check("no_page" in _knock.CHAT_RECOVERY, "T3c-B2-recovery", "")
    finally:
        _knock.cdp_alive, _knock.find_any_chat_page = _orig_alive, _orig_any

    # T4 B2 guard 连续 3 次 no_page → ERROR 升级且不 spawn
    _orig_pp6, _orig_sleep6 = _knock.page_ping, _wlb.time.sleep
    _glog = ws20 / "logs" / "guard_no_page.log"
    try:
        _knock.page_ping = lambda: {"ok": False, "stage": "no_page", "detail": "无聊天页"}
        _cnt = [0]
        def _sleep6(sec):
            _cnt[0] += 1
            if _cnt[0] >= 3:
                raise KeyboardInterrupt()
        _wlb.time.sleep = _sleep6
        try:
            with _cl3.redirect_stdout(_io3.StringIO()):
                _wlb.cmd_guard(_ap.Namespace(watch=True, interval=0.01, log=str(_glog)))
        except KeyboardInterrupt:
            pass
        txt = _glog.read_text(encoding="utf-8")
        check("ERROR" in txt and "连续 3 次无聊天页" in txt and "动作=spawn" not in txt,
              "T4-B2-guard-escalate", txt[-400:])
    finally:
        _knock.page_ping, _wlb.time.sleep = _orig_pp6, _orig_sleep6

    # T5 开关有效性契约：同工作区开/关对照，证明开关真的改变行为（不只是被解析）
    out_off = run(["wlb.py", "reports", str(ws20), "5"], rc=0, label="T5a-flag-off")
    out_on = run(["wlb.py", "reports", str(ws20), "5", "--json"], rc=0, label="T5b-flag-on")
    check(out_off != out_on and out_on.strip().startswith("{"), "T5-flag-json-effective", "")
    out_d = run(["wlb.py", "doctor"], rc=0, label="T5c-flag-off-anchors")
    out_a = run(["wlb.py", "doctor", "--anchors"], rc=0, label="T5d-flag-on-anchors")
    check("锚点自检" not in out_d and "锚点自检" in out_a, "T5b-flag-anchors-effective", "")

    # T6 报告箱坏数据：半行/坏 UTF-8/无换行尾行/pct 乱填 → _read_reports 不崩且保留合法行
    rp = _wlb.report_file(ws20)
    with rp.open("ab") as f:
        f.write(b'{"agent":"doubao","task":"X","pct":50,"stage":"read","text":"no-newline"')
        f.write(b'\n\xff\xfe bad utf8 line\n')
        f.write(json.dumps({"agent": "doubao", "task": "X", "pct": "50", "stage": "read",
                            "rid": "t6valid", "text": "字符串pct"}).encode("utf-8") + b"\n")
    _r6 = _wlb._read_reports(ws20)
    check(any(m.get("rid") == "t6valid" for m in _r6), "T6-report-bad-lines", str(_r6)[-300:])
    for _bad in ("nan", "inf", "12.5", ""):
        run(["wlb.py", "report", str(ws20), "--task", "X", "--pct", _bad, "--stage", "read"],
            rc=1, label=f"T6b-bad-pct-{_bad}")
    run(["wlb.py", "report", str(ws20), "--task", "X", "--pct", "-1", "--stage", "read"],
        rc=0, contains="WARNING", label="T6b-clamp-low")
    run(["wlb.py", "report", str(ws20), "--task", "X", "--pct", "101", "--stage", "read"],
        rc=0, contains="WARNING", label="T6b-clamp-high")
    _clamped = _wlb._read_reports(ws20)
    check(sum(1 for m in _clamped if m.get("rid") and m.get("pct") == 0 and m.get("limit_warning")) >= 1
          and sum(1 for m in _clamped if m.get("rid") and m.get("pct") == 100 and m.get("limit_warning")) >= 1,
          "T6c-clamp-values", str(_clamped[-3:]))

    # T7 消息箱坏行 + 游标超前：read_new_ex 重置不崩；unread 容错
    mb = _msgbox.file_path(ws20, "to_doubao")
    mb.parent.mkdir(parents=True, exist_ok=True)
    with mb.open("ab") as f:
        f.write(b"{broken json\n")
        f.write(json.dumps(_msgbox.make_msg("workbuddy", "X", "note", "ok line")).encode("utf-8") + b"\n")
    (_msgbox.cursor_path(ws20, "doubao")).parent.mkdir(parents=True, exist_ok=True)
    (_msgbox.cursor_path(ws20, "doubao")).write_text(json.dumps({"offset": 999999, "last_id": "x"}), encoding="utf-8")
    new7, cur7, reset7, reason7 = _msgbox.read_new_ex(ws20, "doubao")
    check(reset7 and reason7 == "offset_overflow" and any(m.get("text") == "ok line" for m in new7),
          "T7-msgbox-cursor-overflow", f"reset={reset7} reason={reason7} n={len(new7)}")
    check(isinstance(_msgbox.unread(ws20, "to_doubao"), list), "T7b-msgbox-bad-line", "")

    # T8 DONE 指纹防重放：verify 通过后改结果文件 → 再次 verify 必须失败
    _o8 = run(["wlb.py", "send", str(ws20), "--title", "防重放", "--brief", "-",
               "--columns", "A", "--key", "A"], rc=0, stdin="防重放说明\n", label="T8-send")
    tid8 = [ln for ln in _o8.splitlines() if "已建任务" in ln][0].split()[2]
    fake_doubao_done(ws20, tid8, rows=3)
    run(["wlb.py", "verify", str(ws20), tid8], rc=0, label="T8-verify-pass")
    _op = ws20 / json.loads((ws20 / "state.json").read_text(encoding="utf-8-sig"))["tasks"][tid8]["outputs"][0]["path"]
    with _op.open("a", encoding="utf-8") as f:
        f.write("K9,999\n")
    run(["wlb.py", "verify", str(ws20), tid8], rc=1, label="T8b-verify-replay-reject")

    # T11 BUG-04：sub.py say 命中内容去重时输出「幂等跳过」，不再误报「已写入」
    _so11 = run(["wlb.py", "send", str(ws20), "--title", "say去重", "--brief", "-",
                 "--columns", "A", "--key", "A"], rc=0, stdin="say 去重说明\n", label="T11-send")
    tid11 = [ln for ln in _so11.splitlines() if "已建任务" in ln][0].split()[2]
    o1 = run(["sub.py", "say", str(ws20), "--task", tid11, "--type", "note", "--text", "S-03 去重测试"],
             rc=0, contains="已写入", label="T11-say-first")
    _n11 = len(_msgbox.all_msgs(ws20, "to_workbuddy"))
    o2 = run(["sub.py", "say", str(ws20), "--task", tid11, "--type", "note", "--text", "S-03 去重测试"],
             rc=0, contains="幂等跳过", label="T11-say-second")
    check("已写入" not in o2 and len(_msgbox.all_msgs(ws20, "to_workbuddy")) == _n11,
          "T11-say-dedup-output", o2[-300:])

    # T10 BUG-03：执行方 sub.py ask 每任务 5 次限额（之前只数主控方向，豆包可无限提问）
    _a10 = run(["wlb.py", "send", str(ws20), "--title", "ask限额", "--brief", "-",
                "--columns", "A", "--key", "A"], rc=0, stdin="限额说明\n", label="T10-send")
    tid10 = [ln for ln in _a10.splitlines() if "已建任务" in ln][0].split()[2]
    for _i in range(5):
        run(["sub.py", "ask", str(ws20), "--task", tid10, "--text", f"S-05 限额提问{_i}",
             "--default", "A", "--timeout", "0.1"], rc=0, label=f"T10-ask-{_i}")
    out = run(["sub.py", "ask", str(ws20), "--task", tid10, "--text", "S-05 第6次",
               "--default", "A", "--timeout", "0.1"], rc=1, contains="上限", label="T10b-ask-limit")
    check(_msgbox.ask_count(ws20, tid10, from_agent="doubao") == 5
          and _msgbox.ask_count(ws20, tid10, from_agent="workbuddy") == 0,
          "T10c-ask-count-direction", str(_msgbox.ask_count(ws20, tid10, from_agent="doubao")))

    # T9 中文+空格路径：init/send/report/reports 全可用
    ws21 = Path(tempfile.mkdtemp(prefix="wlb 中文 测试 "))
    run(["wlb.py", "init", str(ws21)], rc=0, label="T9-init-space-cn")
    run(["wlb.py", "report", str(ws21), "--task", "T0", "--pct", "5", "--stage", "read", "--text", "中文路径"],
        rc=0, contains="已写", label="T9b-report-space-cn")
    run(["wlb.py", "reports", str(ws21), "3"], rc=0, contains="中文路径", label="T9c-reports-space-cn")
    shutil.rmtree(ws21, ignore_errors=True)
    shutil.rmtree(ws20, ignore_errors=True)

    # 清理
    shutil.rmtree(ws17, ignore_errors=True)
    for w in (ws, ws2, ws3, ws4, ws5, ws6, ws7, ws8, ws9, ws10, ws11, ws12, ws13, ws14, ws15, ws16):
        shutil.rmtree(w, ignore_errors=True)

    print("=" * 60)
    print(f"通过 {PASSES[0]} 项；失败 {len(FAILS)} 项")
    for f_ in FAILS:
        print("----")
        print(f_)
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
