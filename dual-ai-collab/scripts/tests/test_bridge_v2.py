#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bridge v2 离线自测：报告箱、报告监听、HTTP 报告口、参数解析（不碰真实 agent）。"""
import json
import os
import sys
import tempfile
import threading
import time
import urllib.request

tmp = tempfile.mkdtemp(prefix="bridgev2_")
os.environ["DAB_REPORT_DIR"] = tmp
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import bridge  # noqa: E402

ok = 0
fail = 0


def case(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [通过] {name}")
    else:
        fail += 1
        print(f"  [失败] {name} {detail}")


print("== 1. 报告箱 append / read ==")
r1 = bridge.append_report(text="进度50%", agent="WorkBuddy", task="T20261227-001", pct=50)
r2 = bridge.append_report(text="完成", agent="workbuddy", task="T20261227-002", pct=100)
rs = bridge.read_reports(10)
case("写入两条能读回两条", len(rs) == 2, rs)
case("agent 归一化小写", rs[0].get("agent") == "workbuddy", rs[0])
case("pct 保存为数字", rs[0].get("pct") == 50, rs[0])

print("== 2. ReportWatcher：增量行 + 新丢的文件 ==")
rw = bridge.ReportWatcher()
case("启动时旧行不重复报", rw.poll() == [], "poll should be empty")
bridge.append_report(text="第三行", agent="workbuddy", task="T3", pct=30)
evs = rw.poll()
case("新追加一行被捕捉", len(evs) == 1 and evs[0].get("kind") == "report" and evs[0].get("text") == "第三行", evs)
case("再次 poll 不重复", rw.poll() == [], "should dedupe")
with open(os.path.join(tmp, "workbuddy_进度.md"), "w", encoding="utf-8") as f:
    f.write("文件式报告：已判 200 份")
evs2 = rw.poll()
case("新文件被当报告捕捉", len(evs2) == 1 and "200" in evs2[0].get("text", "") and evs2[0].get("agent") == "workbuddy", evs2)

print("== 3. HTTP 报告口 ==")
srv = bridge.http.server.ThreadingHTTPServer(("127.0.0.1", 0), bridge._ReportHandler)
port = srv.server_address[1]
th = threading.Thread(target=srv.serve_forever, daemon=True)
th.start()
try:
    body = json.dumps({"agent": "workbuddy", "task": "T9", "pct": 66, "text": "HTTP 报告"}).encode("utf-8")
    req = urllib.request.Request(f"http://127.0.0.1:{port}/report", data=body,
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=5) as resp:
        j = json.loads(resp.read().decode("utf-8"))
    case("POST /report 返回 ok", j.get("ok") is True, j)
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/reports?n=5", timeout=5) as resp:
        j2 = json.loads(resp.read().decode("utf-8"))
    case("GET /reports 能看到 HTTP 那条", any(x.get("text") == "HTTP 报告" for x in j2.get("reports", [])), j2)
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
        j3 = json.loads(resp.read().decode("utf-8"))
    case("GET /health ok", j3.get("ok") is True, j3)
finally:
    srv.shutdown()
    srv.server_close()

print("== 4. ReportWatcher 也能收到 HTTP 写入 ==")
evs3 = rw.poll()
case("HTTP 写入被 watcher 捕捉", any(e.get("text") == "HTTP 报告" for e in evs3), evs3)

print("== 5. 参数解析 / 事件格式化 ==")
pos, opt = bridge._parse_flags(["report", "workbuddy", "进度 50%", "--task", "T1", "--pct=50", "--json"])
case("位置参数", pos == ["report", "workbuddy", "进度 50%"], pos)
case("选项解析", opt.get("task") == "T1" and opt.get("pct") == "50" and opt.get("json") is True, opt)
line = bridge.format_event({"ts": time.time(), "kind": "reply_done", "agent": "workbuddy", "tail": "收到"})
case("reply_done 格式化", "回复完成" in line and "workbuddy" in line, line)
line2 = bridge.format_event({"ts": time.time(), "kind": "report", "agent": "workbuddy", "task": "T1", "pct": 50, "text": "x"})
case("report 格式化", "【报告】" in line2 and "T1" in line2, line2)
case("wait_change_js 正常字符串", "MutationObserver" in bridge._wait_change_js(1000), "")

print(f"\n结果：{ok} 通过 / {fail} 失败（报告箱目录：{tmp}）")
sys.exit(0 if fail == 0 else 1)
