# -*- coding: utf-8 -*-
"""增量 1.28 —— 演示流程缺陷修复的静态钉死用例。

1.27 的真浏览器自检暴露了三个**零构建前端 / 脚本层面**的缺陷（pytest 不会因此变红）：

  ① 受理示例件后**不自动选中新件**：`refresh()` → `renderWorkbench` 只在
     `selectedId` 为空 / 失效时才回落到 `cases[0]`，于是右栏仍停在旧案件 ——
     干净演示库上自检第 ② 步因此超时。
  ② 自检第 ① 项**判定为假**：只读「当前选中案件」的标题，新件没被选中也是 PASS。
     此前几次「12 项全过」是在被污染的演示库上跑的假通过。
  ③ 案件号在**模块加载时只算一次**，同一页面里第二次受理必然撞
     `POST /cases` 的 409 CASE_EXISTS（服务端禁止同 case_id 重提）。

这一组用例把它们钉死在源码里，并额外要求自检脚本**不能静默崩掉**
（等不到元素时记 FAIL + 出汇总，而不是等满 30s 后抛未捕获异常）。
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

MEDGATE_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = MEDGATE_DIR.parent
WEBUI_DIR = MEDGATE_DIR / "src" / "medgate" / "webui"
WORKBENCH = WEBUI_DIR / "views" / "workbench.js"
UI_CHECK = REPO_ROOT / "scripts" / "demo_ui_check.py"


def _function_body(src: str, header: str) -> str | None:
    """取一个 JS 函数的函数体（按花括号配平）。

    只用于 `openNewCase()` 这类函数体里没有模板插值的函数；
    用例本身会断言取到了函数体，取不到就报出来（而不是静默跳过）。
    """
    start = src.find(header)
    if start < 0:
        return None
    open_at = src.find("{", start)
    if open_at < 0:
        return None
    depth = 0
    for i in range(open_at, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[open_at + 1:i]
    return None


# 「① 受理示例件」这条 check 的条件若只是 bool(变量) → 假判定（1.27 排查出的假通过）
_FAKE_FIRST_ITEM = re.compile(r'check\(\s*bool\([^)]*\)\s*,\s*"① 受理示例件"')


def _violations(workbench: str, check_src: str) -> list[str]:
    """把 1.28 的三条修复 + 自检护栏逐条检查一遍，返回缺失项。"""
    bad: list[str] = []

    # ---- ① 受理后必须自动选中刚建的件 ----
    body = _function_body(workbench, "async function openNewCase()")
    if body is None:
        bad.append("workbench.js 里找不到 openNewCase()")
    else:
        for token in ("api.createCase(demoCase())", "res && res.case_id",
                      "state.selectedId = newId", "state.caseStatus = ''"):
            if token not in body:
                bad.append(f"openNewCase() 缺少 {token!r}（受理后不会自动选中新件）")

    # ---- ③ 案件号必须每次提交重新生成 ----
    if "const DEMO_CASE = {" in workbench:
        bad.append("案件号仍在模块加载时算一次 → 第二次受理必撞 409 CASE_EXISTS")
    if "function demoCase()" not in workbench:
        bad.append("缺少 demoCase() 工厂函数（每次受理应重新生成案件号）")

    # ---- ② 自检第 ① 项必须是真判定 ----
    for token in ("new_id != prev_id", "selected_id == new_id"):
        if token not in check_src:
            bad.append(f"demo_ui_check.py 缺少真判定 {token!r}")
    # ① 的判定条件若只是「某个变量非空」，就是假判定：无论新件有没有被选中都 PASS。
    if _FAKE_FIRST_ITEM.search(check_src):
        bad.append("① 仍是假判定（只读当前选中案件的标题，未验证新件被选中）")
    if "①b 连续受理两件不撞 409" not in check_src:
        bad.append("缺少 ①b 连续受理两件的覆盖")

    # ---- 自检不能静默崩掉 ----
    for token in ("class Abort", "def need(", "except Abort", "return _summary()"):
        if token not in check_src:
            bad.append(f"demo_ui_check.py 缺少护栏 {token!r}")
    if 'wait_until="networkidle"' in check_src:
        bad.append("仍在用 networkidle（页面卡住时它自己就会一直等）")
    if check_src.count("need(page,") < 8:
        bad.append(f"need() 的调用点只有 {check_src.count('need(page,')} 处：护栏定义了却没铺到各动作入口")

    return bad


def _sources() -> tuple[str, str]:
    return (
        WORKBENCH.read_text(encoding="utf-8"),
        UI_CHECK.read_text(encoding="utf-8"),
    )


def test_demo_flow_fixes_are_in_place():
    """1.28 的三条修复 + 自检护栏必须在源码里（防止「文档说修好了、代码没动」）。"""
    workbench, check_src = _sources()
    assert not _violations(workbench, check_src), "；\n".join(_violations(workbench, check_src))


@pytest.mark.parametrize(
    "target,old,new,reason",
    [
        ("workbench", "state.selectedId = newId", "/* 被改坏 */", "受理后不选中新件"),
        ("workbench", "function demoCase()", "const demoCase = {}", "案件号不再每次生成"),
        ("check", "new_id != prev_id", "True", "① 退回假判定"),
        ("check", "selected_id == new_id", "True", "① 不再核对列表选中行"),
        ("check", 'wait_until="domcontentloaded"', 'wait_until="networkidle"',
         "退回 networkidle"),
        ("check", "except Abort", "except ValueError", "护栏被摘掉 → 异常会吞掉汇总"),
        ("check", "need(page,", "# need(page,", "护栏调用点被注释掉（定义了却不用）"),
    ],
)
def test_scanner_actually_catches_each_regression(target, old, new, reason):
    """检查器必须有发现力：把每一处修复逐一改坏，它都必须报出来。

    全部在**内存里的副本**上做，不碰工作区文件。
    """
    workbench, check_src = _sources()
    haystack = workbench if target == "workbench" else check_src
    assert old in haystack, f"用例依赖的片段不存在，需同步更新：{old!r}"

    if target == "workbench":
        workbench = workbench.replace(old, new, 1)
    else:
        check_src = check_src.replace(old, new, 1)

    bad = _violations(workbench, check_src)
    assert bad, f"把「{reason}」改坏后检查器仍报 0 处 → 检查器没有发现力"


def test_fake_first_item_is_detected():
    """把 ① 换回旧的假判定，检查器必须报出来（这是 1.27 排查出的假通过）。"""
    workbench, check_src = _sources()
    old = '        new_id = page.locator(".case-head h2").first.inner_text().split(" ")[0]\n'
    assert old in check_src, "用例依赖的片段不存在，需同步更新"
    mutated = check_src.replace(
        old,
        old + '        check(bool(new_id), "① 受理示例件", new_id)\n',
        1,
    )
    assert _violations(workbench, mutated), "假判定回来了却没被发现"


def test_workbench_js_syntax_ok():
    """零构建前端没有编译期：`node --check` 实跑一遍语法。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("未安装 node，跳过 JS 语法检查")
    proc = subprocess.run([node, "--check", str(WORKBENCH)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_ui_check_script_compiles():
    """自检脚本自身不能有语法错（它一崩，演示就没有可信的验证手段）。"""
    proc = subprocess.run([sys.executable, "-m", "py_compile", str(UI_CHECK)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
