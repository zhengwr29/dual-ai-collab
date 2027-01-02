#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""live_run.py —— wb-lead-collab 真机回归（独占时间窗 + 专用会话）。

安全闸：**必须显式 --live-chat-json 指向专用会话的 chat.json**，否则直接 rc=2 退出，
绝不默认落到用户协作会话（且拒绝 conv_id=38463420128668674 通道测试会话）。
结果写 <skill>/logs/live_<YYYYMMDD>.json；只读/专用会话用例，不动用户协作会话。
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent.parent
PY = sys.executable
MAIN_CHAT = "38463420128668674"  # 用户协作专用「通道测试」会话，真机回归禁止操作


def _run(cmd: list[str], timeout: float = 90.0) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except Exception as e:  # noqa: BLE001
        return 99, f"{type(e).__name__}: {e}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="wb-lead-collab 真机回归（需 --live-chat-json）")
    ap.add_argument("--live-chat-json", required=True, help="专用会话 chat.json 路径（必填，不落到协作会话）")
    ap.add_argument("--out", default="", help="结果 JSON 路径（默认 <skill>/logs/live_<date>.json）")
    a = ap.parse_args(argv)
    cj = Path(a.live_chat_json).expanduser().resolve()
    if not cj.exists():
        print(f"[live] ✗ 专用会话配置不存在：{cj}")
        return 2
    try:
        cfg = json.loads(cj.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"[live] ✗ chat.json 解析失败：{e}")
        return 2
    conv = str(cfg.get("conv_id") or "").strip()
    if not conv or cfg.get("home"):
        print("[live] ✗ 专用会话 chat.json 未锁定 conv_id（或 home=true），拒绝运行")
        return 2
    if conv == MAIN_CHAT:
        print(f"[live] ✗ conv={MAIN_CHAT} 是用户协作专用会话，真机回归禁止操作；请指定专用测试会话")
        return 2

    ws = Path(tempfile.mkdtemp(prefix="wlb_live_"))
    shutil.copy2(cj, ws / "chat.json")
    rc0, _ = _run([PY, "-X", "utf8", str(SCRIPTS / "wlb.py"), "init", str(ws)])
    if rc0 != 0:
        print("[live] ✗ 临时工作区初始化失败")
        shutil.rmtree(ws, ignore_errors=True)
        return 2

    checks = []

    def check(name: str, cmd: list[str], ok_codes=(0,), contains: str = "", timeout: float = 90.0):
        t0 = time.time()
        rc, out = _run(cmd, timeout=timeout)
        ok = rc in ok_codes and (not contains or contains in out)
        checks.append({"name": name, "ok": ok, "rc": rc, "contains": contains,
                       "elapsed": round(time.time() - t0, 2), "out_tail": out[-600:]})
        print(f"[live] {'✓' if ok else '✗'} {name} rc={rc} ({checks[-1]['elapsed']}s)", flush=True)
        if not ok:
            print("   " + out[-400:].replace("\n", "\n   "), flush=True)

    # 先切/确认到专用会话，后续只读检查才不会因页面停在别处而误报 wrong_chat
    check("chat-switch-idempotent", [PY, "-X", "utf8", str(SCRIPTS / "knock.py"), "chat", "switch", "--conv-id", conv],
          ok_codes=(0,), contains="conv=" + conv)
    check("ping-ready", [PY, "-X", "utf8", str(SCRIPTS / "knock.py"), "ping", "--conv-id", conv, "--json"],
          ok_codes=(0,), contains='"stage": "ready"')
    check("chat-list", [PY, "-X", "utf8", str(SCRIPTS / "knock.py"), "chat", "list"], ok_codes=(0, 2),
          contains="STATE=")
    check("reply-readonly", [PY, "-X", "utf8", str(SCRIPTS / "knock.py"), "reply", "--conv-id", conv, "--tail", "40"],
          ok_codes=(0, 2))
    check("doctor-anchors", [PY, "-X", "utf8", str(SCRIPTS / "wlb.py"), "doctor", "--anchors"], ok_codes=(0,))
    check("model-get-readonly", [PY, "-X", "utf8", str(SCRIPTS / "wlb.py"), "model", str(ws), "get"], ok_codes=(0, 2))
    check("stop-noop", [PY, "-X", "utf8", str(SCRIPTS / "knock.py"), "stop", "--conv-id", conv], ok_codes=(0, 2))
    check("report-reports", [PY, "-X", "utf8", str(SCRIPTS / "wlb.py"), "report", str(ws),
                             "--task", "T20270101-001", "--pct", "10", "--stage", "read", "--text", "live 自检"],
          ok_codes=(0,), contains="已写")
    check("reports-read", [PY, "-X", "utf8", str(SCRIPTS / "wlb.py"), "reports", str(ws), "5"],
          ok_codes=(0,), contains="live 自检")

    outp = Path(a.out) if a.out else (SCRIPTS / "logs" / f"live_{datetime.now().strftime('%Y%m%d')}.json")
    outp.parent.mkdir(parents=True, exist_ok=True)
    result = {"ts": datetime.now().isoformat(timespec="seconds"), "conv": conv,
              "chat_json": str(cj), "total": len(checks), "passed": sum(1 for c in checks if c["ok"]),
              "failed": [c["name"] for c in checks if not c["ok"]], "checks": checks}
    outp.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[live] 结果：{result['passed']}/{result['total']} 通过 → {outp}", flush=True)
    shutil.rmtree(ws, ignore_errors=True)
    return 0 if not result["failed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
