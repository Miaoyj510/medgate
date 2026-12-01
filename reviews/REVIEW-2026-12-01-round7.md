# 评审报告 · MedGate 第 7 轮（增量 1.11 双岗签核 + 1.12 申诉复核 + 第 6 轮整改复核）

- **评审范围**
  - ① 增量 1.11：`models/case.py`（`case_record` / `signoff_record` / `audit_event`）、`orchestration/signoff.py`（`open_case` / `sign` / `case_status` / `can_archive` / `escalate` / `audit_trail`）、`tests/test_signoff.py`
  - ② 增量 1.12：`models/appeal.py`（`appeal_record` / `evidence_pack` / `appeal_snapshot`）、`orchestration/appeal.py`（`submit_appeal` / `build_evidence_pack` / `decide_appeal` / `appeal_status`）、`tests/test_appeal.py`
  - ③ 第 6 轮整改：`orchestration/case.py`、`drugs/ddi.py`、`models/ddi.py`、`drugs/review.py`、`drugs/importer.py`、`elements.py`、`cost/scope.py`、`cost/gate.py`、`codes.py`、`common/text.py`、`tests/test_review_round6_fixes.py`、`scripts/migrate_s2.py`、`tests/conftest.py`
- **评审提交**：`efc7db4`（实现提交 `3df8f13`，第 6 轮报告并入 `d7816b4`）；`HEAD = review/medgate-v1 = main = origin/main` 同点
- **验证方式与结果**：`PYTHON=<py3.12> bash scripts/verify.sh` → ruff `All checks passed!` → pytest **208 passed** → 冒烟「编排：状态 needs_human、冲突 3 处、线索 6 条；双岗签核 G1_PENDING→G1_BOTH_SIGNED（单岗不得归档）；申诉：六层证据包 6 层、结论「撤销线索」→G1_SIGNED_OVERRIDE」→ `全部通过。`（冒烟现在打印每个测试文件的 `def test_` 数，R6-S10 已采纳）
- **取证方式**：仓库外只读探针（`C:/Users/DELL/AppData/Local/Temp/medgate_r7_probe/probe7.py`），标「探针」处均为实测输出；另附三个新测试文件的逐条清点
- **上一轮遗留的 `reviews/_d.py`、`_digest.txt`**：实现方已清理，本轮工作区无残留

## 一、结论（一句话）

第 6 轮的 6 个阻断项**全部真修**（DDI 库优先级与同优先级未判定、覆盖校验与生效区间、`run_case(session=)` 同快照、SQLite 强制串行、HB-4 丢弃并计数转降级、导入覆盖留痕、测试库 autouse 隔离），PRD 8.6 Handoff 十字段也补齐了；但 1.11/1.12 作为最后一道人工闸门，**放行条件本身是漏的**：带跨闸门冲突的案子医保办一签就能归档、同一个自然人能签满两岗、驳回与申诉期间签核不受任何约束、而**用药侧线索从结构上就无法完成申诉**。需修改后合并。

## 二、阻断项（必须改才能合并）

