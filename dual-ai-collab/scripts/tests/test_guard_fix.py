#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_guard_fix.py —— 守护守护 bug 回归（2026-12-30）

背景：旧版 ensure_agent 对 WorkBuddy 每次巡检都「强杀 → 带端口重拉 → 45 秒等不到端口 → 下一轮再杀」，
且 _kill 用 powershell 且没隐藏窗口，从 pythonw 守护里调用时每轮弹一个控制台黑框；
WorkBuddy 新版带 --remote-debugging-port 不监听时，被每分钟强杀重启一次。

本套件不连真机、不碰端口：只打桩 find_page/_kill/_launch/subprocess.run 验证修复逻辑。
"""
import importlib.util
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BRIDGE = os.path.join(os.path.dirname(HERE), "bridge.py")

spec = importlib.util.spec_from_file_location("dab_bridge_guardfix", BRIDGE)
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)

passed = failed = 0
fails = []


def _sp_creation_hidden():
    if os.name != "nt":
        return {}
    si = __import__("subprocess").STARTUPINFO()
    si.dwFlags |= 1
    si.wShowWindow = 0
    return {"startupinfo": si, "creationflags": 0x08000000}


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  [OK] {name}")
    else:
        failed += 1
        fails.append(name)
        print(f"  [FAIL] {name} :: {detail}")


def main():
    # ---- 1. 隐藏窗口参数（Windows） ----
    kw = b._hidden_kwargs()
    if os.name == "nt":
        check("A1 _hidden_kwargs 带 CREATE_NO_WINDOW", kw.get("creationflags") == 0x08000000, str(kw))
        check("A2 _hidden_kwargs 带 STARTUPINFO(SW_HIDE)", "startupinfo" in kw, str(kw))
    else:
        check("A1 非 Windows 返回空", kw == {}, str(kw))

    # ---- 2. 冷却退避：端口始终不开时不反复杀（v6.0：必须显式 relaunch=True 才会杀/拉） ----
    calls = {"kill": 0, "launch": 0}
    orig = (b.find_page, b._kill, b._launch, b.time.sleep)
    try:
        b.find_page = lambda ag: None
        b._kill = lambda ag: (calls.__setitem__("kill", calls["kill"] + 1) or 1)
        b._launch = lambda ag: (calls.__setitem__("launch", calls["launch"] + 1) or True)
        b.time.sleep = lambda s: None
        b._RELAUNCH_BLOCK.clear()

        # v6.0（P0-2）新增：默认 relaunch=False —— 不杀不拉、不进冷却，只报端口未开
        ok0, why0 = b.ensure_agent("workbuddy", timeout=0.05)
        check("D0 默认 ensure_agent（不传 relaunch）不杀不拉、不冷却",
              (not ok0) and "未开" in why0 and calls == {"kill": 0, "launch": 0} and not b._RELAUNCH_BLOCK,
              f"{ok0} {why0} {calls}")

        # 仅显式 relaunch=True（guard / status --repair 路径）才允许杀旧进程并拉起
        ok, why = b.ensure_agent("workbuddy", relaunch=True, timeout=0.05)
        check("B1 显式 relaunch=True 首次掉线会杀旧进程并拉起一次", (not ok) and calls == {"kill": 1, "launch": 1}, f"{ok} {why} {calls}")
        ts, n = b._RELAUNCH_BLOCK.get("workbuddy", (0, 0))
        check("B2 首次失败进入冷却(300s)，失败计数=1", n == 1 and 290 < ts - time.time() <= 301, f"n={n} left={ts - time.time():.1f}")

        ok2, why2 = b.ensure_agent("workbuddy", relaunch=True, timeout=0.05)
        check("B3 冷却期内不再杀不再拉", (not ok2) and calls == {"kill": 1, "launch": 1} and "冷却中" in why2, f"{ok2} {why2} {calls}")

        b._RELAUNCH_BLOCK["workbuddy"] = (time.time() - 1, 1)
        ok3, why3 = b.ensure_agent("workbuddy", relaunch=True, timeout=0.05)
        check("B4 冷却到期再试失败后冷却翻倍(600s)", calls["kill"] == 2 and b._RELAUNCH_BLOCK["workbuddy"][1] == 2 and "600" in why3, why3)

        b._RELAUNCH_BLOCK["workbuddy"] = (time.time() - 1, 2)
        ok4, why4 = b.ensure_agent("workbuddy", relaunch=True, timeout=0.05)
        check("B5 连续 3 次失败转 6 小时长暂停", calls["kill"] == 3 and "6 小时" in why4, why4)

        # ---- 3. 在线后冷却清零 ----
        # v6.0（P1-1）：ensure_agent 就绪判定改用 check().ok → 打桩 check 返回 ready
        orig_check0 = b.check
        b.find_page = lambda ag: {"webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/x"}
        b.check = lambda ag: {"ok": True, "stage": "ready", "detail": "打桩就绪"}
        try:
            ok5, why5 = b.ensure_agent("workbuddy")
        finally:
            b.check = orig_check0
        check("C1 页面在线（check().ok）→ 直接返回并清掉冷却", ok5 and why5 == "在线" and "workbuddy" not in b._RELAUNCH_BLOCK, f"{ok5} {why5}")
        check("C2 在线时不再杀进程", calls["kill"] == 3 and calls["launch"] == 3, str(calls))

        # ---- 4. relaunch=False 不冷却不拉起 ----
        b._RELAUNCH_BLOCK.clear()
        b.find_page = lambda ag: None
        ok6, why6 = b.ensure_agent("workbuddy", relaunch=False)
        check("D1 relaunch=False 只报端口未开、不杀不冷却", (not ok6) and "未开" in why6 and not b._RELAUNCH_BLOCK and calls["kill"] == 3, f"{ok6} {why6}")

        # ---- 5. 已剔除 Loomy：传 loomy 直接拒绝，不杀不拉起不冷却 ----
        ok7, why7 = b.ensure_agent("loomy", timeout=0.05)
        check("E1 ensure_agent('loomy') 被拒、不杀不拉起", (not ok7) and "只支持 workbuddy" in why7
              and calls["kill"] == 3 and calls["launch"] == 3 and "loomy" not in b._RELAUNCH_BLOCK, why7)
    finally:
        b.find_page, b._kill, b._launch, b.time.sleep = orig

    # ---- 6. _kill 按 agent 进程名（taskkill），不再写死 WorkBuddy 正则 / 不用 powershell ----
    seen = []

    class _R:
        returncode = 0

    orig_run = b.subprocess.run
    try:
        def fake_run(cmd, **kw):
            seen.append((cmd, kw))
            return _R()

        b.subprocess.run = fake_run
        n_loomy = b._kill("loomy")
        b._kill("workbuddy")
    finally:
        b.subprocess.run = orig_run
    imgs = [c[0][-1] for c in seen]
    check("F1 _kill('loomy') 已剔除：不执行任何 taskkill、返回 0", n_loomy == 0 and "loomy.exe" not in imgs, str(imgs))
    check("F2 _kill('workbuddy') 按 KILL_PREFIX 逐名 taskkill", imgs == list(b.KILL_PREFIX["workbuddy"]), str(imgs))
    check("F3 _kill 不再调用 powershell", all("powershell" not in " ".join(c[0]).lower() for c in seen), str(imgs))
    if os.name == "nt":
        check("F4 _kill 子进程带隐藏窗口参数", all(c[1].get("creationflags") == 0x08000000 and "startupinfo" in c[1] for c in seen), str(seen))

    # ---- 7. guard_once 在线时清零冷却 ----
    b._RELAUNCH_BLOCK["workbuddy"] = (time.time() + 100, 2)
    orig_check = b.check
    try:
        b.check = lambda ag: {"ok": True, "stage": "ready", "detail": "打桩在线"}
        res = b.guard_once()
    finally:
        b.check = orig_check
    check("G1 guard_once 只巡 workbuddy，在线后清掉冷却", list(res) == ["workbuddy"] and res["workbuddy"][0] == "ok" and "workbuddy" not in b._RELAUNCH_BLOCK, str(res))

    # ---- 8. WorkBuddy 5.14.2 拉起环境：必须带 NODE_ENV=development + WORKBUDDY_REMOTE_DEBUGGING_PORT ----
    ev = b._launch_env("workbuddy", {"PATH": "x", "NODE_ENV": "production"})
    check("H1 _launch_env 覆盖 NODE_ENV 并设 9223 端口变量",
          ev.get("NODE_ENV") == "development" and ev.get("WORKBUDDY_REMOTE_DEBUGGING_PORT") == "9223" and ev.get("PATH") == "x", str(ev))
    popen_kw = {}
    orig_popen, orig_exe = b.subprocess.Popen, b._resolve_exe
    try:
        b._resolve_exe = lambda ag: __file__  # 存在的文件即可
        b.subprocess.Popen = lambda args, **kw: (popen_kw.update(kw) or popen_kw.setdefault("args", args))
        ok_l = b._launch("workbuddy")
    finally:
        b.subprocess.Popen, b._resolve_exe = orig_popen, orig_exe
    check("H2 _launch 把 5.14.2 环境变量与隐藏窗口参数传给 Popen",
          ok_l and popen_kw.get("env", {}).get("NODE_ENV") == "development"
          and popen_kw.get("env", {}).get("WORKBUDDY_REMOTE_DEBUGGING_PORT") == "9223"
          and popen_kw.get("stdin") is b.subprocess.DEVNULL and "startupinfo" in popen_kw, str(popen_kw))

    # ---- 9. NTFS 目录联接点：_norm_ws 与 dab.ws_root（Path.resolve()）口径一致 ----
    import pathlib, shutil, subprocess as _sp, tempfile
    tmp_root = pathlib.Path(tempfile.mkdtemp(prefix="dab_junction_"))
    try:
        real_d = tmp_root / "real_ws"
        real_d.mkdir()
        link_d = tmp_root / "link_ws"
        if os.name == "nt":
            _sp.run(["cmd", "/c", "mklink", "/J", str(link_d), str(real_d)],
                    capture_output=True, **_sp_creation_hidden(), check=False)
        else:
            link_d.symlink_to(real_d)
        if link_d.exists():
            b._SERVE_WS, b._SERVE_ROOT = [str(link_d)], ""
            check("I1 _norm_ws 与 Path.resolve() 一致（解析联接点）",
                  os.path.normcase(b._norm_ws(str(link_d))) == os.path.normcase(str(real_d.resolve())),
                  f"{b._norm_ws(str(link_d))} vs {real_d.resolve()}")
            check("I2 serve 接管 link_ws 时，realpath 形式的 ws 请求也判定已接管（不报 403）",
                  b._ws_served(str(real_d)) is True and b._ws_served(str(link_d)) is True, str(b._served_boxes()))
        else:
            check("I1/I2 联接点创建失败跳过（环境不支持）", True)
    finally:
        b._SERVE_WS, b._SERVE_ROOT = [], ""
        shutil.rmtree(tmp_root, ignore_errors=True)

    print(f"\n守卫修复测试：{passed} 通过 / {failed} 失败" + (" -> " + str(fails) if fails else ""))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())