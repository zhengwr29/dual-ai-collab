#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v6.0 P1-9 离线测试：bridge.py 模型选择（fake CDP 模拟 DOM 状态机，不碰真实软件）。
  覆盖：归一化匹配/多命中/菜单项隔离、auto 排序（免费 ds>glm>其他；付费倍率升序、同倍率 ds>glm）、
  幂等 no-op、回读延迟+归一化、滚动后重算坐标+elementFromPoint 命中检查（不中 rc=2 拒点）、
  计费保护（--allow-paid）、busy/非 ready rc=3（连读两次/--unsafe-busy）、锚点缺失、
  回读不一致 rc=7 不二次点击、finally Esc 关弹层、list 干跑、不缓存、日志 logs/model_switch.log、
  send_text_with_model 模型失败不发送、DONE actual_model 验收摘要。
跑法：python -X utf8 tests\\test_model_switch.py
"""
import argparse
import contextlib
import io
import json
import re
import sys
import tempfile
import time
from pathlib import Path

TESTS = Path(__file__).resolve().parent
BASE = TESTS.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(TESTS))
import bridge  # noqa: E402
import dab  # noqa: E402

PASS, FAIL = 0, []


def check(name, cond, extra=""):
    global PASS
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL.append(name)
        print(f"  [FAIL] {name} {extra}")


def norm(s):
    return " ".join(str(s or "").replace("\u3000", " ").split()).strip().lower()


def _payload(js):
    try:
        p = js.rsplit("})(", 1)[1].strip()
        if p.endswith(")"):
            p = p[:-1]
        return json.loads(p)
    except Exception:
        return None


class ModelCDP:
    """模拟 WorkBuddy 模型选择器 DOM：
    锚点 rect=(10,10,80,20)；点锚点中心 → popover 打开；点选项坐标 → 切换 trigger 文本（可延迟/归一化）。"""

    def __init__(self, trigger="模型A", items=None, custom=None, ui="ready"):
        self.trigger_text = trigger
        self.items = list(items or [
            {"name": "模型A", "badge": "免费"},
            {"name": "DeepSeek-V4.1-Flash", "badge": "免费"},
            {"name": "GLM-5", "badge": "2x"},
        ])
        self.custom = list(custom or [])
        self.popover = False
        self.ui = ui
        self.trigger_missing = False
        self.trigger_rect = {"x": 10, "y": 10, "w": 80, "h": 20}
        self.item_clicks = []
        self.mouse_clicks = []
        self.evs = []
        self.calls = []
        self.esc_count = 0
        self.esc_disabled = False
        self.frames = 0
        self.state_reads = 0
        self.readback_mode = "ok"          # ok / never
        self.pending_delay = 2             # 点击后第几次 STATE 读取才更新 trigger（测回读轮询）
        self.pending_value = None          # 点击后 trigger 回读文本（可故意带空白/大小写）
        self._pending = None
        self._pending_left = 0
        self.point_hit = True
        self.point_hit_msg = {}
        self.point_xy = (700.0, 400.0)
        self.scroll_rect = {"x": 0, "y": 0, "w": 100, "h": 30}
        self._last_point = None

    def _ui_state(self):
        if isinstance(self.ui, list):
            return self.ui.pop(0) if len(self.ui) > 1 else self.ui[0]
        return self.ui

    def _apply_pending(self):
        if self._pending is not None:
            self._pending_left -= 1
            if self._pending_left <= 0:
                self.trigger_text = self._pending
                self._pending = None

    def _state(self):
        if self.trigger_missing:
            return {"ok": False, "err": "NO_TRIGGER"}
        self.state_reads += 1
        self._apply_pending()
        items = []
        for i, it in enumerate(self.items):
            items.append({"i": i, "name": it["name"], "badge": it.get("badge", ""),
                          "selected": norm(it["name"]) == norm(self.trigger_text)})
        r = self.trigger_rect
        return {"ok": True, "triggerText": self.trigger_text, "popover": self.popover,
                "trigger": {"x": r["x"], "y": r["y"], "w": r["w"], "h": r["h"]},
                "items": items, "custom": list(self.custom)}

    def ev(self, js):
        self.evs.append(js)
        if "/*M:STATE*/" in js:
            return json.dumps(self._state(), ensure_ascii=False)
        if "/*M:OPENJS*/" in js:
            if self.trigger_missing:
                return "NO_TRIGGER"
            self.popover = True
            return "CLICKED"
        if "/*M:SCROLL*/" in js:
            nm = _payload(js)
            return json.dumps({"ok": True, "rect": self.scroll_rect, "name": nm}, ensure_ascii=False)
        if "/*M:POINT*/" in js:
            nm = _payload(js)
            if not self.point_hit:
                return json.dumps({"ok": False, "err": "NOT_HIT",
                                   "hitTag": self.point_hit_msg.get("hitTag", "DIV"),
                                   "hitName": self.point_hit_msg.get("hitName", "遮挡层"),
                                   "rect": {"x": 0, "y": 0, "w": 100, "h": 30}, **self.point_hit_msg},
                                  ensure_ascii=False)
            cx, cy = self.point_xy
            self._last_point = (nm, cx, cy)
            return json.dumps({"ok": True, "cx": cx, "cy": cy,
                               "rect": {"x": cx - 50, "y": cy - 15, "w": 100, "h": 30},
                               "hitTag": "DIV", "hitName": nm}, ensure_ascii=False)
        if "/*M:UI*/" in js:
            st = self._ui_state()
            return json.dumps({"state": st, "busy": st == "busy",
                               "editor": st == "ready", "top": "测试会话"}, ensure_ascii=False)
        if "btn.click()" in js:
            return json.dumps({"v": "CLICKED", "top": "测试会话"})
        return ""

    def call(self, method, **kw):
        self.calls.append((method, kw))
        if method == "Input.dispatchMouseEvent" and kw.get("type") == "mouseReleased":
            x, y = float(kw.get("x", 0)), float(kw.get("y", 0))
            self.mouse_clicks.append((x, y))
            tc = (self.trigger_rect["x"] + self.trigger_rect["w"] / 2.0,
                  self.trigger_rect["y"] + self.trigger_rect["h"] / 2.0)
            if self._last_point and (x, y) == (self._last_point[1], self._last_point[2]):
                nm = self._last_point[0]
                self.item_clicks.append(nm)
                if self.readback_mode == "ok":
                    val = self.pending_value if self.pending_value is not None else nm
                    if self.pending_delay <= 0:
                        self.trigger_text = val
                    else:
                        self._pending = val
                        self._pending_left = self.pending_delay
            elif (x, y) == tc:
                self.popover = True
        elif method == "Input.dispatchKeyEvent" and kw.get("key") == "Escape":
            self.esc_count += 1
            if not self.esc_disabled:
                self.popover = False

    def ev_async(self, js, timeout_s=None):
        if "requestAnimationFrame" in js:
            self.frames += 1
        return 1

    def close(self):
        pass


def read_log():
    p = Path(bridge.MODEL_LOG)
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def last_log():
    logs = read_log()
    return logs[-1] if logs else {}


def run_capture(fn, *args, **kw):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fn(*args, **kw)
    return rc, buf.getvalue()


def main():
    tmp = Path(tempfile.mkdtemp(prefix="dab_model_"))
    orig = {k: getattr(bridge, k) for k in ("MODEL_LOG", "_m_sleep", "MODEL_READBACK_TIMEOUT", "open_cdp")}
    bridge.MODEL_LOG = str(tmp / "logs" / "model_switch.log")
    bridge._m_sleep = lambda s: time.sleep(min(float(s), 0.004))
    bridge.MODEL_READBACK_TIMEOUT = 0.25
    try:
        print("A. 纯函数：归一化/匹配/auto 排序")
        check("A1 model_norm 折叠空白/全角空格/大小写不敏感",
              bridge.model_norm("  DeepSeek\u3000V4.1  Flash ") == "deepseek v4.1 flash")
        check("A2 免费/倍率解析：免费/限时免费=True；0.08x → 0.08；无倍率 None",
              bridge.model_is_free("免费") and bridge.model_is_free("限时免费")
              and not bridge.model_is_free("0.08x") and bridge.model_ratio("0.08x") == 0.08
              and bridge.model_ratio("2X") == 2.0 and bridge.model_ratio("免费") is None)
        its = [{"name": "DeepSeek-V4.1-Flash"}, {"name": "DeepSeek-V4.1"}, {"name": "GLM-5"}]
        a1, h1 = bridge.match_model("deepseek-v4.1-flash", its)
        check("A3 精确优先（忽略大小写/首尾空白）", a1 == "exact" and h1["name"] == "DeepSeek-V4.1-Flash", f"{a1} {h1}")
        a2, h2 = bridge.match_model("  glm ", its)
        check("A4 唯一子串命中", a2 == "substring" and h2["name"] == "GLM-5", f"{a2} {h2}")
        a3, h3 = bridge.match_model("DeepSeek", its)
        check("A5 多命中 → multi 并列出 2 个候选",
              a3 == "multi" and sorted(x["name"] for x in h3) == ["DeepSeek-V4.1", "DeepSeek-V4.1-Flash"], str(a3))
        a4, h4 = bridge.match_model("配置自定义模型", its, ["配置自定义模型", "其他菜单"])
        check("A6 只命中 .cr-menu-item → custom_unsupported（不参与 role=option 匹配）",
              a4 == "custom_unsupported" and "配置自定义模型" in h4, f"{a4} {h4}")
        a5, h5 = bridge.match_model("压根没有", its, ["配置自定义模型"])
        check("A7 完全没匹配 → none", a5 == "none" and h5 == [], f"{a5} {h5}")
        # 多命中优先于自定义菜单项：exact 子串出现多个即 multi
        a6, h6 = bridge.match_model("v4.1", its, ["配置自定义模型"])
        check("A8 子串多命中优先报 multi（先 role=option 集合，不看菜单项）", a6 == "multi" and len(h6) == 2)

        free_items = [{"i": 0, "name": "GLM-Free", "badge": "免费"},
                      {"i": 1, "name": "其他-Free", "badge": "限时免费"},
                      {"i": 2, "name": "DeepSeek-Free", "badge": "免费"}]
        rfree = [x["name"] for x in bridge.auto_rank_models(free_items)]
        check("A9 auto 免费档：DeepSeek > GLM > 其他（页面顺序最后兜底）",
              rfree == ["DeepSeek-Free", "GLM-Free", "其他-Free"], str(rfree))
        paid_items = [{"i": 0, "name": "GLM-5", "badge": "2x"},
                      {"i": 1, "name": "DS-Pro", "badge": "2x"},
                      {"i": 2, "name": "GLM-Lite", "badge": "0.5x"},
                      {"i": 3, "name": "DS-Lite", "badge": "0.5x"},
                      {"i": 4, "name": "Other-Free", "badge": "免费"}]
        rp = [x["name"] for x in bridge.auto_rank_models(paid_items)]
        check("A10 auto 混合档：先用免费；计费档按倍率升序、同倍率 DeepSeek>GLM",
              rp == ["Other-Free", "DS-Lite", "GLM-Lite", "DS-Pro", "GLM-5"], str(rp))

        print("B. model get（实时读取，不缓存）")
        c = ModelCDP(trigger="模型A")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc, name = bridge.model_get("workbuddy", _cdp=c)
        out = buf.getvalue()
        check("B1 model_get 读取 trigger 文本 rc=0，不打开下拉",
              rc == 0 and name == "模型A" and "模型A" in out and not c.popover and not c.mouse_clicks,
              f"rc={rc} name={name} out={out}")
        c.trigger_text = "模型B（外部切换）"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc2, name2 = bridge.model_get("workbuddy", _cdp=c)
        out2 = buf.getvalue()
        check("B2 两次 get 之间外部改模型 → 第二次读到新值（不缓存）",
              rc2 == 0 and name2 == "模型B（外部切换）" and "模型B（外部切换）" in out2 and "模型A" not in out2,
              f"{rc2} {name2} {out2}")

        print("C. model set 幂等 / 切换 / 回读延迟归一化 / Esc 关弹层 / 日志")
        c = ModelCDP(trigger="DeepSeek-V4.1-Flash")
        rc, out = run_capture(bridge.model_set, "workbuddy", "  deepseek-v4.1-flash ", _cdp=c)
        check("C1 已是目标模型（归一化相等）→ rc=0 幂等 no-op，不点锚点/不点选项",
              rc == 0 and "幂等 no-op" in out and not c.mouse_clicks and not c.popover and c.esc_count == 0,
              f"rc={rc} out={out} clicks={c.mouse_clicks}")
        rec = last_log()
        check("C2 日志记录 noop（from/to/result/elapsed/popover_closed）",
              rec.get("result") == "noop" and rec.get("to") == "DeepSeek-V4.1-Flash"
              and rec.get("from") == "DeepSeek-V4.1-Flash" and rec.get("popover_closed") is True
              and "elapsed" in rec and rec.get("ts"), str(rec))

        c = ModelCDP(trigger="模型A", items=[
            {"name": "模型A", "badge": "免费"},
            {"name": "DeepSeek-V4.1-Flash", "badge": "免费"}])
        c.pending_delay = 2
        c.pending_value = "  deepseek-v4.1-flash  "    # 回读值带空白/大小写：归一化后一致
        rc, out = run_capture(bridge.model_set, "workbuddy", "DeepSeek-V4.1-Flash", _cdp=c)
        rec = last_log()
        check("C3 切换成功：rc=0、只点 1 次选项、回读轮询到第 2 次才更新仍判定一致",
              rc == 0 and c.item_clicks == ["DeepSeek-V4.1-Flash"] and "已切换" in out
              and "回读一致" in out, f"rc={rc} clicks={c.item_clicks} out={out}")
        check("C4 切换后 finally 用 Esc 关弹层并回读确认；日志 result=switched、from/to/badge/readback",
              c.popover is False and c.esc_count >= 2 and rec.get("result") == "switched"
              and rec.get("from") == "模型A" and rec.get("to") == "DeepSeek-V4.1-Flash"
              and rec.get("readback") == "  deepseek-v4.1-flash  " and rec.get("popover_closed") is True,
              f"esc={c.esc_count} pop={c.popover} rec={rec}")

        print("D. 滚动后重算坐标 + elementFromPoint 命中检查")
        c = ModelCDP(trigger="模型A", items=[
            {"name": "模型A", "badge": "免费"}, {"name": "模型B", "badge": "免费"}])
        c.point_hit = False
        c.point_hit_msg = {"hitTag": "DIV", "hitName": "模型C"}
        rc, out = run_capture(bridge.model_set, "workbuddy", "模型B", _cdp=c)
        rec = last_log()
        check("D1 elementFromPoint 命中别的元素 → rc=2 拒点、不点击、提示命中对象",
              rc == 2 and not c.item_clicks and "命中检查未通过" in out and "拒点" in out
              and "模型C" in out and rec.get("result") == "fail" and rec.get("rc") == 2,
              f"rc={rc} out={out} clicks={c.item_clicks} rec={rec}")
        check("D2 拒点后仍 Esc 关弹层（finally）", c.popover is False and c.esc_count >= 2)

        c = ModelCDP(trigger="模型A", items=[
            {"name": "模型A", "badge": "免费"}, {"name": "模型B", "badge": "免费"}])
        c.scroll_rect = {"x": 0, "y": 9999, "w": 100, "h": 30}   # 滚动前在屏幕外
        c.point_xy = (640.0, 480.0)                               # 滚动后重算的新坐标
        rc, out = run_capture(bridge.model_set, "workbuddy", "模型B", _cdp=c)
        check("D3 滚动后按重算坐标(640,480)点击（不是锚点/旧坐标），且等帧 + scroll/point 顺序正确",
              rc == 0 and c.item_clicks == ["模型B"] and c.mouse_clicks[-1] == (640.0, 480.0)
              and (50.0, 20.0) not in c.mouse_clicks[1:]
              and c.frames == 1
              and next(i for i, j in enumerate(c.evs) if "/*M:SCROLL*/" in j)
              < next(i for i, j in enumerate(c.evs) if "/*M:POINT*/" in j),
              f"rc={rc} clicks={c.mouse_clicks} frames={c.frames} out={out}")

        print("E. 菜单项隔离 / 多命中 / 未找到 / 计费保护 / 锚点缺失")
        c = ModelCDP(trigger="模型A", items=[{"name": "模型A", "badge": "免费"}], custom=["配置自定义模型"])
        rc, out = run_capture(bridge.model_set, "workbuddy", "配置自定义模型", _cdp=c)
        check("E1 目标只匹配 .cr-menu-item → rc=7、提示不支持自动切换请手动配置、不点击",
              rc == 7 and not c.item_clicks and "不支持自动切换" in out and "配置自定义模型" in out,
              f"rc={rc} out={out}")

        c = ModelCDP(trigger="模型A", items=[
            {"name": "模型A", "badge": "免费"}, {"name": "DeepSeek-V4.1-Flash", "badge": "免费"},
            {"name": "DeepSeek-V4.1-Pro", "badge": "2x"}])
        rc, out = run_capture(bridge.model_set, "workbuddy", "deepseek", _cdp=c)
        check("E2 多命中拒绝 rc=7 并列出候选名、不点击",
              rc == 7 and not c.item_clicks and "命中多个" in out
              and "DeepSeek-V4.1-Flash" in out and "DeepSeek-V4.1-Pro" in out, f"rc={rc} out={out}")

        c = ModelCDP(trigger="模型A", items=[{"name": "模型A", "badge": "免费"}])
        rc, out = run_capture(bridge.model_set, "workbuddy", "不存在的模型", _cdp=c)
        check("E3 未找到 rc=7 并列出候选模型、不点击",
              rc == 7 and not c.item_clicks and "下拉里没有匹配" in out and "模型A" in out, f"rc={rc} out={out}")

        c = ModelCDP(trigger="模型A", items=[
            {"name": "模型A", "badge": "免费"}, {"name": "付费模型X", "badge": "0.08x"}])
        rc, out = run_capture(bridge.model_set, "workbuddy", "付费模型X", _cdp=c)
        check("E4 计费保护：目标徽标 0.08x 默认拒绝 rc=7，打印徽标/倍率与 --allow-paid 提示、不点击",
              rc == 7 and not c.item_clicks and "0.08x" in out and "--allow-paid" in out
              and "非免费档" in out, f"rc={rc} out={out}")
        rc, out = run_capture(bridge.model_set, "workbuddy", "付费模型X", allow_paid=True, _cdp=c)
        check("E5 显式 --allow-paid 后放行切换 rc=0，日志 paid=True",
              rc == 0 and c.item_clicks == ["付费模型X"] and last_log().get("paid") is True,
              f"rc={rc} out={out} rec={last_log()}")
        c = ModelCDP(trigger="模型A", items=[
            {"name": "模型A", "badge": "免费"}, {"name": "未知徽标模型", "badge": ""}])
        rc, out = run_capture(bridge.model_set, "workbuddy", "未知徽标模型", _cdp=c)
        check("E6 无徽标=计费档（倍率未知）同样默认拒绝 rc=7",
              rc == 7 and not c.item_clicks and "计费档：是" in out, f"rc={rc} out={out}")

        c = ModelCDP(trigger="模型A")
        c.trigger_missing = True
        rc, out = run_capture(bridge.model_set, "workbuddy", "模型B", _cdp=c)
        check("E7 找不到锚点 .cr-model-selector__trigger → rc=7 且提示「当前版本/皮肤不支持自动切换，请手动选择」",
              rc == 7 and "当前版本/皮肤不支持自动切换，请手动选择" in out, f"rc={rc} out={out}")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_g, _name_g = bridge.model_get("workbuddy", _cdp=c)
        out = buf.getvalue()
        check("E8 锚点缺失时 model_get 也 rc=7 + 同一提示（不缓存不硬编码英文 aria-label）",
              rc_g == 7 and "当前版本/皮肤不支持自动切换，请手动选择" in out, f"rc={rc_g} out={out}")

        print("F. busy / 非 ready 拒绝 rc=3（约 300ms 连读两次；--unsafe-busy 仅人工）")
        c = ModelCDP(trigger="模型A", ui="busy")
        rc, out = run_capture(bridge.model_set, "workbuddy", "模型B", _cdp=c)
        check("F1 busy → rc=3 拒绝切换，不打开下拉不点击",
              rc == 3 and not c.popover and not c.mouse_clicks and "正在生成" in out, f"rc={rc} out={out}")
        c = ModelCDP(trigger="模型A", ui="loading")
        rc, out = run_capture(bridge.model_set, "workbuddy", "模型B", _cdp=c)
        check("F2 非 ready（loading）→ rc=3 拒绝", rc == 3 and "非 ready" in out and not c.mouse_clicks, f"rc={rc} out={out}")
        c = ModelCDP(trigger="模型A", ui=["ready", "busy"])
        rc, out = run_capture(bridge.model_set, "workbuddy", "模型B", _cdp=c)
        check("F3 第一次 ready、约 300ms 后复读 busy → 空闲复检未通过 rc=3",
              rc == 3 and "空闲复检未通过" in out and not c.mouse_clicks, f"rc={rc} out={out}")
        c = ModelCDP(trigger="模型A", ui="busy")
        rc, out = run_capture(bridge.model_set, "workbuddy", "模型A", unsafe_busy=True, _cdp=c)
        check("F4 --unsafe-busy 显式放行 busy（已目标 → 幂等 rc=0，打 WARNING）",
              rc == 0 and "WARNING" in out and "幂等 no-op" in out, f"rc={rc} out={out}")

        print("G. 回读不一致 rc=7 不二次点击 + Esc 失败告警")
        c = ModelCDP(trigger="模型A", items=[
            {"name": "模型A", "badge": "免费"}, {"name": "模型B", "badge": "免费"}])
        c.readback_mode = "never"
        rc, out = run_capture(bridge.model_set, "workbuddy", "模型B", _cdp=c)
        rec = last_log()
        check("G1 点击后回读超时仍不一致 → rc=7、只点击 1 次（不二次点击）、提示不做二次点击",
              rc == 7 and c.item_clicks == ["模型B"] and "回读不一致" in out and "不做二次点击" in out
              and rec.get("result") == "fail" and rec.get("rc") == 7, f"rc={rc} clicks={c.item_clicks} out={out}")
        check("G2 回读不一致异常路径 finally 仍 Esc 关弹层", c.popover is False and c.esc_count >= 2 and rec.get("popover_closed") is True)

        c = ModelCDP(trigger="模型A", items=[
            {"name": "模型A", "badge": "免费"}, {"name": "模型B", "badge": "免费"}])
        c.readback_mode = "never"
        c.esc_disabled = True
        rc, out = run_capture(bridge.model_set, "workbuddy", "模型B", _cdp=c)
        check("G3 Esc 也关不掉弹层 → 打 WARNING + 日志 popover_closed=False（不遮盖原错误）",
              rc == 7 and "未能确认模型弹层已关闭" in out and last_log().get("popover_closed") is False,
              f"rc={rc} out={out} rec={last_log()}")

        print("H. model list 干跑 / auto")
        c = ModelCDP(trigger="模型A", items=[
            {"name": "模型A", "badge": "免费"}, {"name": "GLM-5", "badge": "2x"}], custom=["配置自定义模型"])
        rc, out = run_capture(bridge.model_set, "workbuddy", "", list_only=True, _cdp=c)
        check("H1 list 干跑：打印可选模型/当前★/菜单项不支持，不点击选项，Esc 收起弹层",
              rc == 0 and "可选模型" in out and "★当前" in out and "菜单项·不支持切换" in out
              and "配置自定义模型" in out and not c.item_clicks and c.popover is False
              and last_log().get("result") == "list", f"rc={rc} out={out}")

        c = ModelCDP(trigger="模型A", items=[
            {"name": "模型A", "badge": "免费"}, {"name": "GLM-免费", "badge": "免费"},
            {"name": "DeepSeek-免费", "badge": "限时免费"}, {"name": "DS-Pro", "badge": "0.5x"}])
        rc, out = run_capture(bridge.model_auto, "workbuddy", dry_run=True, _cdp=c)
        check("H2 auto --dry-run：按排序选 DeepSeek-免费，只打印不切换不点击",
              rc == 0 and not c.item_clicks and "auto 将选 DeepSeek-免费" in out
              and "1. DeepSeek-免费" in out and last_log().get("result") == "dry-run"
              and last_log().get("to") == "DeepSeek-免费", f"rc={rc} out={out} rec={last_log()}")

        c = ModelCDP(trigger="DeepSeek-免费", items=[
            {"name": "DeepSeek-免费", "badge": "免费"}, {"name": "GLM-免费", "badge": "免费"}])
        rc, out = run_capture(bridge.model_auto, "workbuddy", _cdp=c)
        check("H3 auto 当前已是排序第一 → 幂等 no-op rc=0 不点击",
              rc == 0 and not c.item_clicks and "幂等 no-op" in out and last_log().get("result") == "noop",
              f"rc={rc} out={out}")

        c = ModelCDP(trigger="模型A", items=[
            {"name": "模型A", "badge": "免费"}, {"name": "DeepSeek-免费", "badge": "免费"},
            {"name": "GLM-免费", "badge": "免费"}])
        rc, out = run_capture(bridge.model_auto, "workbuddy", _cdp=c)
        check("H4 auto 切换：选 DeepSeek-免费 并点击切换成功 rc=0，日志 mode=auto result=switched",
              rc == 0 and c.item_clicks == ["DeepSeek-免费"] and "已切换（auto）" in out
              and last_log().get("mode") == "auto" and last_log().get("result") == "switched",
              f"rc={rc} clicks={c.item_clicks} out={out}")

        c = ModelCDP(trigger="模型A", items=[
            {"name": "模型A", "badge": "免费"}, {"name": "GLM-付费", "badge": "0.5x"},
            {"name": "DS-付费", "badge": "1x"}])
        # 去掉免费档（当前模型也改为计费）→ auto 允许低倍率计费档并 WARNING
        c.items = [{"name": "GLM-付费", "badge": "0.5x"}, {"name": "DS-付费", "badge": "1x"}]
        c.trigger_text = "DS-付费"
        rc, out = run_capture(bridge.model_auto, "workbuddy", dry_run=True, _cdp=c)
        check("H5 auto 免费档为空 → 允许低倍率计费档并打 WARNING（选 GLM-付费 0.5x）",
              rc == 0 and "WARNING" in out and "没有任何免费档" in out and "auto 将选 GLM-付费" in out,
              f"rc={rc} out={out}")

        print("I. send_text_with_model 模型失败不发送")
        c = ModelCDP(trigger="模型A", items=[
            {"name": "模型A", "badge": "免费"}, {"name": "付费模型X", "badge": "0.08x"}])
        orig_open = bridge.open_cdp
        bridge.open_cdp = lambda ag, relaunch=False: c
        try:
            ok, detail, info = bridge.send_text_with_model(
                "workbuddy", "hello", expected_chat="测试会话", model_required="付费模型X", allow_paid=False)
        finally:
            bridge.open_cdp = orig_open
        gate_evs = [j for j in c.evs if "btn.click()" in j or "hasBtn" in j]
        check("I1 模型切换失败 → (False, ABORT_MODEL_SWITCH(rc=7)...)，未进入发送闸（无 gate eval）",
              (not ok) and detail.startswith("ABORT_MODEL_SWITCH(rc=7)") and "非免费档" in detail
              and not gate_evs and isinstance(info, dict), f"{ok} {detail} {gate_evs}")

        print("J. DONE actual_model 可选字段（验收 + 验收摘要）")
        ws = tmp / "ws_actual"
        with contextlib.redirect_stdout(io.StringIO()):
            dab.cmd_init(argparse.Namespace(ws=str(ws)))
        bp = tmp / "brief_actual.md"
        bp.write_text("写 1 行成绩", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            dab.cmd_send(argparse.Namespace(ws=str(ws), to="workbuddy", title="模型上报", brief=str(bp),
                                            columns="密号,得分", key="密号", out="o.csv", min_rows=1,
                                            deadline_min=60, priority="普通", note="", chat="会话A", model=""))
        st = dab.load_state(ws)
        tid = sorted(st["tasks"])[-1]
        t = st["tasks"][tid]
        (ws / t["outputs"][0]["path"]).write_text("密号,得分\nA001,92\n", encoding="utf-8")
        (ws / t["done_file"]).write_text(json.dumps(
            {"task": tid, "agent": "workbuddy", "status": "ok", "rows": 1, "notes": "ok",
             "actual_model": "DeepSeek-V4.1-Flash"}, ensure_ascii=False), encoding="utf-8")
        rc, out = run_capture(dab.cmd_verify, argparse.Namespace(ws=str(ws), tid=tid))
        check("J1 DONE 带 actual_model → verify rc=0 且输出记录该字段（仅记录不强制）",
              rc == 0 and "actual_model=DeepSeek-V4.1-Flash" in out, f"rc={rc} out={out}")
        with contextlib.redirect_stdout(io.StringIO()):
            rc_c = dab.cmd_collect(argparse.Namespace(ws=str(ws), tid=tid))
        summ = list((ws / "shared" / tid).glob("*验收摘要*.md"))
        txt = summ[0].read_text(encoding="utf-8") if summ else ""
        check("J2 验收摘要写入「实际模型（DONE actual_model，可选）」",
              rc_c == 0 and "实际模型" in txt and "DeepSeek-V4.1-Flash" in txt, txt[:400])
    finally:
        for k, v in orig.items():
            setattr(bridge, k, v)

    print(f"\n模型选择离线测试：{PASS} 通过 / {len(FAIL)} 失败" + (f" -> {FAIL}" if FAIL else ""))
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