| 编号 | 文件:行 | 问题 | 为什么是问题（触发条件） | 建议改法 |
| --- | --- | --- | --- | --- |
| R7-B1 | `orchestration/signoff.py:124-137,299-328`；`orchestration/case.py:337-352` | **归档门形同虚设**。`_required_roles` 只收 `gate in GATE_ROLE`（cost/drug），`cross` 被显式排除（`:134` 注释"cross 不是的一张签核单"）；`can_archive` 又只按这份 `required` 判定。于是三种情况都能归档：① 跨闸门冲突**无人裁决**；② 只有一侧有线索时**单岗签完即归档**；③ 闸门执行失败的那一侧因"没有线索"而**自动免签** | 探针①②：一件只有费用线索（外加 1 处跨闸门冲突）的案子，`gate_requirements=['cost','cross']` → 医保办签一次 → `status=G1_COST_SIGNED`、`can_archive allowed=True、hard_block=None`，药师全程未参与。PRD 8.5 明确 `G1_BOTH_SIGNED` 是 `ARCHIVING` 唯一合法前驱（L925/937/976）、单岗签完不得归档（L923/924）；8.10 L1067 要求冲突进双岗工作台。探针③：闸门一抛异常 → 费用侧无线索 → `gate_requirements=['drug','cross']` → 药师签完（哪怕与费用侧是同一人）就能归档一件"费用侧根本没审"的案子。FR-GATE-06（L502）要求归档前校验证据包/出处/版本齐备，`can_archive` 完全没看。测试清点：单岗归档、跨闸冲突归档、降级侧免签——**均无用例** | ① `can_archive` 增加"存在未裁决的 `cross_gate_flags` → 拒绝（HB-6）"；② 归档要求 cost+drug **两岗都有签核记录**（不按线索推导），确需单侧的例外由数据声明"该侧无判定项"；③ 带 `degradation_flags` / `GATE_ERROR` 的案件不得归档，除非人工在 handoff 上确认降级；④ 按 FR-GATE-06 校验 handoff 的 `evidence_refs` 四项齐全（见 R7-Q1） |
| R7-B2 | `orchestration/signoff.py:169-255` | **`sign()` 不校验案件当前状态**：`G1_REJECTED`、`APPEALED` 下都能继续签，并把状态改写 | 探针：对 `APPEALED` 案件签费用侧 → `ok=True`，状态由 `APPEALED` 变成 `G1_COST_SIGNED`。PRD 8.5 L927「申诉期间原结论冻结，处方不因申诉自动放行」直接失效；同理驳回后另一岗再签会把 `G1_REJECTED` 覆盖成已签状态——"一方驳回即整件挂起"（FR-GATE-02 L498）没有实现载体。测试清点：状态守卫**无用例** | 入口加状态守卫：`status in (G1_REJECTED, APPEALED, APPEAL_PACKET, G2_PENDING, ARCHIVING, ARCHIVED)` → 拒绝签核 + 写 `human.gate.denied` 审计，要求先走显式的"重提 / 申诉结案"迁移 |
| R7-B3 | `orchestration/signoff.py:206-220`；`models/case.py:71-72`；`signoff.py:85-121` | **驳回 → 退回 → 重提整条路径不成立**：唯一键是 `(case_id, gate, role)`，且 `open_case` 重跑只覆盖 handoff、不推进轮次 | 探针：张三签完 cost+drug 后，药师李四想驳回 → `ok=False`「该闸门已签核，只追加不可改」，**状态停在 `G1_BOTH_SIGNED`**，PRD 8.5 L926/960 的 `G1_REJECTED → REVIEWING → 医师改后重提` 进不去；全仓也没有任何把状态改回 `REVIEWING` 的代码（只有 `open_case:112` 新建时可能给）。探针另证：重跑 `run_case + open_case` 后 `handoff_json` 被换成新结果，旧签核记录与旧状态原样保留 → **签核记录声称的"所依据线索快照"与卷宗当前内容不再一致**，PRD 11.5 ③「追加写不可改 + 依据可回放」被破坏。测试清点：`test_signoff.py:155` 测的是"agree 后同闸再签"，**重提路径与重复 open_case 均无用例** | 引入轮次：`case_record` 加 `round`/`revision`，`signoff_record` 唯一键含轮次；重提 = 新轮次（旧轮次签核标记失效但保留），`can_archive` 只认当前轮次；`open_case` 对已存在案件要么拒绝、要么走显式 `reopen_case()` 并写 `case.reopened` 审计 |
| R7-B4 | `orchestration/signoff.py:56-59,176-187` | **HB-9 的"含代签"没有实现**：只比对调用方**自报的 `role`**；既不校验 actor 是否真有该角色（无权限模型入参），也不校验**两岗是否同一自然人** | 探针：`actor="张三"` 先签 cost（role=医保办）再签 drug（role=临床药师）→ 两次都 `ok=True` → `G1_BOTH_SIGNED`、`can_archive=True`。一个账户就完成了双岗，FR-GATE-01「同一角色不得签另一侧」与 HB-9（L1008 明写"含代签"）都落空——代码校验的是"角色填得对不对"，不是"这个人能不能填这个角色"。测试清点：代签**无用例**，且 `test_signoff.py:92` 的注释声称覆盖代签、实际只测角色不符 | ① `sign()` 增加身份上下文入参（`principal` / `actor_roles` 由调用方注入，未注入即拒绝，而不是信任自报）；② 立刻加"两岗 actor 不得相同"检查（这条不需要权限模型也能做）；③ CLI 与文档标明"权限模型未接入前不得用于生产签核" |
| R7-B5 | `orchestration/appeal.py:191-195`；`models/appeal.py:33-35` | **用药侧线索无法完成申诉**：证据包『编码』层写死只从 `raw["lines"]` 里匹配 `fee_line:<line_ref>`，对 `prescription:RX1` / `drug_pair:A+B` 永远取不到 → `missing_layers` 恒含『编码』→ HB-7 永久阻断 | 探针：对处方线索申诉 → `submit ok=True`，但 `build_evidence_pack` 返回 `ok=False、缺层=['编码',…]、hard_block=HB-7`，`decide_appeal:287-294` 因此永远拒绝。FR-APPEAL-01（L487）是"对**任一线索**发起申诉"，而 `SUBJECT_ROLE`（`appeal.py:80-84`）明明已把 `prescription`/`drug_pair` 列为可复议主体——一处认为可申诉，另一处结构上不支持。测试清点：用药侧线索申诉**无用例**（`test_appeal.py:81` 固定取 `fee_line`） | 『编码』层按主体类型分支：`fee_line` 取明细行；`prescription` 取处方行 + 名称归一链（原始名→通用名→目录条目）；`drug_pair` 取两侧处方与药对归一。把六层写成 `LAYER_BUILDERS`（层 × 主体类型），每层各自说明该主体下这一层是什么 |
| R7-B6 | `orchestration/appeal.py:121-148,175-178`；`models/appeal.py:96-105` | **快照与 HB-10 是空转的**：`submit_appeal` 自建快照（`clues_json=None`、`signoffs_json=None` 两字段全仓从未写入），`_recall_snapshot` 只判"快照不存在"（自己刚建的，几乎永不为真）；证据包『人工签核轨迹』层**实时查 `signoff_record`** | 探针：先申诉（`APPEALED`）→ 期间再签一条 → 证据包『人工签核轨迹』里出现了**申诉之后**的签核记录，而 `appeal_snapshot.signoffs_json` 仍是 `None`。FR-APPEAL-02（L488）要求"召回申诉时点快照、形成**不可变**证据包"；8.9 A2 要求含规则/目录/说明书/价格；HB-10（L1009）针对的是"**原版本快照已不可用**"（年度换版后旧条目被删）。这三件都没实现：旧目录条目被删时 `LAYER_CATALOG` 只校验 `catalog_version` 非空（`:223`），证据包照样"六层齐备"，复议时才发现依据已不存在。测试清点：HB-10 的现有用例（`test_appeal.py:145-153`）是**人工删掉快照行**，不是真实换版场景 | ① `submit_appeal` 真正写入 `clues_json` / `signoffs_json`（当点全量），`build_evidence_pack` 一律读快照不读活表；② 增加依据可用性校验：按 `version_triple` 反查 `CatalogEntry` / `DrugLabel` / `PriceStandard` / `DdiRule` 是否仍可取到，取不到 → `APPEAL_REPLAY_UNAVAILABLE` + 转人工（HB-10 的真触发）；③ `EvidencePack` 加 `snapshot_id`，绑死"包来自哪个快照" |
| R7-B7 | `drugs/ddi.py:239-267`；`models/ddi.py:50-67`（`priority` 默认 100） | **跨库按优先级取一库时无视严重程度**：优先级不同就不算 tie，直接用胜出库的分级；未登记的库默认 100（最低） | 探针：已登记库 A（priority=10）写「轻微」，未登记库 B 写「**禁用**」→ 线索 `group=advisory、severity=轻微、confidence=0.5`，`governance=0`、无未判定——一个禁忌组合被降为一条低置信提示。PRD CR-1（L1536）明确"冲突不确定取更保守的一侧（更倾向不出结论）"。`all_libraries` 虽留了痕，但计数与界面都按胜出库分级走，药师看不到 B 库说了什么。测试清点：`test_ddi.py:156` 是两库同"轻微"，**未登记库默认优先级与"低优先级库更严重"均无用例** | ① 胜出库与落选库分级不一致时：取更严重的一侧，或未判定 + 治理待办（"两库分级冲突，请裁定"）；② `ddi_library` 未登记的库视为"优先级未知"而非默认 100：与已登记库并存时直接未判定，并在导入期给 warning |

