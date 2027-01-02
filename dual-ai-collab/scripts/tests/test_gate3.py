#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Gate3 离线测试（报告箱观察侧统一 + stage/心跳接入卡住检测；不碰真实 agent）：
  A. bridge 解码统一：UTF-8 BOM / UTF-16 报告箱都能读；dab._task_reports 同样能读；append_report 带 stage；format_event 显示阶段
  B. ReportWatcher(ws_list)：多报告箱增量、事件带 task/pct/stage/ws、不混入全局旧箱；--ws 可重复
  C. HTTP：/reports?ws=、/health 返 boxes/ws、POST /report 收 stage
  D. escort：新增报告重置卡住计时；无报告时卡住告警只打一次；页面在变但报告停滞只预警不 auto-stop
  E. stage 进 verify 输出与验收摘要
跑法：python -X utf8 tests\\test_gate3.py
"""
import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import urllib.error
from pathlib import Path

TESTS = Path(__file__).resolve().parent
BASE = TESTS.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(TESTS))

tmp_path = Path(tempfile.mkdtemp(prefix="gate3_"))
os.environ["DAB_REPORT_DIR"] = str(tmp_path)

import bridge  # noqa: E402
import dab  # noqa: E402
import test_v4_offline as T  # noqa: E402

OK = 0
FAIL = 0


def check(name, cond, detail=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  [通过] {name}")
    else:
        FAIL += 1
        print(f"  [失败] {name} :: {detail}")


def jline(**kw):
    return json.dumps(kw, ensure_ascii=False)


def main():
    # ==================================================================== A. 解码统一
    print("A. 报告箱解码统一 / stage 字段")
    wsA = tmp_path / "wsA"
    wsB = tmp_path / "wsB"
    boxA = Path(bridge.report_file_for(str(wsA)))
    boxB = Path(bridge.report_file_for(str(wsB)))
    boxA.parent.mkdir(parents=True, exist_ok=True)
    boxB.parent.mkdir(parents=True, exist_ok=True)
    tid = "T20261227-901"

    linesA = [
        jline(agent="workbuddy", task=tid, pct=0, stage="read", text="开始读输入", ws=str(wsA)),
        jline(agent="workbuddy", task=tid, pct=40, stage="parse", text="解析中", ws=str(wsA)),
    ]
    boxA.write_bytes(("\n".join(linesA) + "\n").encode("utf-8-sig"))
    linesB = [
        jline(agent="workbuddy", task=tid, pct=70, stage="write", text="写结果", ws=str(wsB)),
        jline(agent="workbuddy", task=tid, pct=100, stage="verify", text="自检完", ws=str(wsB)),
    ]
    boxB.write_bytes(("\n".join(linesB) + "\r\n").encode("utf-16"))

    rA = bridge.read_reports(10, ws=str(wsA))
    check("A1 UTF-8 BOM 箱读回 2 条且 stage 保留",
          len(rA) == 2 and rA[0].get("stage") == "read" and rA[1].get("stage") == "parse" and rA[0].get("text") == "开始读输入", rA)
    rB = bridge.read_reports(10, ws=str(wsB))
    check("A2 UTF-16 箱读回 2 条且中文/stage 正确",
          len(rB) == 2 and rB[1].get("stage") == "verify" and rB[1].get("text") == "自检完", rB)
    dA = dab._task_reports(wsA, tid)
    dB = dab._task_reports(wsB, tid)
    check("A3 dab._task_reports 能读 UTF-8 BOM 箱", len(dA) == 2 and dA[0].get("stage") == "read", dA)
    check("A4 dab._task_reports 能读 UTF-16 箱", len(dB) == 2 and dB[-1].get("stage") == "verify", dB)
    # A5：坏字节混在 UTF-8 文件里 → 坏行降级，好行字段完整（v4.8 收紧断言）
    bad = Path(bridge.report_file_for(str(tmp_path / "wsBad")))
    bad.parent.mkdir(parents=True, exist_ok=True)
    good_line = jline(agent="workbuddy", task=tid, pct=5, stage="read", text="好行")
    bad.write_bytes((good_line + "\n").encode("utf-8") + b"\xff\xfe\x00bad\n" + (jline(agent="workbuddy", task=tid, pct=9, stage="verify", text="尾行") + "\n").encode("utf-8"))
    try:
        rbad = bridge.read_reports(10, ws=str(tmp_path / "wsBad"))
        good_recs = [x for x in rbad if x.get("task") == tid and x.get("stage")]
        bad_ok = len(rbad) == 3 and any(x.get("text") == "好行" and x.get("pct") == 5 and x.get("stage") == "read" for x in rbad) \
            and any(x.get("text") == "尾行" and x.get("stage") == "verify" for x in rbad) \
            and any("text" in x and "stage" not in x for x in rbad) and len(good_recs) == 2
    except Exception as e:  # noqa: BLE001
        bad_ok = False
        rbad = str(e)
    check("A5 坏行降级且前后好行字段完整（stage/pct 不丢）", bad_ok, rbad)
    # A5b：UTF-16 坏代理不崩（允许降级为 text 记录）
    bad16 = Path(bridge.report_file_for(str(tmp_path / "wsBad16")))
    bad16.parent.mkdir(parents=True, exist_ok=True)
    bad16.write_bytes(b"\xff\xfe" + b"\x00\xd8" * 6 + b"\n\x00")
    try:
        rbad16 = bridge.read_reports(10, ws=str(tmp_path / "wsBad16"))
        ok16 = isinstance(rbad16, list)
        det16 = rbad16
    except Exception as e:  # noqa: BLE001
        ok16 = False
        det16 = str(e)
    check("A5b UTF-16 坏代理字节不崩", ok16, det16)

    rec = bridge.append_report(text="阶段测试", agent="workbuddy", task=tid, pct=50, ws=str(tmp_path / "wsC"), stage="write")
    check("A6 append_report(stage=) 落盘带 stage 与 ws",
          rec.get("stage") == "write" and rec.get("ws", "").endswith("wsC"), rec)
    # A6b：UTF-16 箱经 append_report 连续追加 2 条，字段/stage 完整（v4.8 P1-2）
    wsE16 = tmp_path / "wsEnc16"
    b16 = Path(bridge.report_file_for(str(wsE16)))
    b16.parent.mkdir(parents=True, exist_ok=True)
    b16.write_bytes((jline(agent="workbuddy", task=tid, pct=10, stage="read", text="第一条", ws=str(wsE16)) + "\n").encode("utf-16"))
    bridge.append_report(text="第二条", agent="workbuddy", task=tid, pct=60, ws=str(wsE16), stage="write")
    bridge.append_report(text="第三条", agent="workbuddy", task=tid, pct=100, ws=str(wsE16), stage="verify")
    r16 = bridge.read_reports(10, ws=str(wsE16))
    check("A6b UTF-16 箱追加 2 条后 3 条字段/stage 全完整、BOM 保留",
          len(r16) == 3 and [x.get("text") for x in r16] == ["第一条", "第二条", "第三条"]
          and [x.get("stage") for x in r16] == ["read", "write", "verify"]
          and [x.get("pct") for x in r16] == [10, 60, 100] and b16.read_bytes()[:2] == b"\xff\xfe", r16)
    d16 = dab._task_reports(wsE16, tid)
    check("A6c dab._task_reports 同样读到 UTF-16 追加后的 3 条", len(d16) == 3 and d16[-1].get("stage") == "verify", d16)
    # A6d：UTF-8 BOM 箱追加后 BOM 不重复、字段完整
    wsEB = tmp_path / "wsEncBom"
    bb = Path(bridge.report_file_for(str(wsEB)))
    bb.parent.mkdir(parents=True, exist_ok=True)
    bb.write_bytes((jline(agent="workbuddy", task=tid, pct=10, stage="read", text="甲") + "\n").encode("utf-8-sig"))
    bridge.append_report(text="乙", agent="workbuddy", task=tid, pct=90, ws=str(wsEB), stage="verify")
    rb2 = bridge.read_reports(10, ws=str(wsEB))
    raw_b = bb.read_bytes()
    check("A6d UTF-8 BOM 箱追加 1 条后 2 条完整且 BOM 只保留行首",
          len(rb2) == 2 and rb2[-1].get("text") == "乙" and rb2[-1].get("stage") == "verify"
          and raw_b.startswith(b"\xef\xbb\xbf") and raw_b.count(b"\xef\xbb\xbf") == 1, rb2)

    fe = bridge.format_event({"ts": time.time(), "kind": "report", "agent": "workbuddy", "task": tid,
                              "pct": 50, "stage": "write", "text": "x"})
    check("A7 format_event 显示 [阶段 write]", "阶段 write" in fe, fe)
    fews = bridge.format_event({"ts": time.time(), "kind": "report", "agent": "workbuddy", "task": tid,
                                "pct": 50, "stage": "write", "ws": str(wsA), "text": "x"})
    check("A7b format_event 人类可读行带 ws=<basename>", "ws=wsA" in fews and "阶段 write" in fews, fews)
    check("A8 _last_report_sig 随新报告变化",
          dab._last_report_sig(dA[:1]) != dab._last_report_sig(dA) and dab._last_report_sig(dA) == dab._last_report_sig(list(dA)), "")
    check("A8b read_reports 限幅：n=0/-5 按 1 条返回",
          len(bridge.read_reports(0, ws=str(wsA))) == 1 and len(bridge.read_reports(-5, ws=str(wsA))) == 1, "")

    # ==================================================================== B. watcher
    print("B. ReportWatcher 多报告箱")
    wsW1 = tmp_path / "wsW1"
    wsW2 = tmp_path / "wsW2"
    b1 = Path(bridge.report_file_for(str(wsW1)))
    b2 = Path(bridge.report_file_for(str(wsW2)))
    b1.parent.mkdir(parents=True, exist_ok=True)
    b2.parent.mkdir(parents=True, exist_ok=True)
    b1.write_bytes((jline(agent="workbuddy", task="TX", pct=10, stage="read", text="旧行A", ws=str(wsW1)) + "\n").encode("utf-8-sig"))
    b2.write_bytes((jline(agent="workbuddy", task="TX", pct=20, stage="parse", text="旧行B", ws=str(wsW2)) + "\n").encode("utf-16"))
    # 全局旧箱放一条，验证不串入
    Path(bridge.REPORT_FILE).write_text(jline(agent="workbuddy", task="TX", pct=99, stage="global", text="全局旧箱") + "\n", encoding="utf-8")
    rw = bridge.ReportWatcher(ws_list=[str(wsW1), str(wsW2)])
    check("B1 启动时旧行不重复报、全局旧箱不串入", rw.poll() == [], "")
    # 往 UTF-8 BOM 箱追加（追加时保留行首 BOM）
    with open(b1, "ab") as f:
        f.write((jline(agent="workbuddy", task="TX", pct=50, stage="write", text="新行A", ws=str(wsW1)) + "\n").encode("utf-8"))
    # 往 UTF-16 箱追加一条（按 utf-16-le 续写，不加新 BOM）
    newB2 = (jline(agent="workbuddy", task="TX", pct=80, stage="verify", text="新行B", ws=str(wsW2)) + "\n")
    with open(b2, "ab") as f:
        f.write(newB2.encode("utf-16-le"))  # 无 BOM 追加，验证按已有 BOM 解码
    evs = rw.poll()
    check("B2 两箱各收到 1 条且不混入全局旧箱", len(evs) == 2 and all(e.get("task") == "TX" for e in evs), evs)
    got = {(e.get("ws", "").endswith("wsW1"), e.get("stage")): e for e in evs}
    eA = next((e for e in evs if str(e.get("ws", "")).endswith("wsW1")), {})
    eB = next((e for e in evs if str(e.get("ws", "")).endswith("wsW2")), {})
    check("B3 UTF-8 箱事件带 task/pct/stage/ws", eA.get("pct") == 50 and eA.get("stage") == "write" and eA.get("text") == "新行A", eA)
    check("B4 UTF-16 箱事件带 task/pct/stage/ws", eB.get("pct") == 80 and eB.get("stage") == "verify" and eB.get("text") == "新行B", eB)
    check("B5 再次 poll 不重复", rw.poll() == [], "")

    # ---- v4.8（P1-2）：同条数重写 / 改编码 / 截断 不再漏报
    # B8：UTF-8 BOM 箱（2 条）整文件改写成 UTF-16 同条数 2 条（内容/stage 变了）→ 必须收到 2 条 rewritten
    b1.write_bytes(("\n".join([
        jline(agent="workbuddy", task="TX", pct=55, stage="write", text="重写A1", ws=str(wsW1)),
        jline(agent="workbuddy", task="TX", pct=90, stage="verify", text="重写A2", ws=str(wsW1)),
    ]) + "\n").encode("utf-16"))
    ev8 = rw.poll()
    check("B8 同条数改编码重写（UTF-8→UTF-16）不静默漏报：收到 2 条 rewritten",
          len(ev8) == 2 and all(e.get("rewritten") is True for e in ev8)
          and [e.get("stage") for e in ev8] == ["write", "verify"] and ev8[-1].get("pct") == 90, ev8)
    check("B8b 重写后再 poll 不重复", rw.poll() == [], "")
    # B9：UTF-16 同编码同条数改内容 → 也收到 rewritten
    b2.write_bytes(("\n".join([
        jline(agent="workbuddy", task="TX", pct=21, stage="parse", text="改B1", ws=str(wsW2)),
        jline(agent="workbuddy", task="TX", pct=82, stage="verify", text="改B2", ws=str(wsW2)),
    ]) + "\n").encode("utf-16"))
    ev9 = rw.poll()
    check("B9 UTF-16 同条数改内容 → 收到 2 条 rewritten 且字段更新",
          len(ev9) == 2 and all(e.get("rewritten") is True for e in ev9)
          and ev9[0].get("pct") == 21 and ev9[1].get("text") == "改B2", ev9)
    # B10：截断到 1 条 → 整份重发（1 条 rewritten）
    b1.write_bytes((jline(agent="workbuddy", task="TX", pct=55, stage="write", text="截断只剩我", ws=str(wsW1)) + "\n").encode("utf-8"))
    ev10 = rw.poll()
    check("B10 截断到 1 条 → 收到 1 条 rewritten",
          len(ev10) == 1 and ev10[0].get("rewritten") is True and ev10[0].get("text") == "截断只剩我", ev10)

    # root 模式
    root = tmp_path / "root"
    for n in ("w1", "w2"):
        d = root / n / "报告箱"
        d.mkdir(parents=True, exist_ok=True)
        (d / "report.jsonl").write_text("", encoding="utf-8")
    rw_root = bridge.ReportWatcher(root=str(root))
    check("B6 --root 扫到 <root>/*/报告箱/report.jsonl 两个箱", len(rw_root.watched()) == 2, rw_root.watched())
    # B6b：root 运行中新建工作区 → 下一轮 poll 自动发现并发出其现有行；后续追加按增量
    nd = root / "w3" / "报告箱"
    nd.mkdir(parents=True, exist_ok=True)
    (nd / "report.jsonl").write_text((jline(agent="workbuddy", task="TN", pct=30, stage="read", text="新ws首报", ws=str(root / "w3")) + "\n"), encoding="utf-8")
    evr = rw_root.poll()
    check("B6b root 动态新增工作区被扫到并发出其现有报告",
          len(rw_root.watched()) == 3 and len(evr) == 1 and evr[0].get("task") == "TN" and evr[0].get("rewritten") is True, (rw_root.watched(), evr))
    with open(nd / "report.jsonl", "a", encoding="utf-8") as f:
        f.write(jline(agent="workbuddy", task="TN", pct=70, stage="write", text="新ws二报", ws=str(root / "w3")) + "\n")
    evr2 = rw_root.poll()
    check("B6c 动态新增箱后续追加按增量（不带 rewritten）",
          len(evr2) == 1 and evr2[0].get("pct") == 70 and not evr2[0].get("rewritten"), evr2)
    # B6d：空 root 不回落全局旧箱；显式 ws 但文件尚不存在也不回落全局
    empty_root = tmp_path / "empty_root"
    empty_root.mkdir(parents=True, exist_ok=True)
    rw_empty = bridge.ReportWatcher(root=str(empty_root))
    check("B6d 空 root → boxes=[]（不回落全局旧箱）且 poll 为空", rw_empty.watched() == [] and rw_empty.poll() == [], rw_empty.watched())
    wsGhost = tmp_path / "wsGhost"
    rw_ghost = bridge.ReportWatcher(ws_list=[str(wsGhost)])
    check("B6e 显式 ws 文件未建 → 只盯该 ws、不回落全局", len(rw_ghost.watched()) == 1 and "wsGhost" in rw_ghost.watched()[0] and rw_ghost.poll() == [], rw_ghost.watched())
    gb = Path(bridge.report_file_for(str(wsGhost)))
    gb.parent.mkdir(parents=True, exist_ok=True)
    gb.write_text(jline(agent="workbuddy", task="TG", pct=1, stage="read", text="鬼箱首报") + "\n", encoding="utf-8")
    evg = rw_ghost.poll()
    check("B6f 该 ws 箱新建后首报能收到", len(evg) == 1 and evg[0].get("text") == "鬼箱首报" and not evg[0].get("rewritten"), evg)
    # _parse_flags 重复 --ws
    pos, opt = bridge._parse_flags(["watch", "--ws", str(wsW1), "--ws", str(wsW2)])
    check("B7 --ws 可重复并逗号拼接", str(wsW1) in opt.get("ws", "") and str(wsW2) in opt.get("ws", "") and "," in opt.get("ws", ""), opt)

    # ==================================================================== C. HTTP
    print("C. HTTP 报告口多箱")
    save_ws, save_root = list(bridge._SERVE_WS), bridge._SERVE_ROOT
    bridge._SERVE_WS = [str(wsA), str(wsB)]
    bridge._SERVE_ROOT = ""
    # 未接管工作区的“机密”报告箱：任何带 ws 的读/写都应被 403 拒绝
    wsUnserved = tmp_path / "wsUnserved"
    ub = Path(bridge.report_file_for(str(wsUnserved)))
    ub.parent.mkdir(parents=True, exist_ok=True)
    ub.write_text(jline(agent="workbuddy", task="TS", pct=77, stage="secret", text="未接管工作区的机密报告") + "\n", encoding="utf-8")
    srv = bridge.http.server.ThreadingHTTPServer(("127.0.0.1", 0), bridge._ReportHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    def http_call(path, data=None):
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data,
                                         headers={"Content-Type": "application/json"} if data else {})
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
            h = json.loads(resp.read().decode("utf-8"))
        boxes = h.get("boxes") or []
        check("C1 /health 返回 boxes(wsA/wsB)、ws 列表与 ws_mode=scoped",
              h.get("ok") is True and len(boxes) == 2 and len(h.get("ws") or []) == 2
              and h.get("ws_mode") == "scoped", h)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/reports?ws={urllib.parse.quote(str(wsA))}&n=10", timeout=5) as resp:
            ra = json.loads(resp.read().decode("utf-8"))
        rs = ra.get("reports") or []
        check("C2 GET /reports?ws=wsA 只返回 wsA 的 2 条且带 stage",
              len(rs) == 2 and rs[0].get("stage") == "read" and all("wsA" in x.get("ws", "") for x in rs), ra)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/reports?ws={urllib.parse.quote(str(wsB))}&n=10", timeout=5) as resp:
            rb = json.loads(resp.read().decode("utf-8"))
        rsb = rb.get("reports") or []
        check("C3 GET /reports?ws=wsB 返回 UTF-16 箱 2 条", len(rsb) == 2 and rsb[-1].get("stage") == "verify", rb)
        # ---- v4.8（P1-1）：未接管 ws 一律 403，不泄露数据
        code_u, body_u = http_call(f"/reports?ws={urllib.parse.quote(str(wsUnserved))}&n=10")
        check("C3a GET /reports?ws=未接管 → 403 且不泄露内容",
              code_u == 403 and "机密" not in body_u and json.loads(body_u).get("error") == "ws not served", (code_u, body_u))
        code_t, body_t = http_call(f"/reports?ws={urllib.parse.quote(str(wsA) + '/../wsUnserved')}&n=10")
        check("C3b ws 含 .. 越权路径 → 403", code_t == 403 and "机密" not in body_t, (code_t, body_t))
        before_u = ub.read_bytes()
        bad_post = json.dumps({"agent": "workbuddy", "task": "TH", "pct": 1, "stage": "read",
                               "text": "越权写入", "ws": str(wsUnserved)}).encode("utf-8")
        code_p, body_p = http_call("/report", data=bad_post)
        check("C3c POST /report 未接管 ws → 403 且不落盘",
              code_p == 403 and "越权写入" not in ub.read_text(encoding="utf-8") and ub.read_bytes() == before_u, (code_p, body_p))
        # n 限幅（全局旧箱兼容：不带 ws）
        Path(bridge.REPORT_FILE).write_text("\n".join(
            jline(agent="workbuddy", task="TN", pct=i * 10, stage="read", text=f"全局{i}") for i in (1, 2, 3)) + "\n", encoding="utf-8")
        code_n0, body_n0 = http_call("/reports?n=0")
        code_nn, body_nn = http_call("/reports?n=-5")
        code_n3, body_n3 = http_call("/reports?n=2")
        code_nmax, _ = http_call("/reports?n=999999")
        check("C3d n 限幅：n=0/-5 → 1 条，n=2 → 2 条，n=999999 → 全部 3 条且 200",
              code_n0 == 200 and len(json.loads(body_n0)["reports"]) == 1
              and len(json.loads(body_nn)["reports"]) == 1
              and len(json.loads(body_n3)["reports"]) == 2
              and code_nmax == 200, (code_n0, body_n0[:80], body_nn[:80], body_n3[:80]))
        body = json.dumps({"agent": "workbuddy", "task": "TH", "pct": 30, "stage": "parse", "text": "HTTP带阶段", "ws": str(wsA)}).encode("utf-8")
        req = urllib.request.Request(f"http://127.0.0.1:{port}/report", data=body,
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            pj = json.loads(resp.read().decode("utf-8"))
        got_stage = ((pj.get("received") or {}).get("stage"))
        check("C4 POST /report 收 stage 并落盘", pj.get("ok") is True and got_stage == "parse", pj)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/reports?ws={urllib.parse.quote(str(wsA))}&n=10", timeout=5) as resp:
            ra2 = json.loads(resp.read().decode("utf-8"))
        check("C5 HTTP 写入后 wsA 箱多一条带 stage", any(x.get("text") == "HTTP带阶段" and x.get("stage") == "parse" for x in ra2.get("reports", [])), ra2)
        # 不带 ws 的旧格式 POST 仍兼容（写全局旧箱）
        leg = json.dumps({"agent": "workbuddy", "task": "TL", "pct": 5, "text": "旧格式无ws"}).encode("utf-8")
        code_l, body_l = http_call("/report", data=leg)
        check("C5b POST /report 不带 ws 的旧格式仍兼容", code_l == 200 and json.loads(body_l).get("ok") is True, (code_l, body_l))
    finally:
        srv.shutdown()
        srv.server_close()
        bridge._SERVE_WS, bridge._SERVE_ROOT = save_ws, save_root

    # ---- v4.8.1（P1-3）：默认 serve（未带 --ws/--root）带 ws 的上报 → 403 + hint；/health 标注 legacy-global-only
    bridge._SERVE_WS, bridge._SERVE_ROOT = [], ""
    srv2 = bridge.http.server.ThreadingHTTPServer(("127.0.0.1", 0), bridge._ReportHandler)
    port2 = srv2.server_address[1]
    threading.Thread(target=srv2.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port2}/health", timeout=5) as resp:
            h2 = json.loads(resp.read().decode("utf-8"))
        check("C6 默认 serve /health 标注 ws_mode=legacy-global-only",
              h2.get("ok") is True and h2.get("ws_mode") == "legacy-global-only" and h2.get("ws") == [], h2)
        pbody = json.dumps({"agent": "workbuddy", "task": "TP", "pct": 10, "stage": "read", "text": "默认服务带ws", "ws": str(wsA)}).encode("utf-8")
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port2}/report", data=pbody,
                                         headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=5) as resp:
                c6code, c6body = resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            c6code, c6body = e.code, e.read().decode("utf-8", "replace")
        j6 = json.loads(c6body)
        check("C6b 默认 serve 带 ws POST → 403 且 hint 指明 --ws/--root 或 CLI/文件",
              c6code == 403 and j6.get("error") == "ws not served" and "--ws" in str(j6.get("hint", ""))
              and "report" in str(j6.get("hint", "")) and "403" not in str(j6.get("hint", "")), (c6code, j6))
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port2}/reports?ws={urllib.parse.quote(str(wsA))}", timeout=5) as resp:
                c6g, c6gb = resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            c6g, c6gb = e.code, e.read().decode("utf-8", "replace")
        check("C6c 默认 serve 带 ws GET → 403 且带 hint", c6g == 403 and "hint" in json.loads(c6gb), (c6g, c6gb))
        check("C7 任务卡/README 文案与 403 行为一致（首选 CLI report --ws；HTTP 标前置条件与 403 回退）",
              "首选方式 2 的命令行" in dab.CARD_TMPL and "serve --ws" in dab.CARD_TMPL
              and "403" in dab.CARD_TMPL and "不要反复重试" in dab.CARD_TMPL, "")
        readme_p = Path(__file__).resolve().parent.parent / "README.md"
        rtxt = readme_p.read_text(encoding="utf-8") if readme_p.exists() else ""
        check("C7b README 命令表写明 403+hint / legacy-global-only / 首选 report --ws",
              "403 + `hint`" in rtxt and "legacy-global-only" in rtxt and "优先用这条命令或直接追加文件" in rtxt, "")
        # C8：serve_reports 默认启动打印醒目警告（用假服务器避免占端口）
        class _FakeSrv:
            def __init__(self, *a, **k):
                pass

            def serve_forever(self):
                raise KeyboardInterrupt

            def server_close(self):
                pass

        real_srv_cls = bridge.http.server.ThreadingHTTPServer
        bridge.http.server.ThreadingHTTPServer = _FakeSrv
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                bridge.serve_reports(0, ws_list=None, root="")
        finally:
            bridge.http.server.ThreadingHTTPServer = real_srv_cls
        sout = buf.getvalue()
        check("C8 默认 serve 启动打印“未接管任何工作区…403”警告", "未接管任何工作区" in sout and "403" in sout, sout)
    finally:
        srv2.shutdown()
        srv2.server_close()
        bridge._SERVE_WS, bridge._SERVE_ROOT = save_ws, save_root

    # ==================================================================== D. escort
    print("D. escort 卡住检测接入报告/stage")
    save = T.stash_bridge()
    try:
        # ---------- D1：每 0.3s 新增报告 → 0.6s 的卡住计时总被重置，不告警
        wsE = tmp_path / "wsE"
        T.run("init", wsE)
        tidE, _, _ = T.new_task(wsE, tmp_path, "Gate3D")
        sentE: list = []
        stopE: list = []

        def st_busy(a=None):
            s = T.wb_state("card-busy", title="深度思考中", text="忙", busy=True)
            s["len"] = 500
            return s

        bridge.get_state = st_busy
        bridge.send_text = lambda a, txt: (sentE.append(txt), (True, "stub"))[1]
        bridge.stop_agent = lambda a, wait=15: (stopE.append(1), (True, "stub"))[1]
        bridge.wb_reply_ready = lambda st: False

        def feed():
            for i in range(5):
                time.sleep(0.3)
                stg = ["read", "parse", "write", "verify", "done"][i]
                bridge.append_report(text=f"阶段{i}", agent="workbuddy", task=tidE, pct=10 * (i + 1), ws=str(wsE), stage=stg)

        fth = threading.Thread(target=feed, daemon=True)
        buf = io.StringIO()
        fth.start()
        with contextlib.redirect_stdout(buf):
            rcD1 = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsE), tid=tidE, timeout=1.9, interval=0.1,
                                                     max_nudges=2, stuck_sec=0.6, auto_stop=False, report_stale_sec=0))
        outD1 = buf.getvalue()
        fth.join(timeout=3)
        check("D1 持续有新报告 → 不报卡住", "疑似卡住" not in outD1, outD1[-600:])
        check("D1b [进度] 播报带阶段且 5 条都收到", outD1.count("[进度]") >= 5 and "阶段=parse" in outD1 and "阶段=verify" in outD1, outD1[-800:])

        # ---------- D2：无报告 → 卡住告警只打一次
        wsE2 = tmp_path / "wsE2"
        T.run("init", wsE2)
        tidE2, _, _ = T.new_task(wsE2, tmp_path, "Gate3D2")
        # v4.8（P2-5）：每个子用例显式设桩，不沿用上一段状态
        sentE2: list = []
        stopE2: list = []
        bridge.get_state = st_busy
        bridge.send_text = lambda a, txt: (sentE2.append(txt), (True, "stub"))[1]
        bridge.stop_agent = lambda a, wait=15: (stopE2.append(1), (True, "stub"))[1]
        bridge.wb_reply_ready = lambda st: False
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcD2 = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsE2), tid=tidE2, timeout=1.5, interval=0.1,
                                                     max_nudges=2, stuck_sec=0.4, auto_stop=False, report_stale_sec=0))
        outD2 = buf.getvalue()
        check("D2 无报告且页面静止 → 告警恰好一次", outD2.count("疑似卡住") == 1 and rcD2 == 2, f"rc={rcD2} " + outD2[-500:])
        check("D2b 告警文案带最后报告阶段占位", "最后报告 pct=- 阶段=-" in outD2, outD2[-500:])

        # ---------- D3：页面在变但报告 0.5s 无新增 → 只预警一次、不 auto-stop
        wsE3 = tmp_path / "wsE3"
        T.run("init", wsE3)
        tidE3, _, _ = T.new_task(wsE3, tmp_path, "Gate3D3")
        bridge.append_report(text="开工", agent="workbuddy", task=tidE3, pct=10, ws=str(wsE3), stage="read")
        stop3: list = []
        bridge.stop_agent = lambda a, wait=15: (stop3.append(1), (True, "stub"))[1]
        tick = {"n": 0}

        def st_changing(a=None):
            tick["n"] += 1
            s = T.wb_state("card-busy", title="深度思考中", text="忙", busy=True)
            s["len"] = 500 + tick["n"] * 3
            return s

        bridge.get_state = st_changing
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcD3 = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsE3), tid=tidE3, timeout=1.5, interval=0.1,
                                                     max_nudges=2, stuck_sec=0, auto_stop=True, report_stale_sec=0.5))
        outD3 = buf.getvalue()
        check("D3 页面变化+报告停滞 → 预警恰好一次", outD3.count("报告停滞") == 1, outD3[-600:])
        check("D3b 报告停滞只预警、绝不 auto-stop", stop3 == [] and "疑似卡住" not in outD3 and rcD3 == 2, f"stop={stop3} rc={rcD3}")
        check("D3c 停滞文案带最后报告阶段", "最后 pct=10 阶段=read" in outD3, outD3[-400:])
        check("D3d 起始已有报告时不重播", "[进度]" not in outD3 or "开工" not in outD3.split("[进度]")[-1], outD3[:300])

        # ---------- D6：空闲很久后刚转 busy → 不得立刻误报“报告停滞”（v4.8 P2-1）
        wsE6 = tmp_path / "wsE6"
        T.run("init", wsE6)
        tidE6, _, _ = T.new_task(wsE6, tmp_path, "Gate3D6")
        stop6: list = []
        bridge.stop_agent = lambda a, wait=15: (stop6.append(1), (True, "stub"))[1]
        bridge.wb_reply_ready = lambda st: False
        tick6 = {"n": 0}
        t_ref6 = {"t": 0.0}

        def st_idle_then_busy(a=None):
            if (time.time() - t_ref6["t"]) < 0.6:
                return T.wb_state("card-old", title="已完成", text="上一轮旧回复", busy=False)
            tick6["n"] += 1
            s = T.wb_state("card-busy", title="深度思考中", text="忙", busy=True)
            s["len"] = 500 + tick6["n"] * 3
            return s

        bridge.get_state = st_idle_then_busy
        t_ref6["t"] = time.time()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcD6 = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsE6), tid=tidE6, timeout=0.85, interval=0.05,
                                                     max_nudges=2, stuck_sec=0, auto_stop=True, report_stale_sec=0.4))
        outD6 = buf.getvalue()
        check("D6 空闲 0.6s 后转忙仅 0.25s（<0.4s 阈值）→ 不误报报告停滞、不停手",
              "报告停滞" not in outD6 and stop6 == [] and rcD6 == 2, f"rc={rcD6} stop={stop6} " + outD6[-500:])

        # ---------- D7：报告箱同条数改写 → escort 也播报被改写的最新条（v4.8 P2-4）
        wsE7 = tmp_path / "wsE7"
        T.run("init", wsE7)
        tidE7, _, _ = T.new_task(wsE7, tmp_path, "Gate3D7")
        box7 = Path(bridge.report_file_for(str(wsE7)))
        bridge.append_report(text="旧内容", agent="workbuddy", task=tidE7, pct=10, ws=str(wsE7), stage="read")
        bridge.get_state = st_busy
        bridge.send_text = lambda a, txt: (True, "stub")
        bridge.stop_agent = lambda a, wait=15: (True, "stub")
        bridge.wb_reply_ready = lambda st: False

        def feed7():
            time.sleep(0.25)
            box7.write_text(jline(ts="2026-12-27 20:00:01", agent="workbuddy", task=tidE7, pct=55,
                                  stage="write", text="已改写内容", ws=str(wsE7)) + "\n", encoding="utf-8")

        fth7 = threading.Thread(target=feed7, daemon=True)
        buf = io.StringIO()
        fth7.start()
        with contextlib.redirect_stdout(buf):
            rcD7 = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsE7), tid=tidE7, timeout=0.8, interval=0.05,
                                                     max_nudges=2, stuck_sec=0, auto_stop=False, report_stale_sec=0))
        outD7 = buf.getvalue()
        fth7.join(timeout=2)
        check("D7 同条数改写 → 播报“报告箱内容被改写”且带新阶段/内容",
              "报告箱内容被改写" in outD7 and "pct=55 阶段=write :: 已改写内容" in outD7, outD7[-400:])

        # ---------- D8：报告箱截断后重新追加 → 报“被重写”并继续播报新条（v4.8 P2-4）
        wsE8 = tmp_path / "wsE8"
        T.run("init", wsE8)
        tidE8, _, _ = T.new_task(wsE8, tmp_path, "Gate3D8")
        box8 = Path(bridge.report_file_for(str(wsE8)))
        bridge.append_report(text="旧1", agent="workbuddy", task=tidE8, pct=10, ws=str(wsE8), stage="read")
        bridge.append_report(text="旧2", agent="workbuddy", task=tidE8, pct=50, ws=str(wsE8), stage="write")

        def feed8():
            time.sleep(0.25)
            box8.write_text(jline(ts="2026-12-27 20:01:00", agent="workbuddy", task=tidE8, pct=20,
                                  stage="parse", text="截断后", ws=str(wsE8)) + "\n", encoding="utf-8")
            time.sleep(0.25)
            box8.write_text((jline(ts="2026-12-27 20:01:00", agent="workbuddy", task=tidE8, pct=20,
                                   stage="parse", text="截断后", ws=str(wsE8)) + "\n"
                             + jline(ts="2026-12-27 20:01:05", agent="workbuddy", task=tidE8, pct=80,
                                     stage="verify", text="重新追加", ws=str(wsE8)) + "\n"), encoding="utf-8")

        fth8 = threading.Thread(target=feed8, daemon=True)
        buf = io.StringIO()
        fth8.start()
        with contextlib.redirect_stdout(buf):
            rcD8 = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsE8), tid=tidE8, timeout=0.95, interval=0.05,
                                                     max_nudges=2, stuck_sec=0, auto_stop=False, report_stale_sec=0))
        outD8 = buf.getvalue()
        fth8.join(timeout=2)
        check("D8 报告箱被截断 2→1 → 提示被重写，随后新追加条继续播报",
              "报告箱被重写（条数 2→1）" in outD8 and "pct=80 阶段=verify :: 重新追加" in outD8, outD8[-500:])

        # ---------- D4：CLI 参数存在且默认值对
        ap = dab.build_parser()
        na = ap.parse_args(["escort", "ws", "T1"])
        nr = ap.parse_args(["run", "ws", "--tasks", "T1"])
        check("D4 escort/run 都有 --report-stale-sec（默认 180）",
              abs(na.report_stale_sec - 180.0) < 1e-6 and abs(nr.report_stale_sec - 180.0) < 1e-6
              and ap.parse_args(["escort", "ws", "T1", "--report-stale-sec", "0"]).report_stale_sec == 0.0, str(na))
        check("D5 任务卡/派工单模板含 --stage 与阶段报告不是验收必需",
              "--stage read" in dab.KNOCK_TMPL and "不是验收必需" in dab.CARD_TMPL and "stage" in dab.CARD_TMPL, "")
    finally:
        T.restore_bridge(save)

    # ==================================================================== E. verify/摘要 stage
    print("E. stage 进验收输出与验收摘要")
    wsV = tmp_path / "wsV"
    T.run("init", wsV)
    tidV, _, _ = T.new_task(wsV, tmp_path, "Gate3V")
    bridge.append_report(text="读输入", agent="workbuddy", task=tidV, pct=10, ws=str(wsV), stage="read")
    bridge.append_report(text="自检完", agent="workbuddy", task=tidV, pct=100, ws=str(wsV), stage="verify")
    T.write_good_outputs(wsV, tidV)
    rc_v, out_v = T.run("verify", wsV, tidV)
    check("E1 verify 通过且输出带最后报告阶段", rc_v == 0 and "阶段=verify" in out_v, out_v[-400:])
    rc_c, out_c = T.run("collect", wsV, tidV)
    summ = wsV / "shared" / tidV / "验收摘要.md"
    stxt = summ.read_text(encoding="utf-8") if summ.exists() else ""
    check("E2 collect 归档成功", rc_c == 0 and summ.exists(), out_c[-300:])
    check("E3 验收摘要进度轨迹含阶段", "阶段=read" in stxt and "阶段=verify" in stxt and "pct=100 阶段=verify" in stxt, stxt[:600])

    # ==================================================================== F. revise 抢号落败时变更说明改挂实际号（v4.8 P2-6）
    print("F. revise 并发抢号落败 → 变更说明文件按实际任务号命名")
    wsR = tmp_path / "wsR"
    T.run("init", wsR)
    tidR, _, _ = T.new_task(wsR, tmp_path, "Gate3R")
    briefR = tmp_path / "brief_rev.md"
    briefR.write_text("改按新方案执行：输出仍写原格式", encoding="utf-8")
    preferred = "T20991231-901"
    real_send = dab.cmd_send
    real_next = dab.next_tid
    cnt_next = {"n": 0}

    def fake_next_tid(st):
        cnt_next["n"] += 1
        if cnt_next["n"] == 1:
            return preferred
        return real_next(st)

    def wrapped_send(a):
        # 模拟并发：在 cmd_revise 取号后、cmd_send 落卡前，首选号被别的进程占用
        sp = wsR / "state.json"
        stt = json.loads(sp.read_text(encoding="utf-8"))
        stt["tasks"][preferred] = {"id": preferred, "title": "占位并发任务", "to": "workbuddy",
                                   "status": "dispatched", "history": []}
        sp.write_text(json.dumps(stt, ensure_ascii=False), encoding="utf-8")
        return real_send(a)

    dab.next_tid = fake_next_tid
    dab.cmd_send = wrapped_send
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcR = dab.cmd_revise(argparse.Namespace(chat="测试会话", ws=str(wsR), tid=tidR, brief=str(briefR), title="",
                                                    reason="并发改名测试", out="", deadline_min=0, min_rows=0,
                                                    priority="", stop=False, live=False, force=False))
        outR = buf.getvalue()
    finally:
        dab.cmd_send = real_send
        dab.next_tid = real_next
    stR = json.loads((wsR / "state.json").read_text(encoding="utf-8"))
    actual = stR["tasks"][tidR].get("replaced_by")
    tdir = wsR / "tasks"
    check("F1 revise 抢号落败仍成功建新任务，旧任务 replaced_by 指向实际新号",
          rcR == 0 and actual and actual != preferred and actual in stR["tasks"], f"rc={rcR} actual={actual} " + outR[-300:])
    check("F2 变更说明改挂实际任务号、首选号下不再残留",
          actual is not None and (tdir / f"{actual}_变更说明.md").exists() and not (tdir / f"{preferred}_变更说明.md").exists(),
          str([p.name for p in tdir.glob("*变更说明.md")]))
    chg_txt = (tdir / f"{actual}_变更说明.md").read_text(encoding="utf-8") if actual else ""
    check("F3 改挂后的变更说明仍是原内容", "并发改名测试" in chg_txt and "改按新方案执行" in chg_txt, chg_txt[:120])

    print(f"\n结果：{OK} 通过 / {FAIL} 失败（临时目录：{tmp_path}）")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())