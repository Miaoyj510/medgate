"""前端渲染前转义的回归保护（R11-S-25'）。

上一轮我们在提交信息里声称"所有来自后端的数据渲染前都转义"，但**零测试钉死**：
删掉任何一处 `esc()`，全量用例照样全绿。本文件把那条主张变成可执行检查：

  ① **静态**：扫描 webui 里**真正的 HTML 出口**（`innerHTML` / `el()` / `openModal` 的
     body 字符串），凡是插值的后端数据都必须经 `esc()`；
  ② **行为**：`esc()` 本身必须真的把可执行标记转义掉（用 node 实跑一遍真实函数）。

只扫 HTML 出口：URL 拼接、JS 字符串、类名不是注入点，扫它们只会制造噪声。
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

WEBUI_DIR = Path(__file__).resolve().parent.parent / "src" / "medgate" / "webui"
# icons.js 拼的是 SVG 片段（路径与类名不能转义），单独排除
SKIP_FILES = {"icons.js", "api.js"}
CALL = re.compile(r"^[A-Za-z_$][\w.$]*\s*\(")
TEMPLATE = re.compile(r"`([^`]*)`", re.S)
INTERP = re.compile(r"\$\{([^{}]*)\}")


def _ternary_branches(expr: str) -> list[str]:
    depth, cur, out = 0, "", []
    for ch in expr:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if depth == 0 and ch == "?":
            out.append(cur)
            cur = ""
            continue
        cur += ch
    out.append(cur)
    return out


def _issue(expr: str) -> str | None:
    """返回该插值的隐患描述；None = 合规。"""
    expr = expr.strip()
    if not expr:
        return None
    if expr.startswith(("esc(", "encodeURIComponent(")):
        return None
    if CALL.match(expr):
        return None                      # 函数返回值由该函数自己负责
    if "?" in expr:
        for branch in _ternary_branches(expr)[1:]:
            branch = branch.strip()
            if not branch:
                continue
            branch = branch.split(":")[0].strip() if ":" in branch else branch
            if branch.startswith(("'", '"')) or branch.isdigit():
                continue
            if branch.startswith("esc("):
                continue
            return f"三元分支未转义: {branch}"
        return None
    if re.fullmatch(r"[-+]?\d+(\.\d+)?", expr):
        return None
    if re.fullmatch(r"'[^']*'|\"[^\"]*\"", expr):
        return None
    return f"未转义: {expr}"


def find_unescaped() -> list[str]:
    """扫出所有 HTML 出口上未转义的插值。"""
    violations: list[str] = []
    for path in sorted(WEBUI_DIR.rglob("*.js")):
        if path.name in SKIP_FILES:
            continue
        src = path.read_text(encoding="utf-8")
        for match in TEMPLATE.finditer(src):
            # views/ 与 app.js 里的模板字面量**全部**按 HTML 出口对待：
            # 渲染函数普遍是先 return 模板再赋给 innerHTML，
            # 只认"紧跟 .innerHTML"会漏掉绝大多数出口。
            for interp in INTERP.finditer(match.group(1)):
                issue = _issue(interp.group(1))
                if issue:
                    line = src[:match.start() + interp.start()].count("\n") + 1
                    violations.append(f"{path.name}:{line}  {issue}")
    return violations


def test_all_html_sinks_escape_backend_values():
    """所有 HTML 出口上的插值都必须转义。"""
    violations = find_unescaped()
    assert not violations, "前端存在未转义的插值：\n" + "\n".join(violations)


def test_scanner_actually_catches_a_removed_escape():
    """扫描器本身要**有发现力**：拿掉一处 esc()，它必须报出来。

    没有这一条，上面那条用例就是"恒真"的 —— 扫描器坏了也照样绿。
    """
    target = WEBUI_DIR / "views" / "workbench.js"
    original = target.read_text(encoding="utf-8")
    marker = "${esc(ref.quote || '（无依据原文）')}"
    assert marker in original, "用例所依赖的插值点不存在，需同步更新"
    try:
        target.write_text(
            original.replace(marker, "${ref.quote || '（无依据原文）'}"),
            encoding="utf-8", newline="\n")
        violations = find_unescaped()
        assert violations, "去掉一处 esc() 后扫描器仍报 0 处 → 扫描器没有发现力"
    finally:
        target.write_text(original, encoding="utf-8", newline="\n")


def test_esc_function_neutralizes_markup():
    """esc() 本身要真的把可执行标记转义掉（用 node 实跑真实函数）。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("本机没有 node，跳过 JS 侧行为实测")
    app_js = (WEBUI_DIR / "app.js").read_text(encoding="utf-8")
    start = app_js.index("const ESCAPES")
    end = app_js.index("export function el(")
    snippet = app_js[start:end] + """
const payload = '<script>alert(1)</script>';
if (esc(payload).includes('<script>')) { console.log('NOT-ESCAPED'); process.exit(1); }
if (!esc(payload).includes('&lt;script&gt;')) { console.log('NOT-ESCAPED'); process.exit(1); }
console.log('OK');
"""
    result = subprocess.run([node, "-e", snippet], capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout
