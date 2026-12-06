# -*- coding: utf-8 -*-
"""
V-0.0.30 自动录屏审核（默认 100 遍）
- 全程连接【真实服务浏览器】CDP（127.0.0.1:9222），非模拟自证。
- 每遍：全屏截图（录屏帧）+ 面板/状态/退出按钮/人工交互标记/抢单 tab 检查 + 自动修复。
- 结果：F:/tmp/audit_report.json（逐遍明细）与 F:/tmp/audit_summary.txt（汇总）。

可用环境变量：
  BJH_AUDIT_CDP       CDP 地址（默认 http://127.0.0.1:9222）
  BJH_AUDIT_ROUNDS    审核遍数（默认 100）
  BJH_AUDIT_INTERVAL  每遍间隔秒（默认 1.5）
"""
import os
import re
import sys
import json
import time
from collections import Counter

from PIL import ImageGrab
from playwright.sync_api import sync_playwright

BASE = os.path.dirname(os.path.abspath(__file__))
MAIN_PY = os.path.join(BASE, "baijiahao-grabber.py")
CDP = os.environ.get("BJH_AUDIT_CDP", "http://127.0.0.1:9222")
FRAME_DIR = r"F:\tmp\audit_frames"
REPORT = r"F:\tmp\audit_report.json"
SUMMARY = r"F:\tmp\audit_summary.txt"
ROUNDS = int(os.environ.get("BJH_AUDIT_ROUNDS", "100"))
INTERVAL = float(os.environ.get("BJH_AUDIT_INTERVAL", "1.5"))


def extract_panel_js():
    """从主程序提取 TOP_PANEL_JS 源码，供自动修复时重新注入。"""
    try:
        with open(MAIN_PY, "r", encoding="utf-8") as f:
            src = f.read()
        m = re.search(r'TOP_PANEL_JS\s*=\s*r"""(.*?)"""', src, re.S)
        return m.group(1) if m else None
    except Exception:
        return None


# 每个百度 tab 上执行：检查面板/状态/退出按钮/人工交互标记，并（若支持）写一次标记验证监听器
CHECK_JS = r"""() => {
  const panel = document.getElementById('bjh-grabber-panel');
  // V-0.0.31 修正：绝不再合成 pointerdown 事件——它是副作用源，
  // 会触发面板交互/退出逻辑，审核脚本曾因此把两个账号都退出。改为纯读取标记是否受支持。
  let markSupported = false;
  try {
    markSupported = (typeof window.__BJH_TOP_PANEL__ === 'boolean')
      && (!!sessionStorage.getItem('__BJH_TAB_UID__'));
  } catch (e) {}
  let on = false;
  try { on = localStorage.getItem('__BJH_ASSISTANT_ON__') === '1'; } catch (e) {}
  const st = panel ? document.getElementById('bjhGState') : null;
  return {
    panel: !!panel,
    state: st ? (st.textContent || '').trim() : null,
    quit: !!(panel && document.getElementById('bjhGQuit')),
    quitTop: !!document.getElementById('bjhGQuitTop'),  // V-0.0.31 标题栏常驻退出按钮
    hasConfirm: !!window.__BJH_TEST_CONFIRM__,           // 占位：脚本不主动弹窗
    tabUid: (() => { try { return sessionStorage.getItem('__BJH_TAB_UID__'); } catch (e) { return null; } })(),
    on: on,
    markSupported: markSupported,
    fold: (() => { try { return localStorage.getItem('__BJH_GRABBER_FOLD_V4__'); } catch (e) { return null; } })()
  };
}"""


