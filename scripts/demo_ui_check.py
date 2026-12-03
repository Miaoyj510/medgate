# -*- coding: utf-8 -*-
"""演示工作台的**界面端到端**自检（Playwright + 系统 Chrome）。

为什么要有这个脚本：演示工作台是**零构建**的原生 ES module，
没有编译期、也没有前端单测框架 —— 一处语法错就是整页白屏，
一处 `el()` 用错就是弹窗少一个字段。两者都不会让 `pytest` 变红。

这个脚本把演示的**六个动作**在真浏览器里跑一遍，逐项打勾：
受理 → 双岗签核 → 申诉 → 证据包 → 复议裁定 → 归档，
外加规则台账的「人工确认 → 发布」与「跑一次影子」。

用法：
    # 1) 起演示服务（另一个终端）
    .\\scripts\\demo.ps1
    # 2) 跑自检
    .venv\\Scripts\\python.exe scripts\\demo_ui_check.py

依赖：pip install playwright（浏览器可用系统 Chrome，无需 playwright install）。
没有 playwright 或 Chrome 时脚本**跳过**并说明原因，不影响主流程。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# 控制台默认可能是 GBK：强制 UTF-8 输出，避免打勾符号把脚本打崩
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome",
]

results: list[tuple[bool, str]] = []


def check(ok: bool, label: str, detail: str = "") -> bool:
    results.append((ok, label))
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {label}" + (f" — {detail}" if detail else ""))
    return ok


def _chrome() -> str | None:
    for path in CHROME_CANDIDATES:
        if os.path.exists(path):
            return path
    return None


def run(base_url: str, headless: bool) -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("[skip] 未安装 playwright：pip install playwright")
        return 0
    chrome = _chrome()
    if not chrome:
        print("[skip] 未找到系统 Chrome（脚本用系统浏览器，不下载 chromium）")
        return 0

    errors: list[str] = []

    def switch(page, name: str) -> None:
        page.click("#identity-btn")
        page.wait_for_timeout(200)
        page.click(f'.identity-option:has-text("{name}")')
        page.wait_for_timeout(1000)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chrome, headless=headless)
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        page.on("console",
                lambda m: errors.append(f"console.error: {m.text}")
                if m.type == "error" else None)
        page.goto(f"{base_url}console/", wait_until="networkidle")
        page.wait_for_timeout(1000)

        # ---- 受理一件（每次新建，避免依赖库里的既有状态）----
        page.click("#btn-new-case")
        page.wait_for_timeout(300)
        page.fill("#reason-input", "演示自检：受理示例件")
        page.click("#modal-foot .btn-primary")
        page.wait_for_timeout(1500)
        case_id = page.locator(".case-head h2").first.inner_text().split(" ")[0]
        check(bool(case_id), "① 受理示例件", case_id)

        # ---- 双岗签核 ----
        switch(page, "李医保")
        page.click('[data-sign="cost"][data-conclusion="agree"]')
        page.wait_for_timeout(300)
        page.fill("#reason-input", "费用侧线索已逐条核对")
        page.click("#modal-foot .btn-primary")
        page.wait_for_timeout(1300)
        switch(page, "张药师")
        page.click('[data-sign="drug"][data-conclusion="agree"]')
        page.wait_for_timeout(300)
        page.fill("#reason-input", "用药侧线索已逐条核对")
        page.click("#modal-foot .btn-primary")
        page.wait_for_timeout(1300)
        for who in ("李医保", "张药师"):
            switch(page, who)
            btn = page.locator('[data-sign="cross"][data-conclusion="agree"]')
            if btn.count():
                btn.first.click()
                page.wait_for_timeout(300)
                page.fill("#reason-input", "双岗已共同裁决")
                page.click("#modal-foot .btn-primary")
                page.wait_for_timeout(1300)
        check(page.locator("[data-archive]").count() > 0,
              "② 双岗签核 + 跨闸门裁决", "归档按钮出现")

        # ---- 申诉 ----
        page.locator("[data-appeal]").first.click()
        page.wait_for_timeout(300)
        page.fill("#appeal-reason", "该用药存在临床必要性，属合理用药")
        page.click("#modal-foot .btn-primary")
        page.wait_for_timeout(1400)
        check(page.locator(".appeal-item").count() == 1, "③ 发起申诉",
              "申诉回环 1 条")
        check(page.locator("[data-pack]").first.is_disabled(),
              "③b 角色不符时证据包按钮置灰", "药师取不了费用线索的证据包")

        # ---- 证据包 ----
        switch(page, "赵医保")
        page.locator("[data-pack]").first.click()
        page.wait_for_timeout(1400)
        layers = page.locator("#modal-body .clue").count()
        check(layers == 6, "④ 证据包六层", f"{layers} 层")
        page.click("#modal-foot .btn-primary")
        page.wait_for_timeout(400)

        # ---- 复议裁定 ----
        page.locator("[data-decide]").first.click()
        page.wait_for_timeout(400)
        page.fill("#decide-reason", "限价标准与目录一致，申诉不成立，维持原结论")
        page.click("#modal-foot .btn-primary")
        page.wait_for_timeout(1600)
        check("维持" in page.locator(".appeal-item").first.inner_text(),
              "⑤ 复议裁定", "结论已落到申诉回环")

        # ---- 审计轨迹 ----
        page.locator("[data-audit]").first.click()
        page.wait_for_timeout(1200)
        events = page.locator("#modal-body .clue").count()
        check(events >= 5, "⑥ 审计轨迹", f"{events} 条事件")
        page.click("#modal-foot .btn-primary")
        page.wait_for_timeout(400)

        # ---- 归档 ----
        page.locator("[data-archive]").first.click()
        page.wait_for_timeout(300)
        page.fill("#reason-input", "双岗已核，无异议，归档")
        page.click("#modal-foot .btn-primary")
        page.wait_for_timeout(1600)
        check("已归档" in page.locator(".case-head h2").first.inner_text(),
              "⑦ 归档", page.locator(".case-head h2 .chip").first.inner_text())

        # ---- 台账：人工确认 → 发布 ----
        page.goto(f"{base_url}console/#/ledger", wait_until="networkidle")
        page.wait_for_timeout(1200)
        row = page.locator('tr:has-text("COST-SCOPE-002")')
        state_text = row.locator("td").nth(3).inner_text()
        if state_text == "待确认":
            switch(page, "李医保")
            row = page.locator('tr:has-text("COST-SCOPE-002")')
            row.locator("[data-confirm]").click()
            page.wait_for_timeout(400)
            page.fill("#cf-note", "核对原条款与审核逻辑一致")
            page.click("#modal-foot .btn-primary")
            page.wait_for_timeout(1400)
            switch(page, "王维护")
            row = page.locator('tr:has-text("COST-SCOPE-002")')
            row.locator("[data-confirm]").click()
            page.wait_for_timeout(400)
            page.fill("#cf-note", "可发布")
            page.click("#modal-foot .btn-primary")
            page.wait_for_timeout(1400)
            row = page.locator('tr:has-text("COST-SCOPE-002")')
            state_text = row.locator("td").nth(3).inner_text()
            check(state_text == "已确认", "⑧ 规则人工确认（两岗）", state_text)
            row.locator("[data-release]").click()
            page.wait_for_timeout(400)
            page.click("#modal-foot .btn-primary")
            page.wait_for_timeout(1600)
            check("已发布" in page.locator('tr:has-text("COST-SCOPE-002")')
                  .locator("td").nth(3).inner_text(), "⑨ 规则发布")
        else:
            print(f"[skip] 规则人工确认/发布 —— 该候选当前是「{state_text}」，"
                  "本轮不重复确认（确认记录只追加不可改）")

        # ---- 跑影子 ----
        before = page.locator(".metric-grid .stat-value").nth(1).inner_text()
        page.click("#btn-shadow-run")
        page.wait_for_timeout(3000)
        after = page.locator(".metric-grid .stat-value").nth(1).inner_text()
        check(after != before, "⑩ 跑一次影子", f"命中 {before} → {after}")

        browser.close()

    check(not errors, "⑪ 无 JS 运行时错误", "; ".join(errors[:3]))
    failed = [label for ok, label in results if not ok]
    print()
    print(f"合计 {len(results)} 项，失败 {len(failed)} 项")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    print("全部通过。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MedGate 演示工作台 · 界面端到端自检")
    parser.add_argument("--url", default="http://127.0.0.1:8000/", help="演示服务地址")
    parser.add_argument("--headed", action="store_true", help="显示浏览器窗口")
    args = parser.parse_args(argv)
    base = args.url if args.url.endswith("/") else args.url + "/"
    return run(base, not args.headed)


if __name__ == "__main__":
    raise SystemExit(main())