## 三、建议项（可以改，不阻塞）

| 编号 | 文件:行 | 问题 | 建议 |
| --- | --- | --- | --- |
| R7-S1 | `orchestration/appeal.py:196-199` | 『目录条目』层的 `version_triple` 被填成 `catalog_version`（探针：`{"catalog_version":"NRDL-2025","version_triple":"NRDL-2025"}`），且该层只有版本号、没有条目内容（`restriction_text`/`class_flag`/`price_public`/剂型规格）→ 无法证明"当时目录写了什么" | 用快照里的 `version_key["version_triple"]`；条目层按 `(通用名, 目录版本)` 落当时条目（存进快照），取不到即 HB-10 |
| R7-S2 | `orchestration/appeal.py:206-209` | 『判定链路』层只有 `clue_ids` + `coverage_report`，没有任何判定步骤或状态转移（任务书 B10 问的正是这层） | 落最小链路：`[{check:catalog,state},{check:coding,state},{check:scope,state,required/missed},{check:price,state,limit/line}]`——`cost/gate.py:218-231` 已有这些字段，等于把该明细行原样带进包 |
| R7-S3 | `orchestration/appeal.py:107-116` | `submit_appeal` 不校验 `clue_id` 属于该案件。探针传 `fee_line:不存在的行` → `submit ok=True`，错误表现为「证据包六层不齐：编码、规则条款…」 | A1 阶段对照 handoff 的 `clue_ids` 校验，不属于即拒（`reason="该线索不在此案件内"`），别把输入错误伪装成数据缺口。无用例 |
| R7-S4 | `orchestration/appeal.py:266-309` vs `:80-84` | `decide_appeal` 不校验 `decided_role` 是否与线索主体对口；`SUBJECT_ROLE` 只在 `appeal_status:345` 显示给界面 | 复用 `SUBJECT_ROLE[clue_id 前缀]` 做硬校验（与 HB-9 同构），不对口拒绝 + 写审计。无用例 |
| R7-S5 | `orchestration/signoff.py:97-108` | `open_case` **从不写 `case_record.service_date`**（`models/case.py:55` 有该列 → 永远 NULL）；`version_triple` 在这里又拼了一份，`version_key.to_dict()` 里已有 `VersionKey.version_triple`——两处对 `None` 的输出不同（`?~?@版` vs `None~None@版`）→ 回放比对会误判成版本漂移（R2-S6 正是为此设计的字段） | `record.service_date` 落值；`record.version_triple = version.get("version_triple")`，删本地拼接 |
| R7-S6 | `orchestration/case.py:271-284`、`:287-312` | 数据冲突三处：① 剂量用 `str(a) != str(b)` 比较，探针 `500` vs `500.0`（同一数值不同 JSON 写法）被报成冲突；② 对侧缺项两条文案的括号注释**互反**——`missing_in_prescription`（明细有处方无）写"开了没收"，`missing_in_fee` 写"收了没开"，补件方向会被误导；③ 剂量比较不看 `dose_basis` | 用 `Decimal(str(x))` 相等比较；两句括号对调；仅 `dose_basis` 相同才比剂量 |
| R7-S7 | `orchestration/case.py:229-233` | 语义冲突的 `drug_evidence.label_version` 取的是 `rx["states"]["label"]`（值域 `ok/missing/...`），不是说明书版本 → P6「两侧依据并列」会把一个状态当版本显示 | 取 `detail.label_version`（`review.py:402` 已有），或在处方输出结构里单独带出来 |
| R7-S8 | `orchestration/signoff.py:230-233,331-344` | FR-GATE-02（L498）**双向提醒**与 DG-9（L1026）**超时升级**都没有接口位：`escalate()` 只写审计、不改状态、无到期时间；驳回也没有任何"通知另一岗"的产出（探针审计流只有 `human.gate.signed/denied`） | `case_record` 加 `pending_actions`（谁、做什么、`due_at`）与 `escalated_at`；留一个 `notification_sink` 形参，1.13 前哪怕只落审计事件也比没有入口强 |
| R7-S9 | `codes.py:20-45`（占位规则号） | 任务书 item 27：`COST-CATALOG-001` / `DRUG-DDI-002` 等已被真实线索引用，并随 `evidence_refs` 进卷宗与证据包；而 1.13 的台账体系是 `LOCAL-{统筹区}-{年份}-{序号}`。**上线后改号 = 历史卷宗里的依据编号集体失效** | 现在就建 `rule_code_registry`（`code → 台账号 → 启用区间`），线索只存 `code`，回放时按当时台账版本解析；在 `test_review_round5_fixes.py:261` 那条"类别必须来自 codes.py"旁边再加一条"规则号必须能在 registry 查到" |
| R7-S10 | `scripts/migrate_s2.py:44-58,74-93,120-135` | ① `NEW_COLUMNS` 声明了 `nullable=False` 但 DDL 只用 `type_` 拼 `ADD COLUMN`（SQLite 也不允许给已有行加无默认值的 NOT NULL 列）→ **`drug_label.dosage_form` 实际是可空列，与模型 `Mapped[str]` 不一致，且报告里看不出来**；② `dosage_form` 回填用 `(generic_name, spec)` 的 `.first()`，无 `ORDER BY`、不限目录版本 → 同名同规格多剂型/多版本时会回填成任意一行的剂型（正是本项目七轮反复出现的"取第一条"） | ① 报告里显式输出"该列以可空加入，模型声明 NOT NULL，历史行必须回填或人工处理"，并把这类结构不一致列进 pending；② 仅当 `(通用名,规格)` 唯一确定剂型时才自动回填，多义列 pending。（脚本重复执行安全性 ✓、条目被删列 pending ✓ 都已做对） |
| R7-S11 | `scripts/migrate_s2.py` 全文 | **迁移脚本没有任何测试**（全仓 grep 0 命中），而它是要对开发者/生产库做 DDL 与回填的脚本 | 至少加一条用例：造一个"老结构 + 有数据"的库（手工建表或用 `drop_all`/部分列），跑 `report(apply=True)`，断言列已加、回填结果与 pending 清单正确、**重复执行幂等** |
| R7-S12 | `tests/test_signoff.py:85-184`、`test_appeal.py:105-187`、`test_review_round6_fixes.py:91-317` | 三个新测试文件**对 `codes.py` 零引用**，状态名/事件名/HB 编号全是裸串（`"G1_PENDING"`、`"HB-6"`、`"human.gate.signed"`、`"GATE_ERROR"`、`"语义冲突"`…），而 `codes.py:100-122,147-158` 已有同名常量；对照 `test_orchestration.py:25-26` 已经在用 `CONFLICT_*`。另：`test_signoff.py:92` 注释声称覆盖"含代签"但只测角色不符；`test_drugs.py:269-271` 本轮把 `subject_type` 等值断言放宽成 `∈{prescription,drug_pair}`（削弱） | 断言统一改引常量（本轮正是把状态/事件收进 `codes.py` 的一轮，测试却全用字面量）；代签那条要么补用例要么把注释改掉 |

