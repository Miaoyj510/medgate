"""增量 1.29-A：落实第 14 轮评审的 3 条低风险建议。

- **S-9**  `/catalog/query` 非法 `purpose` 此前未被接口层接住 → 公开面上任意
  一个字符串都能打出 **500**（R14 探针实测 `purpose="existence"` → 500）。应 422。
- **S-11** `scripts/verify.sh` 的 `-q` 与 `pyproject.toml` 的 `addopts=-q`
  叠成 `-qq`，pytest 汇总行被吞 —— 评审方每次要另跑一次才拿到用例数。
- **S-10** 存量弱令牌不会被自动清理：长度下限只管**新登记**，鉴权时不复核。
  本片**不改鉴权口径**（兼容存量），只要求 README 成文一条运维指引。

判别力：S-9 的用例断言的是"状态码必须是 422 且不是 500"，
把接口层的 `purpose` 校验器删掉就会变红；S-11/S-10 是静态钉死，
把 `-q` 加回去或把指引删掉同样变红。
"""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from medgate import config, db
from medgate.api import create_app
from medgate.catalog.query import PURPOSES

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent.parent


@pytest.fixture()
def client(monkeypatch):
    """最小可用的接口客户端：只建表，不灌种子数据。

    `/catalog/query` 是**公开端点**（不需要凭据），非法入参必须在
    进入业务逻辑之前就被挡掉 —— 所以这里不需要任何目录数据。
    """
    tmp_dir = TESTS_DIR.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'api.db'}")
    config.get_settings.cache_clear()
    db.dispose_engine()
    db.init_db()
    with TestClient(create_app()) as test_client:
        yield test_client
    db.dispose_engine()
    shutil.rmtree(tmp_dir, ignore_errors=True)


def _query(client, purpose):
    return client.post("/catalog/query", json={
        "region": "江西-南昌", "service_date": "2026-03-14",
        "name": "阿莫西林胶囊", "purpose": purpose,
    })


# ------------------------------ S-9 ------------------------------

@pytest.mark.parametrize("purpose", [
    "existence",          # 大小写错（R14 探针用的就是它）
    "EXISTENCE ",         # 尾部空白
    "SCOPE",              # 近似但不在值域
    "",                   # 空串
    "支付范围",            # 中文
    "EXISTENCE; DROP",    # 夹带
])
def test_bad_purpose_returns_422_not_500(client, purpose):
    """非法用途必须 422，且绝不能是 500（公开面不许被任意输入打出 500）。"""
    resp = _query(client, purpose)
    assert resp.status_code != 500, f"非法 purpose={purpose!r} 打出了 500"
    assert resp.status_code == 422, (
        f"非法 purpose={purpose!r} 应为 422，实得 {resp.status_code}")


def test_bad_purpose_message_lists_allowed_values(client):
    """422 的原因要可读，并且把可选值域列出来（否则调用方只能猜）。"""
    resp = _query(client, "existence")
    assert resp.status_code == 422
    text = resp.text
    for allowed in PURPOSES:
        assert allowed in text, f"422 原因里没有列出可选值 {allowed}"
    assert "existence" in text, "422 原因里没有回显出错的那个值"


@pytest.mark.parametrize("purpose", list(PURPOSES))
def test_valid_purpose_is_not_rejected_by_validator(client, purpose):
    """合法用途不能被新加的校验器误伤。

    空库里版本键解析不出来，会走到 409（HB-1）——那也是"进了业务逻辑"，
    与 422（入参被拒）语义不同，正好用来区分"校验器误杀"与"正常阻断"。
    """
    resp = _query(client, purpose)
    assert resp.status_code != 422, (
        f"合法 purpose={purpose!r} 被校验器误拒：{resp.text}")
    assert resp.status_code in (200, 409), resp.text


# ------------------------------ S-11 ------------------------------

def test_verify_sh_does_not_stack_quiet():
    """verify.sh 不能再自带 `-q`（与 pyproject 的 addopts=-q 叠成 -qq）。"""
    text = (REPO_ROOT / "scripts" / "verify.sh").read_text(encoding="utf-8")
    pytest_lines = [
        ln for ln in text.splitlines()
        if "-m pytest" in ln and not ln.lstrip().startswith("#")
    ]
    assert pytest_lines, "verify.sh 里找不到 pytest 调用行"
    for ln in pytest_lines:
        assert "-q" not in ln, f"pytest 调用行仍带 -q（会叠成 -qq）：{ln}"
    # 前置条件：pyproject 确实自带 -q，所以去掉才是"只留一层"
    pyproject = (REPO_ROOT / "medgate" / "pyproject.toml").read_text(encoding="utf-8")
    assert "-q" in pyproject, "pyproject 的 addopts 里没有 -q，本条前提变了"


# ------------------------------ S-10 ------------------------------

def test_readme_states_weak_token_rotation_guidance():
    """存量弱令牌不会被自动清理 —— 必须成文一条运维指引。"""
    text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "存量弱令牌" in text, "README 没有写存量弱令牌的口径"
    assert "resolve_actor" in text, "README 没有说明鉴权时不复核长度"
    # 指引要可执行：先吊销再重签
    assert "revoke-credential" in text and "register-credential" in text
