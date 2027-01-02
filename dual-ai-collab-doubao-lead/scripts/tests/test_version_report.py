#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v6.0 离线测试：P1-4 版本收敛 + P1-8 报告口参数校验（S15）。
  A. scripts/version.py 单一来源；bridge/dab/wb_chat --version 输出一致
  B. detect_workbuddy_version fail-soft；_ver_tuple
  C. 文档一致性：无 v4.10 / 5.14.2 残留，三份文档均写 5.14.3 / v6.0；run_all_tests.ps1 接入新套件
  D. append_report：pct 强制 int 夹取 0–100、非数字报错；stage 枚举校验并补 done；非法不落盘
  E. CLI report 非法参数 rc=1、合法 rc=0；HTTP 报告口非法参数 400、合法 200
跑法：python -X utf8 tests\\test_version_report.py
"""
import contextlib
import http.server
import io
import json
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

TESTS = Path(__file__).resolve().parent
BASE = TESTS.parent
SKILL_DIR = BASE.parent
sys.path.insert(0, str(BASE))
import bridge  # noqa: E402
import version  # noqa: E402

PASS, FAIL = 0, []


def check(name, cond, extra=""):
    global PASS
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL.append(name)
        print(f"  [FAIL] {name} {extra}")


def run_cap(fn, *args, **kw):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fn(*args, **kw)
    return rc, buf.getvalue()


def main():
    print("A. 版本单一来源 + --version")
    check("A1 version.py：__version__=6.1.1 / WB_TESTED=5.14.3 / WB_MIN=5.14.2",
          version.__version__ == "6.1.1" and version.WB_TESTED == "5.14.3"
          and version.WB_MIN == "5.14.2", f"{version.__version__} {version.WB_TESTED} {version.WB_MIN}")
    check("A2 VERSION_LINE 一致",
          version.VERSION_LINE == f"{version.SKILL_NAME} v{version.__version__} (WorkBuddy {version.WB_TESTED} tested, >={version.WB_MIN})",
          version.VERSION_LINE)
    import subprocess
    for name in ("bridge.py", "dab.py", "wb_chat.py"):
        r = subprocess.run([sys.executable, str(BASE / name), "--version"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        out = (r.stdout or "") + (r.stderr or "")
        check(f"A3 {name} --version 输出 VERSION_LINE（rc=0，不连 CDP）",
              r.returncode == 0 and version.VERSION_LINE in out, f"rc={r.returncode} out={out!r}")

    print("B. detect_workbuddy_version fail-soft")
    orig_resolve = bridge._resolve_exe
    orig_run = subprocess.run
    try:
        bridge._resolve_exe = lambda ag: r"C:\不存在\workbuddy.exe"
        v, why = bridge.detect_workbuddy_version()
        check("B1 找不到 exe → ('', 原因) 不抛异常", v == "" and "未找到" in why, f"{v} {why}")

        bridge._resolve_exe = lambda ag: sys.executable

        class _R:
            returncode = 0
            stdout = "5.14.3.1234\r\n"

        subprocess.run = lambda *a, **k: _R()
        v, why = bridge.detect_workbuddy_version()
        check("B2 读到 ProductVersion=5.14.3.1234 → ('5.14.3', 来源)",
              v == "5.14.3" and "文件版本" in why, f"{v} {why}")

        def _boom(*a, **k):
            raise subprocess.TimeoutExpired(cmd="powershell", timeout=8)

        subprocess.run = _boom
        v, why = bridge.detect_workbuddy_version()
        check("B3 探测异常（超时）→ fail-soft 返回 ('', '探测异常...')",
              v == "" and "探测异常" in why, f"{v} {why}")
    finally:
        bridge._resolve_exe = orig_resolve
        subprocess.run = orig_run
    check("B4 _ver_tuple 比较语义", bridge._ver_tuple("5.14.3") == (5, 14, 3)
          and bridge._ver_tuple("5.14.2") < bridge._ver_tuple("5.14.3")
          and bridge._ver_tuple("") == (0,))

    print("C. 文档一致性（清理 v4.10 / 5.14.2 残留）")
    docs = {
        "SKILL.md": (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8"),
        "references/操作手册.md": (SKILL_DIR / "references" / "操作手册.md").read_text(encoding="utf-8"),
        "scripts/README.md": (BASE / "README.md").read_text(encoding="utf-8"),
    }
    for nm, txt in docs.items():
        check(f"C1 {nm} 无 v4.10 / 5.14.2 残留且写明 5.14.3 与 v6.0",
              "v4.10" not in txt and "5.14.2" not in txt
              and "5.14.3" in txt and "6.0" in txt,
              f"v4.10={'v4.10' in txt} 5.14.2={'5.14.2' in txt} 5.14.3={'5.14.3' in txt} 6.0={'6.0' in txt}")
    skill_txt = docs["SKILL.md"]
    check("C2 SKILL.md 报告 stage 枚举补 done、说明 pct 0–100 整数与参数错误 rc=1",
          "read|parse|write|verify|done" in skill_txt and "0–100" in skill_txt
          and ("参数错误" in skill_txt or "非数字" in skill_txt))
    check("C3 SKILL.md 说明 --chat fail-closed、--allow-any-chat、--chat-strict 与 rc=7",
          "--chat" in skill_txt and "allow-any-chat" in skill_txt and "--chat-strict" in skill_txt
          and "| 7 |" in skill_txt)
    check("C4 SKILL.md 说明 model get/list/set/auto 与 --allow-paid/--unsafe-busy",
          "model get" in skill_txt and "model set" in skill_txt and "model auto" in skill_txt
          and "--allow-paid" in skill_txt and "--unsafe-busy" in skill_txt)
    check("C5 SKILL.md 不再声称 status 自动拉起（改为 status --repair / guard 显式拉起）",
          "status --repair" in skill_txt and "自动带调试端口拉起" not in skill_txt)
    ps1 = (BASE / "run_all_tests.ps1").read_text(encoding="utf-8")
    check("C6 run_all_tests.ps1 编译含 version.py 并接入 4 个新套件",
          "version.py" in ps1 and all(s in ps1 for s in (
              "test_atomic_gate.py", "test_dab_chat_model.py", "test_model_switch.py", "test_version_report.py")))

    print("D. append_report 参数校验")
    tmp = Path(tempfile.mkdtemp(prefix="dab_ver_"))
    ws = tmp / "ws"
    rp = ws / "报告箱" / "report.jsonl"
    rec = bridge.append_report(text="ok", agent="workbuddy", task="T1", pct=60, stage="done", ws=str(ws))
    lines = [json.loads(x) for x in rp.read_text(encoding="utf-8").splitlines() if x.strip()]
    check("D1 pct=60 stage=done 正常写入（done 为合法枚举）",
          rec["pct"] == 60 and rec["stage"] == "done" and lines[-1]["pct"] == 60
          and lines[-1]["stage"] == "done" and "done" in bridge.REPORT_STAGES,
          f"{rec} {bridge.REPORT_STAGES}")
    rc, out = run_cap(bridge.append_report, text="high", agent="workbuddy", task="T1", pct="150", ws=str(ws))
    lines = [json.loads(x) for x in rp.read_text(encoding="utf-8").splitlines() if x.strip()]
    check("D2 pct 超上限 150 → 夹取 100 并打 WARNING",
          lines[-1]["pct"] == 100 and "WARNING" in out and "夹取" in out, f"{lines[-1]} {out}")
    rc, out = run_cap(bridge.append_report, text="low", agent="workbuddy", task="T1", pct=-5, ws=str(ws))
    lines = [json.loads(x) for x in rp.read_text(encoding="utf-8").splitlines() if x.strip()]
    check("D3 pct=-5 → 夹取 0 并打 WARNING", lines[-1]["pct"] == 0 and "WARNING" in out, f"{lines[-1]} {out}")
    bridge.append_report(text="numstr", agent="workbuddy", task="T1", pct=" 50 ", ws=str(ws))
    lines = [json.loads(x) for x in rp.read_text(encoding="utf-8").splitlines() if x.strip()]
    check("D4 pct 数字字符串 ' 50 ' → int 50", lines[-1]["pct"] == 50, str(lines[-1]))
    bridge.append_report(text="empty", agent="workbuddy", task="T1", pct="  ", ws=str(ws))
    lines = [json.loads(x) for x in rp.read_text(encoding="utf-8").splitlines() if x.strip()]
    check("D5 pct 空串 → None（允许缺省）", lines[-1]["pct"] is None, str(lines[-1]))
    n_before = len(rp.read_text(encoding="utf-8").splitlines())
    errs = {}
    for label, kw in (("非数字", {"pct": "abc"}), ("小数", {"pct": 50.5}), ("布尔", {"pct": True}),
                      ("列表", {"pct": [50]}), ("stage非法", {"pct": 10, "stage": "finish"})):
        try:
            bridge.append_report(text="bad", agent="workbuddy", task="T1", ws=str(ws), **kw)
            errs[label] = ""
        except ValueError as e:
            errs[label] = str(e)
    n_after = len(rp.read_text(encoding="utf-8").splitlines())
    check("D6 非数字/小数/布尔/列表 pct 与非法 stage 一律 ValueError，且不写坏报告箱",
          all(errs.values()) and n_after == n_before
          and "pct" in errs["非数字"] and "stage" in errs["stage非法"], f"{errs} {n_before}->{n_after}")
    rec2 = bridge.append_report(text="nostage", agent="workbuddy", task="T1", pct=0, ws=str(ws))
    check("D7 stage 空/缺省不写 stage 字段（兼容旧记录）", "stage" not in rec2, str(rec2))

    print("E. CLI report 与 HTTP 报告口参数校验")
    rc, out = run_cap(bridge.main, ["report", "workbuddy", "bad", "--task", "T1", "--pct", "abc",
                                    "--stage", "write", "--ws", str(ws)])
    check("E1 CLI report --pct abc → rc=1、打印参数错误、不落盘",
          rc == 1 and "参数错误" in out and len(rp.read_text(encoding="utf-8").splitlines()) == n_before + 1,
          f"rc={rc} out={out}")
    rc, out = run_cap(bridge.main, ["report", "workbuddy", "badstage", "--task", "T1", "--pct", "10",
                                    "--stage", "finish", "--ws", str(ws)])
    check("E2 CLI report --stage finish → rc=1、打印参数错误",
          rc == 1 and "参数错误" in out, f"rc={rc} out={out}")
    rc, out = run_cap(bridge.main, ["report", "workbuddy", "good", "--task", "T1", "--pct", "77",
                                    "--stage", "done", "--ws", str(ws)])
    lines = [json.loads(x) for x in rp.read_text(encoding="utf-8").splitlines() if x.strip()]
    check("E3 CLI report 合法参数 → rc=0，写入 pct=77 stage=done",
          rc == 0 and lines[-1]["pct"] == 77 and lines[-1]["stage"] == "done", f"rc={rc} {lines[-1]}")

    orig_file = bridge.REPORT_FILE
    gfile = tmp / "global" / "report.jsonl"
    bridge.REPORT_FILE = str(gfile)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), bridge._ReportHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        def post(payload):
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(f"http://127.0.0.1:{port}/report", data=data,
                                         headers={"Content-Type": "application/json"}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode("utf-8"))

        st_bad, body_bad = post({"agent": "workbuddy", "task": "T1", "pct": "oops", "stage": "write", "text": "x"})
        check("E4 HTTP POST pct 非数字 → 400 + error=bad report param，不落盘",
              st_bad == 400 and body_bad.get("ok") is False and "bad report param" in body_bad.get("error", "")
              and not gfile.exists(), f"{st_bad} {body_bad}")
        st_bad2, body_bad2 = post({"agent": "workbuddy", "task": "T1", "pct": 10, "stage": "bogus", "text": "x"})
        check("E5 HTTP POST stage 非法 → 400 且不落盘",
              st_bad2 == 400 and "bad report param" in body_bad2.get("error", "") and not gfile.exists(),
              f"{st_bad2} {body_bad2}")
        st_ok, body_ok = post({"agent": "workbuddy", "task": "T1", "pct": 95, "stage": "done", "text": "完成"})
        glines = [json.loads(x) for x in gfile.read_text(encoding="utf-8").splitlines() if x.strip()] if gfile.exists() else []
        check("E6 HTTP POST 合法 pct/stage=done → 200 且写入",
              st_ok == 200 and body_ok.get("ok") is True and glines and glines[-1]["pct"] == 95
              and glines[-1]["stage"] == "done", f"{st_ok} {body_ok} {glines}")
    finally:
        srv.shutdown()
        srv.server_close()
        bridge.REPORT_FILE = orig_file

    print(f"\n版本/报告口离线测试：{PASS} 通过 / {len(FAIL)} 失败" + (f" -> {FAIL}" if FAIL else ""))
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