## 四、待确认（可能是设计取舍）

| 编号 | 文件:行 | 你的疑问 | 两种可能改法 |
| --- | --- | --- | --- |
| R7-Q1 | `orchestration/signoff.py:134`；`case.py:346-350` | `cross` 要不要做成第三张签核单？注释说"cross 不是签核单"，但 PRD P6（L1460-1468）要的是双岗在同一张冲突卡片上给处置四选（维持/撤销/需人工裁定/升级药事会）+ 理由 + 审计，这本身需要落库 | ① `signoff_record` 允许 `gate="cross"`，双人都签过才算裁决完成，`can_archive` 要求每条冲突都有裁决；② 单独建 `conflict_resolution` 表（冲突标识、处置、两名签核人、理由），编排结果给 `unresolved_conflicts` 计数 |
| R7-Q2 | `orchestration/signoff.py:140-150` | 签核"所依据线索快照"存的是**全量** `clue_ids`+`evidence_refs`（任务书 A2）。PRD 11.5 ③ 原文也是"所依据线索快照"，全量不算错；但签核人只处置其中几条时，无法表达"我只对 RX1 负责" | ① 保持全量（审计面完整），`sign()` 增加可选 `covers=[clue_id…]` 表达子集；② 改逐条签核（一条线索一条记录），责任最清晰但记录量放大 |
| R7-Q3 | `orchestration/signoff.py:176-187` | 签核人资格（FR-GATE-05；PRD 8.8/9.8 权限模型未接）。`role`/`actor` 目前全是自报字符串，R7-B4 已指出同一人可签两岗。留白到什么程度算安全？ | ① 立刻定义 `Principal`（`actor` + `roles` + `source`），`sign()` 只接受 Principal，CLI/测试用静态表；② 暂不实现但把 `sign()` 标注为内部函数、接权限模型前不得对外暴露，并在 CLI 加显式确认门槛 |
| R7-Q4 | `drugs/ddi.py:211-232`；`models/ddi.py:70-85` | 覆盖判定要求"该库该药至少一条生效规则"。真没有任何相互作用的药会在所有库永远"未覆盖 → 未判定"（探针：孤儿药×孤儿药2 → `pairs_checked=0/1`），FR-DRUG-08 的覆盖率永远上不去（任务书 C20） | ① 数据侧给负面清单：`ddi_scope` 加 `asserted_no_interaction`（或库级 `coverage_complete` + 药品清单），有声明才判"已核无相互作用"；② 保持"至少一条规则"，但把"库未声明覆盖"与"库声明无相互作用"拆成两个计数，不要都算未判定 |
| R7-Q5 | `drugs/ddi.py:46-53`（`SEVERITY_PROFILE`） | 严重程度 → violation/advisory 的映射写死在代码。PRD FR-DRUG-05 只说"采用数据自带分级 + 展示层附管理策略"，没规定哪一档"要处置"——而这个映射直接决定药师待办量（任务书 A2） | ① 保留代码常量但提到 `codes.py` 与 `CATEGORY_GROUP` 同处，并在文档写明这是院内策略；② 由数据声明（`ddi_library.severity_policy`），院内可调而不改码 |
| R7-Q6 | `case.py:50-53,587`；`codes.py:101` | `STATUS_DEGRADED="degraded"`：PRD 8.5 的 17 个状态（L913-976）里**没有它**（任务书 C18）。探针显示 `open_case` 会落成 `G1_PENDING` 且 `degradation_flags` 进了 handoff，所以只是编排层多一个词 | ① 保留但明确"不是案件状态、只是编排返回值"，并用测试钉住映射关系（degraded → G1_PENDING/REVIEWING）；② 去掉，直接用 `REVIEWING`/`G1_PENDING` + `degradation_flags`（与 PRD L919/L991 一致） |
| R7-Q7 | `case.py:286-312` | 对侧缺项在真实场景是常态（自费药、医保报销部分单列、耗材分开计费），探针一件普通案件就产 3 条冲突，而 `status=needs_human` 完全由冲突驱动 → 案件池全涌向双岗，真冲突被淹没（任务书 C21） | ① 分级：对侧缺项默认 `group=advisory` 且不触发 `needs_human`，只有"同药规格/剂量不一致"算硬冲突；② 引入院内豁免表（自费药清单、耗材规则）后再判 |

