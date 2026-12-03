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


def _split_ternary(expr: str) -> tuple[str, str, str] | None:
    """顶层三元 → ``(条件, then 分支, else 分支)``；没有则 None。

    R12-S-6''：此前这版实现只按"遇到 ? 就切一刀"分段，**else 分支从未被单独检查**
    —— `x ? 'a' : evil.field` 里 `split(":")[0]` 取到的是 then 分支，
    else 分支里的 `evil.field` 被放行。现在按顶层配对的 `?` / `:` 切开，
    嵌套三元（`a ? b : c ? d : e`）递归处理。
    `??`（空值合并）不是三元，不切。
    """
    depth = 0
    i = 0
    q_index = -1
    while i < len(expr):
        ch = expr[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif depth == 0 and ch == "?" and not (i + 1 < len(expr) and expr[i + 1] == "?"):
            q_index = i
            break
        i += 1
    if q_index == -1:
        return None
    depth = 0
    inner = 0
    i = q_index + 1
    while i < len(expr):
        ch = expr[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif depth == 0 and ch == "?" and not (i + 1 < len(expr) and expr[i + 1] == "?"):
            inner += 1
        elif depth == 0 and ch == ":":
            if inner > 0:
                inner -= 1
            else:
                break
        i += 1
    if i >= len(expr):
        return None
    return expr[:q_index], expr[q_index + 1:i], expr[i + 1:]


def _split_top_level(expr: str, seps: tuple[str, ...]) -> list[str] | None:
    """按顶层的分隔符切分（尊重引号与括号）；没有分隔符返回 None。"""
    parts: list[str] = []
    cur = ""
    depth = 0
    quote = ""
    i = 0
    while i < len(expr):
        ch = expr[i]
        if quote:
            cur += ch
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            cur += ch
            i += 1
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if depth == 0:
            hit = None
            for sep in seps:
                if expr.startswith(sep, i):
                    hit = sep
                    break
            if hit:
                parts.append(cur)
                cur = ""
                i += len(hit)
                continue
        cur += ch
        i += 1
    if not parts:
        return None
    parts.append(cur)
    return parts


def _call_args(expr: str) -> str:
    """取调用表达式的参数部分（按括号配对）。"""
    start = expr.find("(")
    if start == -1:
        return ""
    depth = 0
    for i in range(start, len(expr)):
        if expr[i] == "(":
            depth += 1
        elif expr[i] == ")":
            depth -= 1
            if depth == 0:
                return expr[start + 1:i]
    return expr[start + 1:]


def _split_args(args: str) -> list[str]:
    """按顶层逗号切参数。"""
    out: list[str] = []
    depth = 0
    cur = ""
    for ch in args:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
            continue
        cur += ch
    out.append(cur)
    return out


# 允许出现在 HTML 出口上的**本地调用**：它们自身保证返回的是已转义的片段。
# 其余调用一律要求参数是字面量 —— 数据一旦经过函数就可能把标记带进 HTML。
SAFE_CALLS = {
    "esc",
    "encodeURIComponent",
    "rateText",          # evaluation.js：内部已 esc()
    "icon",              # icons.js：拼的是 SVG 片段（路径与类名不含数据）
    "statusChip",
    "namespaceChip",
    "candidateStatusChip",
    "scopeLabel",
    "badges.join",       # badges 里的每一项都已 esc() 过
}


def _issue(expr: str) -> str | None:
    """返回该插值的隐患描述；None = 合规。"""
    expr = expr.strip()
    if not expr:
        return None
    if expr.startswith(("esc(", "encodeURIComponent(")):
        return None
    # 三元：**条件部分不是渲染内容**，只查 then / else 两个分支（可嵌套）。
    parts = _split_ternary(expr)
    if parts is not None:
        for branch in parts[1:]:
            issue = _issue(branch)
            if issue:
                return issue
        return None
    # 二元运算：`a + b` / `a ?? b` —— 每一侧都要各自过关。
    # （旧扫描器把 `??` 当三元处理，`split(":")[0]` 取到的是左侧之前那一段，
    #   于是 `coverage.total_lines ?? 0` 这类整段被跳过。）
    binary = _split_top_level(expr, ("+", "??"))
    if binary is not None:
        for operand in binary:
            issue = _issue(operand)
            if issue:
                return issue
        return None
    if CALL.match(expr):
        # R12-S-6''：此前**任何**函数/方法调用都被放行（"函数自己负责"），
        # 于是 `JSON.stringify(evil)` / `String(evil.x)` / `evil.x.slice(0,9)`
        # 三种形状全部漏检。现在只有 SAFE_CALLS 里的本地函数豁免，
        # 其余调用的**参数**与**接收者**都必须是字面量。
        name = expr.split("(", 1)[0].strip()
        if name in SAFE_CALLS:
            return None
        if "." in name:
            receiver = name.rsplit(".", 1)[0]
            if not _is_literal(receiver):
                return f"方法调用的接收者未转义: {receiver}"
        for arg in _split_args(_call_args(expr)):
            arg = arg.strip()
            if not arg:
                continue
            if _is_literal(arg):
                continue
            if arg.startswith(("esc(", "encodeURIComponent(")):
                continue
            return f"调用 {name} 的参数未转义: {arg}"
        return None
    if re.fullmatch(r"[-+]?\d+(\.\d+)?", expr):
        return None
    if re.fullmatch(r"'[^']*'|\"[^\"]*\"", expr):
        return None
    return f"未转义: {expr}"


def _is_literal(expr: str) -> bool:
    """字面量（字符串 / 数字）？"""
    expr = expr.strip()
    if len(expr) >= 2 and expr[0] == expr[-1] and expr[0] in "'\"":
        return True
    return bool(re.fullmatch(r"[-+]?\d+(\.\d+)?", expr))


def find_unescaped_in(fragments: list[str]) -> list[str]:
    """扫描给定的模板片段，返回未转义的插值描述（供盲区自测用）。"""
    violations: list[str] = []
    for fragment in fragments:
        for interp in INTERP.finditer(fragment):
            issue = _issue(interp.group(1))
            if issue:
                violations.append(f"{fragment}  →  {issue}")
    return violations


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


def test_scanner_catches_the_three_known_blind_spots():
    """R12-S-6'' 点名的三个盲区，扫描器必须**都**报出来。

    ① 三元的 else 分支（`x ? 'a' : evil.field`）
    ② `JSON.stringify(evil)` —— 数据经函数后可能带进 HTML
    ③ `evil.x.slice(0, 9)` —— 方法调用同样不被豁免
    """
    violations = find_unescaped_in([
        "${x ? 'a' : evil.field}",
        "${JSON.stringify(evil)}",
        "${evil.x.slice(0, 9)}",
    ])
    assert len(violations) >= 3, violations


def test_scanner_does_not_flag_safe_shapes():
    """收紧后的扫描器不得误伤既有写法。"""
    violations = find_unescaped_in([
        "${esc(a.clue_id)}",
        "${x ? esc(a) : esc(b)}",
        "${icon('check', 'icon icon-sm')}",
        "${esc(String(e.at || '').replace('T', ' ').slice(0, 19))}",
        "${esc(a ?? '—')}",
        "${'前缀：' + esc(a)}",
    ])
    assert not violations, violations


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