def main():
    os.makedirs(FRAME_DIR, exist_ok=True)
    panel_js = extract_panel_js()
    issues = Counter()
    fixed = Counter()
    rounds = []

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(CDP, timeout=30000)
        ctx = browser.contexts[0] if browser.contexts else None
        if ctx is None:
            print("NO_CONTEXT", flush=True)
            return 2

        for i in range(1, ROUNDS + 1):
            rec = {"round": i, "ts": time.strftime("%H:%M:%S"), "checks": {}, "fixes": []}

            # ① 录屏帧：全屏截图（非模拟，真实桌面）
            try:
                ImageGrab.grab().save(os.path.join(FRAME_DIR, f"frame_{i:03d}.jpg"), quality=60)
                rec["checks"]["screenshot"] = True
            except Exception:
                rec["checks"]["screenshot"] = False
                issues["screenshot_fail"] += 1

            # ② 找出所有百度业务 tab
            try:
                pages = [p for p in ctx.pages
                         if not p.is_closed()
                         and re.search(r"(zhidao|baijiahao)\.baidu\.com", p.url or "", re.I)]
            except Exception:
                pages = []
            rec["checks"]["baidu_tabs"] = len(pages)
            if not pages:
                issues["no_baidu_tab"] += 1

            has_grab = False
            for p in pages:
                if "grabbing-orders" in (p.url or ""):
                    has_grab = True
                try:
                    st = p.evaluate(CHECK_JS)
                except Exception:
                    continue
                key = "panel_" + (p.url or "")[-45:]
                rec["checks"][key] = st

                # 面板缺失 → 自动重新注入
                if not st.get("panel"):
                    issues["panel_missing"] += 1
                    if panel_js:
                        try:
                            p.evaluate(panel_js)
                            fixed["panel_reinjected"] += 1
                            rec["fixes"].append("panel_reinjected")
                        except Exception:
                            pass
                # 状态错误（本地标记 on 但面板显示"已停止"）→ 自动重注入
                if st.get("on") and st.get("state") and "运行" not in st["state"]:
                    issues["panel_state_wrong"] += 1
                    if panel_js:
                        try:
                            p.evaluate(panel_js)
                            fixed["panel_state_fixed"] += 1
                            rec["fixes"].append("panel_state_fixed")
                        except Exception:
                            pass
                # 折叠区退出按钮缺失 → 自动重注入
                if not st.get("quit"):
                    issues["quit_button_missing"] += 1
                    if panel_js:
                        try:
                            p.evaluate(panel_js)
                            fixed["quit_button_reinjected"] += 1
                            rec["fixes"].append("quit_button_reinjected")
                        except Exception:
                            pass
                # V-0.0.31 标题栏常驻退出按钮缺失 → 自动重注入
                if not st.get("quitTop"):
                    issues["quit_top_missing"] += 1
                    if panel_js:
                        try:
                            p.evaluate(panel_js)
                            fixed["quit_top_reinjected"] += 1
                            rec["fixes"].append("quit_top_reinjected")
                        except Exception:
                            pass
                # 人工交互标记监听器缺失 → 记录（重注入无法修，需服务重启）
                if not st.get("markSupported"):
                    issues["human_mark_missing"] += 1

            rec["checks"]["grab_tab"] = has_grab
            if not has_grab:
                issues["no_grab_tab"] += 1

            rounds.append(rec)
            if i % 10 == 0 or i == 1:
                print(f"[{i}/{ROUNDS}] issues={dict(issues)} fixed={dict(fixed)}", flush=True)
            time.sleep(INTERVAL)

        # 清理审核期间合成事件写入的测试标记，避免影响服务后续归位判断
        try:
            for p in ctx.pages:
                try:
                    p.evaluate("() => localStorage.removeItem('__BJH_HUMAN_LAST_TAB__')")
                except Exception:
                    pass
        except Exception:
            pass

    report = {"rounds": ROUNDS, "issues": dict(issues), "fixed": dict(fixed), "detail": rounds}
    with open(REPORT, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    with open(SUMMARY, "w", encoding="utf-8") as f:
        f.write(f"自动审核 {ROUNDS} 遍完成\n")
        f.write(f"问题统计: {dict(issues)}\n")
        f.write(f"自动修复: {dict(fixed)}\n")
        f.write(f"录屏帧目录: {FRAME_DIR}\n")
    print("AUDIT_DONE", dict(issues), dict(fixed), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