## 五、第 6 轮 6 个阻断项复核结论

| 原编号 | 是否已解决 | 证据（file.py:行） | 残留问题 |
| --- | --- | --- | --- |
| R6-B1 闸门失败不改状态、无降级声明 | **已解决** | `case.py:533-556`（异常 → `degradation_flags` + `hard_blocks(code="GATE_ERROR")`）、`:587`（有降级即 `status=degraded`）、`codes.py:101`；`_build_handoff:388-405` 补齐 PRD 8.6 十字段；探针复现；回归 `test_review_round6_fixes.py:84,97,105,116` | `degraded` 不在 PRD 状态集（R7-Q6）；更关键的是失败侧因"无线索"而**免签**，可被归档 → R7-B1③ |
| R6-B2 多库同严重程度静默择一 | **已解决** | `drugs/ddi.py:239-262`（`DdiLibrary.priority` 排名，同优先级 → tie → 未判定 + 治理）、`models/ddi.py:50-67`（新表）、`drugs/importer.py:326+`（`import_ddi_libraries`，注释写明"优先级是数据侧必须给的"） | 优先级**不同**时落选库的更严重分级被丢弃（R7-B7）；未登记库默认 100 而非"未知" |
| R6-B3 `ddi_scope` 无校验、无生效区间 | **已解决** | `models/ddi.py:70-85`（加 `effective_from/to`）、`ddi.py:199-232`（覆盖要求"库当日生效 + 该药至少一条生效规则"）、`importer.py` scope 校验；探针复现（上一轮是"已核无相互作用"，本轮是未判定 + 治理） | "至少一条规则"把真无相互作用的药永久判未判定（R7-Q4） |
| R6-B4 三类冲突漏项、原始名对齐 | **已解决** | `case.py:175-183`（不支付集合）、`:186-235`（按 `generic_name` 对齐 + 两侧 `cost_evidence`/`drug_evidence` 并列）、`:238-312`（规格/剂量/对侧缺项三类）；`cost/gate.py:215-224` 已输出 `generic_name`、`dose`、`dose_unit`（对齐键不是空转，探针复现商品名场景） | 剂量 `str()` 比较假报、对侧缺项文案互反（R7-S6）、`label_version` 取状态（R7-S7）；对侧缺项是否该默认降噪 → R7-Q7 |
| R6-B5 DDI 不进判定线矩阵 | **已解决** | `drugs/review.py:106`（`CHECK_LINES` 含 `interaction`）、`:700-706`（药对状态回填，含 `na`）、`:360`；探针：未导 DDI 库时 `clean=0`、`undetermined=1`；回归 `round6:191,203` | 无（`na` 的处理比我给的两个选项更干净） |
| R6-B6 DDI 依据不可回溯、重导抹空 | **已解决** | `ddi.py:266-275`（`mechanism` 为空 → 不出线索，转未判定 + 治理）、`:283-284,298`（`all_libraries`、`evidence_version`）、`DdiFinding:77-93`（`rule_id`/生效区间）；`importer.py:311-322`（非空→空覆盖 warning"依据丢失"、严重程度变更 warning）；HB-4 丢弃在 `case.py:316-337,609-611`（计数并转 `degradation_flags`）；回归 `round6:220,234` | 线索 `version_triple` 仍是目录三元组（`ddi.py:297`），且 `evidence_version` 只有 DDI 线索有——价格线索的 `price_version`、说明书线索的 `label_version` 仍在 `detail` 里没同等暴露 → 建议统一 `evidence_version` 约定 |
| R6-S5 测试直连工作区默认库 | **已解决** | `tests/conftest.py:35-49` 新增 autouse `_isolated_database`（每用例独立库），不再依赖用例自己记得改 `DATABASE_URL` | 无；建议顺手把 `test_ddi.py:150,164` 也显式请求 `session`，避免语义上仍像"会碰默认库" |

