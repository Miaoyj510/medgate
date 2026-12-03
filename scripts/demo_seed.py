"""演示工作台的种子装载（跨平台共用）。

做的事：
  1. 建一个**独立的**演示库（默认 medgate/data/demo.db，不碰开发库）；
  2. 灌入全套脱敏种子 + 演示账户凭据（令牌来自种子文件，明文公开，仅演示用）；
  3. 受理两件示例案（一件线索丰富、一件简单），让工作台一打开就有东西看；
  4. 发布一条属地增补限价规则，让「规则台账」页也有内容。

用法：
    python scripts/demo_seed.py                 # 建库并灌种子
    python scripts/demo_seed.py --reset         # 先删旧库再建
    python scripts/demo_seed.py --db <路径>
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "medgate" / "src"))

DEFAULT_DB = ROOT / "medgate" / "data" / "demo.db"
SEED = ROOT / "medgate" / "seed"

# 规则维护岗账户名（发布权归属，R12-S-4''：发布人须在资格表登记）
KEEPER_ACTOR = "王维护"

DEMO_ACCOUNTS = [
    ("李医保", "医保办审核员", "demo-token-li-yibao-01"),
    ("张药师", "临床药师", "demo-token-zhang-yaoshi"),
    (KEEPER_ACTOR, "规则维护岗", "demo-token-wang-weihu"),
    ("赵医保", "医保办审核员", "demo-token-zhao-yibao"),
    ("孙药师", "临床药师", "demo-token-sun-yaoshi"),
]

CASE_RICH = {
    "case_id": "DEMO-0001",
    "region": "江西-南昌",
    "service_date": "2026-03-14",
    "allergies": ["青霉素"],
    "diagnoses": [{"name": "2型糖尿病"}, {"name": "上呼吸道感染"}],
    "lines": [
        {"line_ref": "L1", "local_code": "XY0002", "name": "二甲双胍缓释片",
         "spec": "0.5g", "price": 0.50, "unit": "片"},
        {"line_ref": "L2", "local_code": "XY0001", "name": "阿莫西林胶囊",
         "spec": "0.25g", "price": 0.35, "unit": "粒"},
        {"line_ref": "L3", "local_code": "FY0001", "name": "静脉输液",
         "price": 5.0, "unit": "次", "mapping_type": "service_item"},
    ],
    "prescriptions": [
        {"rx_ref": "RX1", "name": "二甲双胍缓释片", "dosage_form": "片剂",
         "spec": "0.5g", "dose": 500, "dose_unit": "mg", "dose_basis": "daily"},
        {"rx_ref": "RX2", "name": "阿莫西林胶囊", "dosage_form": "胶囊",
         "spec": "0.25g", "dose": 0.25, "dose_unit": "g",
         "dose_basis": "single", "frequency": 3},
    ],
}

CASE_SIMPLE = {
    "case_id": "DEMO-0002",
    "region": "江西-南昌",
    "service_date": "2026-03-20",
    "allergies": [],
    "diagnoses": [{"name": "心力衰竭"}],
    "lines": [
        {"line_ref": "L1", "local_code": "XY0003", "name": "地高辛片",
         "spec": "0.25mg", "price": 0.30, "unit": "片"},
    ],
    "prescriptions": [
        {"rx_ref": "RX1", "name": "地高辛片", "dosage_form": "片剂",
         "spec": "0.25mg", "dose": 0.25, "dose_unit": "mg",
         "dose_basis": "single", "frequency": 1},
    ],
}


CASE_ARCHIVED = dict(CASE_RICH, case_id="DEMO-0003")
CASE_REJECTED = dict(CASE_RICH, case_id="DEMO-0004")
CASE_APPEALED = dict(CASE_RICH, case_id="DEMO-0005")
# 硬阻断件：声明的目录版本与就诊日解析出的版本不一致 → HB-1 阻断
CASE_BLOCKED = dict(
    CASE_SIMPLE,
    case_id="DEMO-0006",
    declared_catalog_version="NRDL-2024",
)
# 纯费用件：只有费用明细、**没有处方** → 用药侧无判定内容（可走免除声明）
CASE_COST_ONLY = {
    "case_id": "DEMO-0007",
    "region": "江西-南昌",
    "service_date": "2026-03-14",
    "allergies": [],
    "diagnoses": [{"name": "2型糖尿病"}],
    "lines": [
        {"line_ref": "L1", "local_code": "XY0002", "name": "二甲双胍缓释片",
         "spec": "0.5g", "price": 0.50, "unit": "片"},
    ],
    "prescriptions": [],
}


def _seed_closed_cases(session) -> None:
    """造出**不同状态**的演示案：已归档 / 已驳回 / 待复议 / 硬阻断 / 纯费用件。

    为什么要专门造：演示库如果清一色"待签核"，观众看不出系统能走完整
    生命周期，也点不到"复议裁定"与"归档"这两个动作。
    """
    import json

    from medgate.models import CaseRecord
    from medgate.orchestration import run_case
    from medgate.orchestration.appeal import build_evidence_pack, submit_appeal
    from medgate.orchestration.signoff import (
        archive_case,
        open_case,
        sign,
        waive_gate,
    )

    def open_it(case: dict) -> str:
        result = run_case(dict(case), session=session)
        opened = open_case(session, result, raw_case=case)
        session.flush()
        return opened["case_id"]

    def sign_gate(case_id: str, gate: str, actor: str, role: str,
                  conclusion: str = "agree", reason: str = "") -> None:
        sign(session, case_id, gate=gate, role=role, actor=actor,
             conclusion=conclusion, reason=reason or "已逐条核对")
        session.flush()

    def resolve_cross(case_id: str) -> None:
        for actor, role in (("李医保", "医保办审核员"), ("张药师", "临床药师")):
            sign_gate(case_id, "cross", actor, role, "agree", "双岗已共同裁决")

    # ① 已归档：走完双签 → 跨闸门裁决 → 归档（完整闭环的成品件）
    archived_id = open_it(CASE_ARCHIVED)
    sign_gate(archived_id, "cost", "李医保", "医保办审核员")
    sign_gate(archived_id, "drug", "张药师", "临床药师")
    resolve_cross(archived_id)
    archive_case(session, archived_id, actor="李医保",
                 reason="双岗已核，无异议，归档")

    # ② 已驳回：费用侧驳回 → 整件挂起（另一方待办失效）
    rejected_id = open_it(CASE_REJECTED)
    sign_gate(rejected_id, "cost", "李医保", "医保办审核员", "reject",
              "单价与目录支付标准不符，退回医师核对")

    # ③ 待复议：双签后对一条费用线索发起申诉并组装证据包 → 可直接点"裁定"
    appealed_id = open_it(CASE_APPEALED)
    sign_gate(appealed_id, "cost", "李医保", "医保办审核员")
    sign_gate(appealed_id, "drug", "张药师", "临床药师")
    resolve_cross(appealed_id)
    from sqlalchemy import select

    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == appealed_id)
    ).first()
    handoff = json.loads((record.handoff_json if record else "") or "{}")
    clue_ids = list(handoff.get("clue_ids") or [])
    if clue_ids:
        appeal = submit_appeal(
            session, case_id=appealed_id, clue_id=clue_ids[0],
            appellant_role="医保办审核员",
            reason="该用药存在临床必要性，属合理用药",
            expected_action="撤销线索",
        )
        session.flush()
        if appeal.get("appeal_id"):
            build_evidence_pack(session, appeal["appeal_id"])
            session.flush()

    # ④ 硬阻断：声明的目录版本与就诊日解析结果不一致 → HB-1
    open_it(CASE_BLOCKED)

    # ⑤ 纯费用件：没有处方 → 用药侧无判定内容，由对侧岗位显式声明免除
    cost_only_id = open_it(CASE_COST_ONLY)
    sign_gate(cost_only_id, "cost", "李医保", "医保办审核员")
    waive_gate(session, cost_only_id, gate="drug", actor="李医保",
               role="医保办审核员",
               reason="本件无处方，用药侧本轮没有可判定内容")
    session.flush()


def build(db_path: Path, *, reset: bool = False) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if reset and db_path.exists():
        db_path.unlink()
    if db_path.exists():
        print(f"[skip] 演示库已存在：{db_path}（加 --reset 可重建）")
        return

    os.environ["DATABASE_URL"] = f"sqlite:///{db_path.as_posix()}"
    from medgate import config, db

    config.get_settings.cache_clear()
    db.dispose_engine()
    db.init_db()

    from medgate.auth import register_credential
    from medgate.catalog import (
        import_aliases,
        import_catalog,
        import_codes,
        import_price_standards,
        import_scope_elements,
    )
    from medgate.coding.importer import import_code_links
    from medgate.drugs.importer import (
        import_ddi_libraries,
        import_ddi_rules,
        import_ddi_scope,
        import_drug_labels,
    )
    from medgate.models import RuleCandidate
    from medgate.orchestration import run_case
    from medgate.orchestration.signoff import open_case, register_signer
    from medgate.rules import (
        confirm,
        import_rule_batches,
        import_rule_candidates,
        import_rule_codes,
        release_rule,
        required_confirmer_roles,
    )
    from sqlalchemy import select

    with db.session_scope() as session:
        import_catalog(SEED / "catalog_sample.csv", session)
        import_codes(SEED / "codes_sample.csv", session)
        import_aliases(SEED / "catalog_aliases.csv", session)
        import_code_links(SEED / "mappings_sample.csv", session)
        import_price_standards(SEED / "price_sample.csv", session)
        import_scope_elements(SEED / "scope_elements_sample.csv", session)
        import_drug_labels(SEED / "drug_labels_sample.csv", session)
        import_ddi_libraries(SEED / "ddi_libraries_sample.csv", session)
        import_ddi_rules(SEED / "ddi_rules_sample.csv", session)
        import_ddi_scope(SEED / "ddi_scope_sample.csv", session)
        import_rule_batches(SEED / "rule_batch_sample.csv", session)
        import_rule_candidates(SEED / "rule_candidates_sample.csv", session)
        import_rule_codes(SEED / "rule_codes_sample.csv", session)
        for actor, role, _token in DEMO_ACCOUNTS:
            register_signer(session, actor, role)
        for actor, _role, token in DEMO_ACCOUNTS:
            # 库层会校验令牌长度（R12-S-9''），失败要**说出来**而不是静默跳过
            result = register_credential(session, actor, token,
                                        label="演示凭据（非真实凭据）")
            if not result.get("ok"):
                raise SystemExit(f"演示凭据登记失败（{actor}）：{result.get('reason')}")
        session.commit()

        # 发布两条限价规则：一条国家规则、一条南昌属地增补
        for code, scope_type, scope_value in (
            ("COST-LIMIT-001", "global", None),
            ("COST-LIMIT-LOCAL-001", "family", "COST-LIMIT"),
        ):
            candidate = session.scalars(
                select(RuleCandidate).where(RuleCandidate.rule_code == code)
            ).one()
            for role in required_confirmer_roles(candidate):
                confirm(session, candidate, reviewer=f"{role}·王", role=role,
                        note="核对原文无误")
            session.flush()
            # 发布人必须是**资格表里登记过的自然人**（R12-S-4''：
            # 库层自查发布权，不再依赖调用者自觉传 actor_roles）
            release_rule(session, rule_code=code, scope_type=scope_type,
                         scope_value=scope_value, released_by=KEEPER_ACTOR)

        # ---- 受理不同状态的演示案（让"生命周期"一眼可见）----
        for case in (CASE_RICH, CASE_SIMPLE):
            result = run_case(dict(case), session=session)
            open_case(session, result, raw_case=case)
        session.flush()

        _seed_closed_cases(session)
        session.commit()

    db.dispose_engine()
    print(f"[ok] 演示库已就绪：{db_path}")
    print(f"     演示账户：{'、'.join(a for a, _, _ in DEMO_ACCOUNTS)}")
    print("     令牌见 medgate/seed/api_credentials_sample.csv（公开的演示凭据，非真实凭据）")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MedGate 演示工作台 · 种子装载")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="演示库路径")
    parser.add_argument("--reset", action="store_true", help="先删旧库再建")
    args = parser.parse_args(argv)
    build(Path(args.db).resolve(), reset=args.reset)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
