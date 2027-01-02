#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""真机回归用例集（tests/live/）——只在独占时间窗由人工执行：`run_all_tests.ps1 -Live`

默认离线回归不会运行本文件。真机用例会操作真实 WorkBuddy 窗口，请先满足：
  1) 独占时间窗：确认 WorkBuddy 空闲（无停止按钮/无其他任务在用同一窗口）；
  2) 先 `bridge.py newchat workbuddy` 建「回归测试专用会话」，全程只在该会话发【自检】；
     环境变量 LIVE_CHAT_KEYWORD=专用会话标题关键词；结束保留该会话；
  3) 错会话 ABORT 用例要求侧栏至少有两个可区分标题的会话，设 LIVE_WRONG_KEYWORD（必不匹配当前顶栏），
     全程禁用 --force；
  4) @manual 用例（首页无会话态）默认跳过：人工把窗口切到首页后加 --include-manual 才跑；
  5) 产物写系统临时目录，不碰讨论/正式工作区；不重启、不强杀；
  6) 每条结果（pass/fail/seconds/detail）写 scripts/logs/live_<date>.json，文本日志写 live_<date>.log。
"""
import argparse
import json
import os
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

LIVE_DIR = Path(__file__).resolve().parent
SCRIPTS = LIVE_DIR.parent.parent
sys.path.insert(0, str(SCRIPTS))

import bridge  # noqa: E402
import wb_chat  # noqa: E402

LOG_DIR = SCRIPTS / "logs"
CASES = []


def case(name: str, manual: bool = False):
    def deco(fn):
        CASES.append({"name": name, "fn": fn, "manual": manual})
        return fn
    return deco


@case("live_state_machine_ready")
def live_state_machine_ready():
    """只读：页面状态机应判定 ready（有可见 editor、无弹窗）。"""
    st = bridge.check("workbuddy")
    assert st.get("ok") and st.get("stage") == "ready", f"期望 stage=ready，实际 {st}"
    return f"stage={st.get('stage')} detail={st.get('detail')}"


@case("live_wb_chat_list_ready")
def live_wb_chat_list_ready():
    """只读：wb_chat 连接 + page_state 应报 ready（不点击、不发送）。"""
    c = wb_chat.connect(wb_chat.resolve_port(None))
    try:
        st = bridge.page_state(c)
        top = wb_chat.read_top(c)
    finally:
        c.close()
    assert st.get("ok") and st.get("stage") == "ready", f"期望 ready，实际 {st}"
    return f"top={top!r}"


@case("live_send_atomic_selfcheck")
def live_send_atomic_selfcheck():
    """真机发送：在专用会话里发【自检】并等回复（需 LIVE_CHAT_KEYWORD，且页面空闲）。"""
    kw = os.environ.get("LIVE_CHAT_KEYWORD", "").strip()
    if not kw:
        raise RuntimeError("预置缺失：请设 LIVE_CHAT_KEYWORD=回归测试专用会话标题关键词")
    st = bridge.check("workbuddy")
    assert st.get("ok"), f"页面非 ready：{st}"
    base = bridge.get_state("workbuddy")
    if base.get("busy"):
        raise RuntimeError("预置缺失：WorkBuddy 正在生成（busy=True），请等空闲后再跑")
    text = "【自检】后台通道自检：请只回复「自检收到」，不要执行任何工具或改动任何文件。"
    ok, detail = bridge.send_text("workbuddy", text, expected_chat=kw)
    assert ok, f"原子闸发送失败：{detail}"
    ok2, last_state = bridge.wait_reply("workbuddy", base_state=base, timeout=180)
    assert ok2, f"180 秒内未等到回复结束：{str(last_state.get('tail', ''))[-200:]}"
    last = (last_state.get("last") or {})
    return f"sent={detail} reply_id={str(last.get('id', ''))[:12]} title={last.get('title', '')}"


@case("live_wrong_chat_abort")
def live_wrong_chat_abort():
    """真机安全闸：expected_chat 不匹配当前顶栏 → 必须 ABORT_WRONG_CHAT 且不发送（禁用 --force）。"""
    wrong = os.environ.get("LIVE_WRONG_KEYWORD", "").strip() or "绝对不存在会话_kw_9f3a"
    c = wb_chat.connect(wb_chat.resolve_port(None))
    try:
        top = wb_chat.read_top(c)
    finally:
        c.close()
    if wrong and wrong in top:
        raise RuntimeError(f"预置错误：LIVE_WRONG_KEYWORD={wrong!r} 竟然匹配当前顶栏 {top!r}，请换一个不匹配的关键词")
    ok, detail = bridge.send_text("workbuddy", "【自检】错会话不应发送", expected_chat=wrong)
    assert (not ok) and "ABORT_WRONG_CHAT" in detail, f"期望 ABORT_WRONG_CHAT，实际 ok={ok} detail={detail}"
    return f"top={top!r} detail={detail[:120]}"


@case("live_model_get_readonly")
def live_model_get_readonly():
    """只读：model get 实时读当前模型（不点击、不切换）。"""
    rc, name = bridge.model_get("workbuddy")
    assert rc == 0 and str(name).strip(), f"model get 失败 rc={rc} name={name!r}"
    return f"model={name}"


@case("live_home_state_manual", manual=True)
def live_home_state_manual():
    """@manual：人工先把 WorkBuddy 切到首页（无会话输入框）再带 --include-manual 运行；
    断言 check() 报 home 且给出 `newchat workbuddy` 恢复指引（本用例不自动切回首页）。"""
    st = bridge.check("workbuddy")
    assert (not st.get("ok")) and st.get("stage") == "home", f"期望 stage=home，实际 {st}（请人工预置首页态）"
    hint = bridge.RECOVERY_HINT.get("home", "")
    assert "newchat workbuddy" in hint, f"home 恢复指引缺少 newchat workbuddy：{hint!r}"
    return "stage=home"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="真机回归用例集（tests/live/，独占时间窗运行）")
    ap.add_argument("--include-manual", action="store_true", help="同时运行 @manual 用例（需人工预置对应页面态）")
    ap.add_argument("--only", default="", help="只跑名称包含该子串的用例")
    ap.add_argument("--out-dir", default="", help="结果输出目录（默认 scripts/logs）")
    a = ap.parse_args(argv)
    log_dir = Path(a.out_dir) if a.out_dir else LOG_DIR
    log_dir.mkdir(parents=True, exist_ok=True)
    date8 = datetime.now().strftime("%Y%m%d")
    date_iso = datetime.now().strftime("%Y-%m-%d")
    jp = log_dir / f"live_{date8}.json"
    lp = log_dir / f"live_{date8}.log"
    started = datetime.now()
    lines = []

    def log(s: str) -> None:
        print(s, flush=True)
        lines.append(s)

    log(f"[live] {started.isoformat(timespec='seconds')} 真机回归开始（用例 {len(CASES)} 条）")
    results = []
    passed = failed = skipped = 0
    for c in CASES:
        if a.only and a.only not in c["name"]:
            continue
        if c["manual"] and not a.include_manual:
            results.append({"name": c["name"], "status": "skip", "manual": True,
                            "seconds": 0.0, "detail": "@manual 用例：需人工预置页面态并加 --include-manual"})
            skipped += 1
            log(f"  [SKIP] {c['name']} (@manual)")
            continue
        t0 = time.time()
        status, detail = "pass", ""
        try:
            ret = c["fn"]()
            detail = "" if ret is None else str(ret)
        except Exception as e:  # noqa: BLE001
            status = "fail"
            detail = f"{type(e).__name__}: {e}"
            log(traceback.format_exc().rstrip())
        sec = round(time.time() - t0, 3)
        if status == "pass":
            passed += 1
        else:
            failed += 1
        results.append({"name": c["name"], "status": status, "manual": bool(c["manual"]),
                        "seconds": sec, "detail": detail[:500]})
        log(f"  [{'PASS' if status == 'pass' else 'FAIL'}] {c['name']} ({sec}s) {detail[:240]}")
    finished = datetime.now()
    summary = {
        "suite": "live", "date": date_iso,
        "started_at": started.isoformat(timespec="seconds"),
        "finished_at": finished.isoformat(timespec="seconds"),
        "duration_sec": round((finished - started).total_seconds(), 3),
        "passed": passed, "failed": failed, "skipped": skipped,
        "tests": results,
    }
    jp.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"[live] 结果：{passed} 通过 / {failed} 失败 / {skipped} 跳过（manual）→ {jp}")
    lp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