## 六、FR 覆盖对照表（PRD 第 6 章 42 条：P0 34 / P1 8）

状态含义：**已实现** = 判定/数据路径可用；**部分** = 主路径在、缺 PRD 点名的子要求；**未实现** = 无代码路径。（`FR-UI-*` 前缀在 PRD 中不存在，界面用 P1—P8 编号）

| FR 编号 | 状态 | 实现位置 | 说明 |
| --- | --- | --- | --- |
| FR-CAT-01 | 已实现 | `catalog/importer.py`、`models/catalog.py:70-99`、`cost/price.py:129-134` | 目录结构化入库；限价不公开不落值并判不可判定 |
| FR-CAT-02 | 已实现 | `catalog/query.py` + `test_catalog_query.py` 断言无向量依赖 | 确定性查询 |
| FR-CAT-03 | 部分 | `coding/importer.py`、`models/code_mapping.py` | 编码库与 M1—M4 映射在用；ICD-9-CM3 无种子/用例 |
| FR-CAT-04 | 部分 | `catalog/version.py:222-241` | 按体系取版 + 生效区间 ✓；**新增/变更/停用清单未实现**（`catalog_diff` 表无写入路径） |
| FR-CAT-05 | 已实现 | `catalog/version.py:60-71`、各线索 `version_triple` | 但 `signoff.py:99-102` 又拼了一份（R7-S5） |
| FR-CAT-06 | 已实现 | `catalog/query.py:179-201` | 候选集 + 不自行择一 |
| FR-CAT-07 | 未实现 | `models/catalog.py:124-136`（表在） | 协议期内外支付状态判定无任何代码 |
| FR-CAT-08 | 未实现 | — | 只有别名导入，无映射维护界面/流程 |
| FR-COST-01 | 已实现 | `cost/gate.py:108-232` | 五项对照逐条出结论（目录存在性线索在 R4-B7 后补齐） |
| FR-COST-02 | 已实现 | `elements.py`、`cost/scope.py:102-219` | 要素编码化 + 命中/未命中 + 关系标注 |
| FR-COST-03 | 已实现 | `cost/price.py` | 九态，只有 over_limit 出结论 |
| FR-COST-04 | 已实现 | `codes.py:12-25`、`gate.py:127-143` | 五类俱全；扩展类（目录待确认等）未回写 PRD 枚举（R6-Q6 遗留） |
| FR-COST-05 | 已实现 | `gate.py:229-241` | covered/clean/clued/undetermined + 逐条原因 |
| FR-COST-06 | **未实现** | — | 代码与输出里没有任何"本结果为线索/依据，不构成拒付认定"的口径声明字段或文案。**P0** |
| FR-COST-07 | 部分 | `version.py:285-296`、`pick_price_standard` | 属地优先 ✓；PRD 要求的"冲突记录并提示"没有（多版本/多属地并存只变未判定） |
| FR-COST-08 | 部分 | `models/code_mapping.py:72+`（`old_service_code`） | 字段在，新旧项目映射未进闸门一判定 |
| FR-DRUG-01 | 部分 | `drugs/review.py:359-594`、`drugs/ddi.py` | 禁忌/剂量（含 `dose_basis`+频次）/DDI 三线齐；**疗程 duration 无字段无判定** |
| FR-DRUG-02 | 已实现 | `review.py:391-392,462-464,502,556` | 到"表.字段 + 说明书版本"，无章节/页码（第 5 轮已列为已知边界） |
| FR-DRUG-03 | 部分 | `elements.py:65-85`、`review.py:516-574` | 只做病例侧祖先展开；**"双向匹配"的另一方向**（条款要子、病例写父）仍判不符（R6-Q4 未回） |
| FR-DRUG-04 | 部分 | `review.py:492-514`、`codes.py:32` | 登记了黑框文本就提示；**院内高警示药品清单**没有 |
| FR-DRUG-05 | 部分 | `models/ddi.py:31-45`、`ddi.py:46-53` | 五档分级受控 + 管理策略 ✓；"哪档要处置"写死代码（R7-Q5） |
| FR-DRUG-06 | 已实现 | `review.py:548-574` | `group=candidate`、0.5、写明需药师 |
| FR-DRUG-07 | 未实现 | — | 药事会制度 / 专科路径 / 集采目录三层院内约束无建模 |
| FR-DRUG-08 | 已实现 | `review.py:663-680` | `check_matrix`（含 interaction）+ 分线计数 + 治理池 |
| FR-RULE-01 | 未实现 | — | 两库批次导入流水线、候选规则与人工复核清单无 |
| FR-RULE-02 | 未实现 | — | 人工确认入生产规则集、批次号/条款文本/转换人留痕无 → 申诉"修正规则"无处可接 |
| FR-RULE-03 | 未实现 | `models/catalog.py:165-178`（表在，无写入） | 版本差异比对与影响面分析全缺 |
| FR-RULE-04 | 未实现 | — | 灰度切换与回滚无 |
| FR-RULE-05 | 未实现 | — | `LOCAL-{统筹区}-{年份}-{序号}` 命名空间未建；规则号仍是代码常量（R7-S9） |
| FR-RULE-06 | 未实现 | — | 命中分布与误报清单无——**1.12 已产生申诉结论数据，只差聚合** |
| FR-APPEAL-01 | 部分 | `appeal.py:95-136` | 强制理由/期望处置/锚定 clue_id ✓；用药侧线索结构上申诉不通（R7-B5） |
| FR-APPEAL-02 | 部分 | `appeal.py:121-148`、`models/appeal.py:96-105` | 有快照表与 handoff 快照；`clues_json/signoffs_json` 从不写、轨迹层实时读、HB-10 无真触发（R7-B6） |
| FR-APPEAL-03 | 部分 | `appeal.py:186-216` | 六层齐形 + 缺层阻断 ✓；目录条目层空壳且三元组取错、链路层无链路（R7-S1/S2） |
| FR-APPEAL-04 | 部分 | `appeal.py:72-77,266-324` | 四类结论 → 状态映射 ✓；"修正规则走 FR-RULE-02"未接；探针见"撤销线索"并未真正从卷宗撤下该线索（A7 只写审计事件） |
| FR-APPEAL-05 | 未实现 | — | 申诉结果回流规则迭代看板无 |
| FR-GATE-01 | 部分 | `signoff.py:56-59,176-187` | 分侧角色校验 ✓；同一人签两岗未拦（R7-B4） |
| FR-GATE-02 | 部分 | `signoff.py:230-231` | 驳回能写入，但签核无状态守卫、无双向提醒（R7-B2/S8） |
| FR-GATE-03 | 已实现 | `signoff.py:189-204`、`models/case.py:76-85` | 六要素写前校验、缺项拒绝 + 审计 |
| FR-GATE-04 | 部分 | `signoff.py:347-363` | 事件流可回放 ✓；但 handoff 被重跑覆盖、`service_date` 丢失、快照不可变未落地 → "任意时点重建"不成立（R7-B3/S5） |
| FR-GATE-05 | 部分 | `signoff.py:331-344` | 升级不放行 ✓；超时检测、资格判定、归档失败处理均无（归档本身未实现） |
| FR-GATE-06 | **未实现** | `signoff.py:299-328` 只查签核齐备 + 六要素 | 证据包/出处/版本齐备性完全没进归档校验（R7-B1④）。**P0** |
| FR-GATE-07 | 已实现（结构上） | 全本地 SQLite、无外发；`config.py` 密钥 `SecretStr` | 无任何外部调用；导出功能的"最小必要"待实现时再核 |

**汇总**：已实现 12 / 部分 13 / 未实现 17（共 42）。本轮之后仍未闭合且**属于 P0** 的集中在三处：**FR-COST-06（线索口径声明）**、**FR-GATE-06（归档前校验证据包）**、**FR-RULE-01~05 整组**（即 1.13 规则台账，见 R7-S9 的编号映射风险）。

## 七、验证与复现命令

```bash
cd "D:/桌面/AIagent_project/医疗项目/.worktrees/评审"

# 全量：ruff + pytest(208) + 冒烟 + 用例数打印
PYTHON="C:/Users/DELL/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe" \
  bash scripts/verify.sh

# 分块
.venv/Scripts/python.exe -X utf8 -m pytest medgate/tests/test_signoff.py medgate/tests/test_appeal.py
.venv/Scripts/python.exe -X utf8 -m pytest medgate/tests/test_review_round6_fixes.py

# 迁移脚本（默认只报告，不动数据）
.venv/Scripts/python.exe -X utf8 scripts/migrate_s2.py

# 取证探针（R7-B1~B7 与 S1/S3/S6 的实测输出；脚本在仓库外，未入库）
.venv/Scripts/python.exe -X utf8 \
  "C:/Users/DELL/AppData/Local/Temp/medgate_r7_probe/probe7.py"
```

探针关键输出（原样摘录）：

```
B1  只有费用线索 + 1 处跨闸门冲突 → 医保办签完 → can_archive allowed=True hard_block=None
    闸门一抛异常 → gate_requirements=['drug','cross']（失败侧免签）
B2  APPEALED 案件签费用侧 → ok=True，status → G1_COST_SIGNED
B3  药师李四驳回（前人已签）→ ok=False「该闸门已签核，只追加不可改」，status 仍 G1_BOTH_SIGNED
    重跑 run_case+open_case → handoff 换新结果，旧签核与旧状态原样保留
B4  actor=张三 签 cost + drug → status=G1_BOTH_SIGNED，can_archive=True
B5  prescription:RX1 申诉 → 证据包 ok=False 缺层=['编码','人工签核轨迹'] hard_block=HB-7
B6  appeal_snapshot: clues_json=None signoffs_json=None；申诉后的补签进入证据包
B7  A库(priority=10)=轻微 + B库(未登记,默认100)=禁用 → group=advisory conf=0.5 governance=0
C20 零规则但在覆盖表的药对 → pairs_checked=0/1（永远未判定）
C21 dose 500 vs 500.0 → 报数据冲突；两条对侧缺项文案括号互反
C22 限价不符线索 version_triple=…@NRDL-2025 evidence_version=None
handoff 十字段齐备（clue_ids / evidence_refs / gate_requirements / open_questions / audit_ref …）
测试清点：反向断言 signoff 6/10、appeal 3—4/7、round6 8/19；
         代签 / 单岗归档 / 跨闸冲突归档 / 状态守卫 / 重提再签 / 重复 open_case /
         用药侧申诉 / 不存在 clue_id / decided_role 不对口 / 未登记库默认优先级 /
         migrate_s2.py —— **全部无用例**
```

## 八、做得好的地方

- **第 6 轮六条全部修在根上，而且是把根因抽成了公共件**：`DdiLibrary.priority` + 同优先级未判定、`ddi_scope` 生效区间与"至少一条规则"、`run_case(session=)` 同快照 + SQLite 强制串行 + 目录未导入时显式阻断（`case.py:455-470`）、HB-4 丢弃**并计数并转 `degradation_flags`**（`case.py:316-337,609-611`，不是悄悄删掉）、`evidence_version` 把 DDI 依据绑进线索、导入侧"非空→空"覆盖报 warning。`CHECK_LINES` 增加 `interaction` 并按药对回填（含 `na`）比我给的两个选项都干净。
- **PRD 8.6 Handoff 十个字段一次到位**（`case.py:388-405`），把 R6 一直讲的"降级声明"落成了真字段，`audit_ref` 也进了 `case_record`；探针核对必填项齐备。
- **测试隔离的修法是对的**：`conftest.py:35-49` 用 autouse 夹具统一给每个用例独立库，而不是逐条提醒"记得改 DATABASE_URL"——这是把 R6-S5 修成了根因而非补了三个用例。
- **`models/appeal.py` 与 `appeal.py` 的模块注释很诚实**："目录年度换版会让原依据失效，若按最新版重算，结论就不可回放"——本轮的问题恰恰是这句注释还没有对应实现（R7-B6）。有意识比没意识好修。
- **六层缺层即阻断（HB-7）的方向正确**，`decide_appeal` 严格拒绝证据包未齐的复议、`rule_fix_published` 显式为 `false`（A6 不自动发布）——三处都是"宁可挡下来"的正确取舍；签核拒绝还会写 `human.gate.denied` 审计（FR-GATE-04 正好需要）。
- **`scripts/migrate_s2.py` 的姿态对**：默认只报告、`--apply` 才动数据、回填不出来列 pending 而不静默填默认值（注释直接写"不猜"）。
- **冒烟开始打印用例数**，把漂移了六轮的"文档用例条数"从根上拿掉了。

