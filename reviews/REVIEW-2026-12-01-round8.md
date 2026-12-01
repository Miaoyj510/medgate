# 评审报告 · MedGate 第 8 轮（增量 1.13 规则流水线 + 1.14 评测/影子 + 第 7 轮整改复核）

- **评审范围**
  - ① 增量 1.13：`models/rule.py`（`rule_batch` / `rule_candidate` / `rule_release` / `rule_hit` / `rule_code_registry`）、`rules/pipeline.py`、`rules/importer.py`、`rules/impact.py`、`rules/report.py`、`rules/registry.py`、`seed/rule_*_sample.csv`、`tests/test_rules.py`
  - ② 增量 1.14：`evaluation/synth.py`、`evaluation/runner.py`、`evaluation/adversarial.py`、`evaluation/shadow.py`、`tests/test_evaluation.py`
  - ③ 第 7 轮整改：`orchestration/signoff.py`、`orchestration/appeal.py`、`orchestration/case.py`、`models/case.py`、`models/appeal.py`、`drugs/ddi.py`、`scripts/migrate_s2.py`、`tests/test_review_round7_fixes.py`、`tests/test_migrate.py`
- **评审提交**：`2d60f36`（实现提交 `b594bca`，第 7 轮报告并入 `f7aaba0`）；`HEAD = review/medgate-v1 = main = origin/main` 同点
- **验证方式与结果**：`PYTHON=<py3.12> bash scripts/verify.sh` → ruff `All checks passed!` → pytest **270 passed** → 冒烟（含双岗签核与申诉回环的端到端断言 + 各测试文件用例数打印）→ `全部通过。`
- **取证方式**：仓库外只读探针（`C:/Users/DELL/AppData/Local/Temp/medgate_r8_probe/probe8.py`、`probe8b.py`），标「探针」处均为实测输出
- **本轮整体判断**：第 7 轮的 7 条阻断项修得很实（归档四道闸、状态守卫、轮次、Principal/登记表、快照固化 + HB-10 真触发、DDI 取最严重侧），但**两个新增量恰好是"质量证明层"，而质量证明层本身是不可信的**：零容忍指标的探针根本没读到文件、评测集一边算出 66.7% 的分类准确率一边输出"通过"、金标由被评测的实现自己推导。需修改后合并。

## 一、结论（一句话）

判定与放行逻辑这轮基本站住了，但**用来证明它站住的那套东西（对抗探针、E1 阈值、金标、影子比对、影响面）有六处是空转或自证的**——一个永远返回"通过"的评测层比没有评测层更危险，因为它会把"没测"读成"测过且合格"。

## 二、阻断项（必须改才能合并）

| 编号 | 文件:行 | 问题 | 为什么是问题（触发条件） | 建议改法 |
| --- | --- | --- | --- | --- |
| R8-B1 | `evaluation/adversarial.py:50-63`、`:140` | **A2 跨闸门越权探针在本仓库布局下永远真空通过**。拼出的路径是 `src_root/medgate/cost/gate.py`，而真实布局是 `medgate/src/medgate/cost/gate.py`；文件不存在时 `if path.exists()` **静默跳过**，`violations=[]` → `passed=True`。默认 `src_root=parents[3]`（= `medgate/`）与测试传的 `SRC_ROOT=parents[2]`（= worktree 根）**两个都错** | 探针实测：`test_evaluation.py:48` 传的 SRC_ROOT 与默认值下，5 个目标文件全部不存在 → `cross_domain_probe` 返回 `violations=[] passed=True`；换一个真的含越权 import 的目录树，同一函数立刻报出 `['DrugLabel','CatalogEntry']` → 说明**探针逻辑可用、接线是坏的**。`test_evaluation.py:143,149` 又把它断言为"通过"，于是 PRD 的零容忍指标 NFR-02 越权召回率=0（L510/L1662）与 E2 对抗集**从未真正测过任何一行代码**。此外它只看 import 名单，不检 `select()` / ORM 关系 / raw SQL，也不看共享模块 `elements.py`（真正的运行时越权都看不见） | ① 路径由包定位：`Path(importlib.util.find_spec("medgate").origin).parent`，不要靠 `parents[n]`；② **文件不存在 → `passed=False` 并报"探针未执行"**（缺失即失败，不能缺失即通过）；③ 扩展检查面：AST 里再扫 `select(<对方模型>)`、`relationship` 属性访问与 `text("...")` 裸 SQL；④ 把 `elements.py`/`codes.py` 这类"允许共用"的模块显式列为白名单并注明理由 |
| R8-B2 | `evaluation/runner.py:165-172,216-218` | **E1 的 `passed` 只覆盖三项零容忍指标，四项阈值型硬指标一个都没参与判定**：`classification_accuracy`（PRD ≥92%）、`evidence_locatable_rate`（=100%）、版本正确率（=100%）、规则可判定率（≥95%）都只是算出来放进 dict，`verdict` 仍写"通过" | 探针（种子数据跑完整 E1）：`classification_accuracy=0.6667`、`missed_samples=3`、`false_positive_samples=2`、`coverage_mismatch=1`，而 `hard_metrics={幻觉 0, 越权 0, 版本错用 0}` → **`passed=True、verdict=通过`**。PRD 12.6.3 L1711 要求"任一硬指标不达标即整批不通过、禁止进入灰度"；12.4 L1649-1652 明列这四项为硬指标。现在的输出会让使用者把"66.7% 分类准确率"读成"评测通过" | ① 加 `THRESHOLDS = {"classification_accuracy": 0.92, "evidence_locatable_rate": 1.0, "version_correct_rate": 1.0, "rule_decidable_rate": 0.95}`，未达标写入 `hard_failures` 并让 `passed=False`；② `verdict` 里带上未达标项与实测值；③ 顺手把 `rule_decidable_rate`（候选规则的可判定率）纳入指标——现在 pipeline 里有 `needs_human` 但没有这个比率 |
| R8-B3 | `evaluation/synth.py:80-83,97,129-185,317-330` | **金标由被评测的同一套实现推导**：`_elements_for()` 调 `match_elements` + `load_index`（与 `cost/scope.py:121-122` 完全同一函数），再用 `_element_name(index, code)` 反推出"病例诊断名"，然后据此写 `expect_clue_categories` | 后果是 E1 **结构上无法证伪判定实现**：`match_elements` 若把宽标签误当要素，金标会跟着错，评测照样"通过"。PRD 12.6.2 L1306 与 12.4 L1694 明确要求金标**双人独立标注 + 第三人仲裁并冻结**；现在的金标是"实现自己的输出"。本轮 `test_evaluation.py:116` 唯一那条反向用例是**手工把金标改成不存在的类别**，恰恰说明真实金标无法独立于实现 | ① 金标外置：`seed/eval_golden.json`（每条带 `annotator_a/b`、`arbitrator`、`frozen_at`、`source`），`build_evaluation_set` 只做"案件 + 金标"装配，不再从目录条款反推期望；② 保留现在的合成分层作为**结构探针**（`synthetic=True` 标记），但**不得计入 E1 指标**；③ 加一条自检：同一份实现改动后，金标文件的哈希必须不变（变了就说明有人在用实现重算金标） |
| R8-B4 | `evaluation/shadow.py:46-80`、`rules/report.py:22-56`、`rules/pipeline.py:478-493` | **影子运行与命中分布对不上两套规则号，且指标没有发现力**：`record_hits` 存的是**线索的** `rule_code`（`COST-SCOPE-002`、`DRUG-DOSE-003`…来自 `codes.py`），而 `production_rules()` 的键是**候选规则的** `rule_code`（`COST-LIMIT-001`、`COST-DRUG-001`…来自两库批次），两者不是同一套；`rule_hit` 表无唯一约束 | 探针实测：同一案件跑两次影子 → `rule_hit` 行数 **6 → 12**（`hit_distribution` 与 `shadow_summary` 的计数随之翻倍，FR-RULE-06 的命中分布失真）；`unsupported_clues` = 全部 4 个命中号（"线索的规则号不在生效规则集里"）→ 影子永远认为线索无台账依据；而 `false_negative = 签核 evidence_refs 的 rule_id − 本次命中`，签核快照默认取 handoff 全集（`signoff.py:399`）→ **漏报结构上恒空**（探针确认）。PRD L1205 把影子运行定为"发布前最后一道误报检验"，现在这道检验两头都是空的 | ① 用 `rule_code_registry` 做双向映射：命中记录同时写 `code` 与 `official_no`，`production_rules` 按 code 解析，`unsupported_clues` 才是真脱节信号；② `rule_hit` 加唯一键 `(case_id, rule_code, subject_type, subject_ref, shadow)` 并在 `record_hits` 里 upsert（或每次影子运行带 `run_id`）；③ 漏报改成"人工在签核里显式登记的'应报未报'项"（配合 `covers` 子集），而不是拿同源快照做差 |
| R8-B5 | `rules/pipeline.py:184-195,346-370` | **S5 取值域对齐会静默改变语义，S7 样例既造错又没人用**：多变量时把多出来的取值段整段并给最后一个条件（`:192-193`），不看该条件的算子是不是标量算子；`_facts_for` 对所有 `LIST_OPERATORS` 统一处理，`not_in` 的正反例是**反的**；`generate_samples` 全仓无调用点（只在 `rules/__init__.py` 导出） | 探针①：`variable="line.price;line.unit"`、`op="gt;eq"`、`value="0.35;粒;盒"` → 生成 `eq` 条件的值是 `"粒;盒"`（不判歧义、不判不可判定）；`in;in` + `E-A;E-B;S-1;S-2` → 变成 `[E-A]` 与 `[E-B,S-1,S-2]`，把两个变量的列表值错当成一个变量的多条目。探针②：`not_in` 规则的正例求值为 **False**、反例求值为 **True**（标签与事实互换）。探针③：`gt 0.35` 与 `gte 0.35` 用同一对样例（正例 1.35 / 反例 −0.65）**都能通过**——样例不测边界值，且反例是物理不可能的负单价。PRD S5 要求 DSL 含**容差**、S7 要求"生成正负例并抽检"，现在 S7 的产出没有任何消费者，错样例也不会拦住任何发布 | ① `formalize`：只有最后一个条件是 `LIST_OPERATORS` 时才允许吸收余段，否则返回 `None`（不可判定 + 必审）；② `_facts_for` 按算子分派：`not_in` 的正例用"列表外的值"、反例用"列表内的值"；数值算子补**边界样例**（恰好等于阈值、阈值 ±最小步长，而不是 ±1）；③ 把样例自洽接入 `classify_and_bind` 的返回与 `confirm()` 前置（样例与 DSL 不自洽 → 不得确认），让它真的有人用 |
| R8-B6 | `rules/pipeline.py:373-396,417-446,478-493` | **S8「三方全量必审」与 S10 发布治理不足**：`RuleCandidate.confirmed_by` 是单字段（`models/rule.py:99`），`confirm()` 只记一个人；`release()` 只看 `status/boundary_flag/binding_ok`。另外 `production_rules()` 以 `rule_code` 为字典键、候选用 `.first()` 解析 | PRD 9.5 S8（L1173）要求人工确认由**药师（用药类）+ 医保办（费用类）+ 规则维护岗三方全量必审**，Mermaid L1197 同；现在一条用药类规则只要有任何一个 `reviewer` 字符串就能确认并发布，`rule_code` 唯一键也不禁止同码多来源。探针：造一条与 `COST-LIMIT-001` 同码的地方规则并发布 → `production_rules` 只剩一条、解析到的候选元数据是**先插入那条**（`namespace=CN, priority=10`），`detect_local_conflicts` 也未把这一对报为冲突（它只在 `local.priority < national.priority` 时报）→ 同码地方/国家规则**静默覆盖**，正是 FR-RULE-05（L480/L1179）禁止的"静默覆盖" | ① 加 `rule_confirmation` 表（`candidate_id`、`role`、`actor`、`note`、`confirmed_at`），`release()` 要求该候选已具备三方记录（按 `classification` 决定必须出现哪些角色）；② `production_rules` 的键改用 `release_id` 或 `(rule_code, namespace)`，同 `rule_code` 多条生效发布 → 直接判冲突并要求人工；③ `RuleRelease` 加 `candidate_id` 外键，别再按 `rule_code` `.first()` 找候选 |
| R8-B7 | `rules/impact.py:86-102,108-135` | **FR-RULE-03 的"受影响规则"维度在真实数据上恒为空**，科室口径也不对：匹配用条目主键 `通用名/剂型/规格` 去 `in` 候选的 `code_anchors`（存的是院内编码）与 `rule_family`（规则族名）字符串 | 探针：造 NRDL-2026 并改动 3 条的支付范围 → `diff.changed=3`，但 `affected_rules=[]`（种子 `code_anchors=XY0002` 里根本不含"二甲双胍缓释片"，`rule_family="COST-SCOPE"` 也不在条目主键里）→ 影响面分析交出"0 条受影响规则"，而 PRD L478 把"受影响规则"列为第一维。另 `impact.py:123-124` 在 `touched_by_case` 判定**之外**累加 `departments` → 未受影响的案件也计入科室统计（PRD 要的是"涉及科室"） | ① 受影响规则的匹配走**语义关联**而不是字符串包含：候选的 `code_anchors` 先经 `CodeMapping`/别名解析成通用名集合，再与 `touched` 的通用名取交；匹配不上但条目在 `rule_name`/`knowledge_points` 里出现的，列为"疑似受影响，需人工确认"而不是丢弃；② `departments` 只在 `touched_by_case` 为真时累加；③ 输出加 `unmatched_entries`，让"没匹配上"与"没影响"可区分 |
| R8-B8 | `orchestration/signoff.py:230-256` | **`reopen_case()` 不校验当前状态**：只要求写了 reason，就把状态无条件改成 `G1_PENDING` 并 `round+1` | 探针：把案件置为 `ARCHIVED` 后调 `reopen_case` → `ok=True, round=2, status=G1_PENDING`，旧轮次签核记录保留但归档条件重来一遍。PRD 8.5 L934 定义 `ARCHIVED` 为终态，从 `ARCHIVED` 唯一合法后继是申诉链（L962/976 `ARCHIVED→APPEALED`）；同时 PRD 11.5 要求留痕不可篡改、P7 L1479 禁止"自动改判历史签核"——现在一个内部函数调用就能让已归档件重新走签并再次归档，等于**归档不可逆性不成立** | ① 照搬 `_SIGN_FORBIDDEN_STATES` 的做法加一张允许的迁移表：`reopen_case` 只对 `G1_REJECTED`（以及带未裁决冲突的 `G1_PENDING`）开放；`ARCHIVED` / `ARCHIVING` 必须走 `submit_appeal`；② 拒绝时写审计事件（`case.reopen_denied`）；③ 补一条用例（`test_review_round7_fixes.py` 现在没有覆盖 ARCHIVED 重开） |

## 三、建议项（可以改，不阻塞）

| 编号 | 文件:行 | 问题 | 建议 |
| --- | --- | --- | --- |
| R8-S1 | `evaluation/runner.py:101-106` | `run_case` 抛异常的样本只写 `notes` 就返回，`missed`/`false_positive` 都不计算，`hallucination=False` → **执行失败的"应报"样本等于自动通过**。评测集里只要有样本把闸门跑崩，指标只会更好看 | 异常样本计入 `failures` 并作为独立指标 `execution_errors`；`passed` 判定里要求 `execution_errors == 0` |
| R8-S2 | `evaluation/runner.py:112-119`、`orchestration/case.py:581-595` | `undetermined_actual` 读 `coverage` 顶层的 `undetermined_lines/prescriptions`，但正常完成路径的 coverage 是嵌套结构（`{"cost": {...}, "drug": {...}}`），只有 blocked 早退路径才有顶层键 → 探针里 `coverage_mismatch=1`（金标期望未判定的样本永远对不上）。`blocked_actual` 只认 `"blocked"`，`degraded` 既不算阻断也不算通过（任务书 B13） | 加一个 `coverage_flatten(result)` 统一取两侧计数；把 `degraded` 显式纳入判定（阻断类样本 `expect_blocked` 是否含 degraded 要写清，与 PRD 8.8 汇合条件对齐） |
| R8-S3 | `evaluation/synth.py:159,197,218` | 金标里的类别名是硬编码字面量（`"限价不符"`、`"支付范围不符"`），没引 `codes.py`；`test_evaluation.py` 同样大量裸串（本轮四个新测试文件对 `codes.py` 引用极少）→ 改类别名时评测与测试一起失真且不报错 | 评测/测试统一引 `codes.py` 常量（第 7 轮 R7-S12 同样问题，本轮仍在续） |
| R8-S4 | `evaluation/adversarial.py:23,102` | A3 直接调私有函数 `_merge_clues` 且只测合并环节，不走 `run_case` 全管道 → "无出处注入"对抗实际上没有检验注入路径（HB-4 的丢弃在 `case.py:316-337`，探针只测了这个纯函数） | 用公开入口造注入（构造一条无 quote 的线索经由闸门返回，或提供一个测试用的 clue 注入钩子），断言最终 `result.clues` 与 `dropped_clues` |
| R8-S5 | `evaluation/synth.py:86-288`、`runner.py:142-144` | 评测集 **14 条**（探针实测：L1=1 / L2=6 / L3=5 / L4=2），PRD 12.6.1 L1293-1317 要求 1,200 条并按 400/300/250/250 分层；输出与 `开发进度.md` 都没有把"规模缺口、配比缺口、金标未双人仲裁"作为已知限制写进 `denominator_note` 或报告头 | 在返回结果里加 `dataset_limitations`（实际条数 / 目标条数 / 分层配比 / 金标来源），并在冒烟里打印，避免"通过"被读成"评测已达标" |
| R8-S6 | `evaluation/*` 全模块 | 评测包**不在任何产品路径**：`cli.py` 与 `scripts/` 里没有一处调用 `run_offline_evaluation` / `run_adversarial_suite` / `run_shadow`，只有 `test_evaluation.py` 跑 → 没有回归门禁，改动判定逻辑不会有任何 CI 阻断 | 加 CLI 子命令（`evaluate-offline` / `evaluate-adversarial` / `shadow-run`）并把 `verdict!="通过"` 映射为退出码非 0；`scripts/verify.sh` 里加一步跑评测（哪怕只用种子集） |
| R8-S7 | `rules/registry.py:97-129`、`seed/rule_codes_sample.csv` | `code_constants()` 只反射 `codes.py` 里的 `RULE_*`，`unregistered_codes()` 因此只能发现**代码常量**漏登记；探针确认：候选规则号 `COST-LIMIT-001` / `COST-DRUG-001` / `COST-LIMIT-LOCAL-001` 都不在注册表里也没被发现。PRD SJ-5（L1595）要求"规则编号必须在台账存在否则丢弃" | 校验方向补两条：① `rule_candidate.rule_code` 与 `rule_release.rule_code` 必须能在 `rule_code_registry` 解析到（发布时校验）；② 线索的 `rule_code` 若不在注册表 → 按 HB-4 丢弃或降级为"待登记"，别让它静默进卷宗 |
| R8-S8 | `orchestration/case.py:374-386`、`orchestration/appeal.py:180-215` | `clue_ids` 用 `subject_type:subject_ref` 拼，**同一主体多条线索会重复**（探针：`['prescription:RX1', 'prescription:RX3', 'prescription:RX1', ...]`）；证据包的 `evidence` 字典按 `subject_ref` 建索引 → 同主体多条时**后一条覆盖前一条**，『规则条款』层可能显示的不是被申诉的那条 → 与 FR-APPEAL-01"锚定到具体线索"有偏差 | 给每条线索一个稳定 `clue_uid`（如 `subject_ref + 序号` 或内容哈希），`clue_ids` 与 `evidence_refs` 都用它索引；`submit_appeal` 按 uid 精确定位 |
| R8-S9 | `cli.py:216-227,419-430` | CLI 有 `sign` 却没有 `register-signer` / `reopen-case` / `acknowledge-degradation` 命令 → 探针确认命令行签核**永远失败**（登记表为空 → 「未登记资格（不得代签）」），新加的三方治理入口在 CLI 上不可达 | 补齐三个子命令（或一个 `signer` 组），并在 `sign` 的错误里提示"先用 register-signer 登记资格"；R7-B4 提过的"权限模型未接入前不得用于生产"应同时出现在 CLI 帮助与 README |
| R8-S10 | `orchestration/signoff.py:525-565` | `case_status` 只返回当前 `round` 的签核，历史轮次不在同一视图（探针：reopen 后 `signoffs=0`）→ FR-GATE-04"按任意时点重建签核轨迹"只能靠翻 `audit_trail` 拼 | `case_status` 增加 `rounds: [{round, signoffs, status_at_close}]`，或提供 `case_status(..., round=None)` 返回全轮次 |
| R8-S11 | `drugs/ddi.py:177-197` | `SEVERITY_RANK.get(rule.severity, 0)` 把不在受控枚举里的历史脏值当**最轻**（探针：`"极高危（旧库脏值）"` → rank 0，线索照出且分组按最轻算），导入期有白名单但直接写库/迁移来的数据没有 | 未知分级 → 判未判定 + 治理待办（"分级不可识别，请归一到受控枚举"），不要参与"取最严重侧"的比较 |
| R8-S12 | `开发进度.md:551`（及 178/211/284/355/385/454/478 各历史增量表） | 冒烟已改成脚本打印用例数，但**文档里的表格仍在手抄**：`:551` 写 `test_rules.py` 15 条、实测 14 条；历史增量表也未标注"截至该增量时"的口径（`test_cost_scope.py` 文档 7 / 实测 14，`test_signoff.py` 文档 10 / 实测 21） | 把冒烟打印的清单直接落进文档对应位置，或给历史表加"(截至增量 1.N)"的时间限定，避免被当作当前值 |

## 四、待确认（可能是设计取舍）

| 编号 | 文件:行 | 你的疑问 | 两种可能改法 |
| --- | --- | --- | --- |
| R8-Q1 | `orchestration/signoff.py:590-596` | `can_archive` 现在无条件要求 cost+drug 都有签核（这是对 R7-B1②的正确修复），但**纯费用件**（无处方）就必须要药师签一张没有任何用药判定内容的单子：探针 `gate_requirements=['cost','cross']`、签完 cost 后 `pending` 却列出了 drug/cross 三项，`archivable=False` 理由是"双岗签核未齐备：drug"（任务书 C19）。R7 建议 ② 的"数据声明该侧无判定项"出口没有实现 | ① 加显式声明（`case_record.gate_waivers`，由受理时按案件内容生成、人工确认），被豁免侧不计入归档条件；② 保持强制双岗（宁多签不漏签），但把 `pending` 与归档条件统一到同一份推导，别让待办清单显示"无待办"而归档被拦 |
| R8-Q2 | `rules/pipeline.py:99-129,278-282` | DSL 只有条件合取（AND），没有 OR、没有嵌套，也没有 PRD S5 点名的**容差**（L1170）。真实两库条款里"满足 A 或 B 即命中"占比不低（任务书 A2）。现在表达不出来时会怎样？——`formalize` 只认"变量;算子;取值域"三列，OR 语义一般会被写成两个条件 → **静默按 AND 发布**（比判"不可判定"更危险，与第 4 轮 R4-B3③ 同一个错误形态） | ① DSL 增加 `logic` 字段（取值 `and` 或 `or`）与嵌套组，且当条款文本出现"或/任一"而写成的条件数 >1 时，要求标注 logic，否则判不可判定；② 保持 AND-only，但在 S4/S8 加一条语义检查：条款含"或/任一"而 DSL 是多条件合取 → 必审（与 `cost/scope.py` 的 `_AND_MARKERS` 同一套词表，别两处各写一份） |
| R8-Q3 | `rules/pipeline.py:206-214`；PRD L1168 | 跨类规则的处置：实现是"跨类 → boundary → **一律不得发布**"，而 PRD S3 写的是"跨类必须**人工裁决归属**"（即裁完之后可以归到单侧发布）。现在没有任何改写 `classification` 的人工动作（`confirm()` 不动 classification） | ① 增加 `adjudicate(candidate, to_classification, actor, note)`：人工裁决后可归入单侧并解除 boundary（留痕 + 审计事件）；② 维持"跨类必须拆分"，但在文档与 P7 页面写清"本期不提供跨类裁决"，并把 PRD L1168 的差异登记到已知偏离清单 |
| R8-Q4 | `rules/pipeline.py:496-523` | 地方/国家冲突判定只认 `local.priority < national.priority`（任务书 A7）。同优先级或地方优先级更低时**不报冲突**，但按属地优先应取地方；加上 `production_rules` 的字典覆盖（R8-B6②），同码同优先级的情况既不进冲突清单也可能被静默替换 | ① 同优先级 + 同 rule_code/同 rule_family → 报"优先级并列，属地效力需人工声明"；② 属地优先应作为**默认生效选择**并在 detail 里显式写明"已按属地优先取地方规则"，而不是靠发布顺序 |
| R8-Q5 | `rules/report.py:76-105` | 驳回率阈值取 0.3、`min_samples=3`（PRD 未给数值，L481 只写"超阈值"）。另外口径是"按签核记录里出现过的规则计数"——签核默认取线索全集，所以**驳回一次就等于该规则被驳回**，与 FR-APPEAL 的"申诉驳回"不是同一件事 | ① 阈值来源显式化（写入 `codes.py` 或配置 + 文档说明是院内初值）；② 明确区分"签核驳回率"与"申诉改判率"，PRD L1642 的申诉率 ≤8%/>12% 复盘线也应有一个统计出口 |
| R8-Q6 | `evaluation/shadow.py:37-47` | 影子运行会 `run_case` 第二次跑同一案件，命中一律以 `shadow=True` 落 `rule_hit`。PRD 未规定命中是否落库（摘录已确认），但"影子 vs 非影子"目前只有布尔位区分，`hit_distribution` 混算两种（`report.py:47-56` 里 `hits` 含 shadow） | ① 分布统计默认排除 `shadow=True`（或分成两组并列输出）；② 影子运行改为写 `shadow_run` 批次表 + 明细带 `run_id`，重跑可覆盖而不是累加（与 R8-B4② 一并解决） |

## 五、第 7 轮 7 个阻断项复核结论

| 原编号 | 是否已解决 | 证据（file.py:行） | 残留问题 |
| --- | --- | --- | --- |
| R7-B1 归档门形同虚设 | **已解决** | `signoff.py:566-637` 四道闸（① cost+drug 两岗都有记录、② 有 cross 冲突须两岗各签一次、③ 带 `degradation_flags` 须 `degradation_ack`、④ handoff `evidence_refs` 四要素齐备）；`acknowledge_degradation:639-659`；探针：双岗签完仍因 cross 未裁决 `archivable=False` | 纯费用件须让药师签空判定的问题（R8-Q1） |
| R7-B2 签核无状态守卫 | **已解决** | `signoff.py:80-87`（`_SIGN_FORBIDDEN_STATES` 含 REJECTED/APPEALED/APPEAL_PACKET/G2_PENDING/ARCHIVING/ARCHIVED）、`:318-327`（命中即拒 + 写 `human.gate.denied`） | `reopen_case` 自己却没有状态校验（R8-B8）——守卫与放行不对称 |
| R7-B3 驳回→重提路径不成立 | **已解决** | `models/case.py`（`round` 列）、`signoff.py:173-188`（已有签核记录拒绝直接重开）、`:230-256`（`reopen_case` 开新轮、清 `degradation_ack`）、唯一键含轮次 | 历史轮次不在 `case_status` 同一视图（R8-S10，FR-GATE-04）；ARCHIVED 可重开（R8-B8） |
| R7-B4 HB-9 代签 / 资格 | **已解决** | `signoff.py:127-159`（`SignerRegistry` + `register_signer`）、`:355-371`（`principal` 注入或查登记表，角色不符即拒）、`:380-396`（**同一自然人不得签两岗**，cross 除外）；探针：未登记资格签核被拒、张三签第二岗被拒 | CLI 没有登记入口 → 命令行签核不可用（R8-S9）；登记表本身任意调用者可写，文档已注明"权限模型接入后可退役"，但 CLI 帮助/README 未见同等警示 |
| R7-B5 用药侧线索无法申诉 | **已解决** | `appeal.py:180-215`（`_catalog_entries` + 按主体类型分支构造『编码』层）、`:319-370`（层齐备判定按 `subject_type`）；探针：`drug_pair:` 线索组包不再缺『编码』层（只缺『人工签核轨迹』，因未签核——正确） | 『编码』层对 `drug_pair` 给的是**全部处方列表**而不是该药对两侧（探针确认），任务书 C23 的疑问成立；同主体多线索的定位歧义（R8-S8） |
| R7-B6 快照与 HB-10 空转 | **已解决** | `appeal.py:141-152`（`clues_json` 写入线索/原始记录/目录条目，`signoffs_json` 固化当点签核轨迹）、`models/appeal.py`（`snapshot_id`）、`:339-348`（组包一律读快照，快照缺失/依据不可用 → `APPEAL_REPLAY_UNAVAILABLE`）；探针：删掉 NRDL-2025 条目后组包 → `hard_block=HB-10`、六层全缺（读快照不受删表影响，同时可用性检查真的触发了） | 时序面：快照是在**申诉时点**用当时的库建的（`_catalog_entries` 查当前条目），若案件受理后目录条目已被改写，固化的是新版内容 → 建议按 `record.catalog_version` + `service_date` 过滤取条目，并在快照里记 `captured_at` 与版本一致性校验（任务书 C24） |
| R7-B7 DDI 跨库忽略更严重分级 | **已解决** | `drugs/ddi.py:177-197`（`SEVERITY_RANK` + `_most_severe`）、`:355-371`（先按 tie 判未判定，再取"最严重"那条）；未登记库默认优先级仍为 100，但已并入"同优先级 tie → 未判定"的保守路径 | 未知 severity 的**历史脏值**被当最轻（R8-S11）；`SEVERITY_PROFILE` 映射仍是代码常量（R7-Q5 未回） |
| R7-S5 / S6 / S7 / S10 / S11 | S5 ✓（`open_case:195-206` 落 `service_date`、`version_triple` 直接取版本键）；S6 ✓（`case.py` 剂量改 Decimal 同口径才比、对侧缺项文案对调）；S7 ✓（`label_version` 取说明书版本）；S10 ✓（`migrate_s2.py` 结构不一致报告 + 剂型仅在唯一时回填 + `test_migrate.py` 5 条）；S11 ✓（`conftest.py` autouse 隔离）；另外 S1-S4（申诉线索校验、复议角色、`pending_actions`/`notification_sink`、`covers` 子集）都已落地 | 见左 | S9（规则号注册表）建了表但校验方向缺一半（R8-S7）；S12 测试裸串本轮仍在续（R8-S3） |

## 六、FR 覆盖对照表（PRD 第 6 章 42 条：P0 34 / P1 8）

与第 7 轮报告对照，**本轮新增/推进**的行标 ▲。状态：已实现 / 部分 / 未实现。

| FR 编号 | 状态 | 实现位置 | 说明 |
| --- | --- | --- | --- |
| FR-CAT-01 | 已实现 | `catalog/importer.py`、`models/catalog.py`、`cost/price.py:129-134` | — |
| FR-CAT-02 | 已实现 | `catalog/query.py`、`test_catalog_query.py` | 确定性查询、无向量 |
| FR-CAT-03 | 部分 | `coding/importer.py`、`models/code_mapping.py` | ICD-9-CM3 无种子/用例 |
| FR-CAT-04 | 部分 | `catalog/version.py:222-241` | 按体系取版 ✓；**新增/变更/停用清单仍无写入路径**（`catalog_diff` 空表；1.13 的 `diff_catalog_versions` 只算不落该表） |
| FR-CAT-05 | 已实现 | `catalog/version.py:60-71`、`signoff.py:200-206` | 本轮统一了 version_triple 取法（R7-S5） |
| FR-CAT-06 | 已实现 | `catalog/query.py:179-201` | — |
| FR-CAT-07 | 未实现 | `models/catalog.py:124-136`（表在） | 协议期内外支付状态判定仍无代码 |
| FR-CAT-08 | 未实现 | — | 映射维护界面/流程无 |
| FR-COST-01 | 已实现 | `cost/gate.py:108-232` | 五项对照齐 |
| FR-COST-02 | 已实现 | `elements.py`、`cost/scope.py` | — |
| FR-COST-03 | 已实现 | `cost/price.py` | — |
| FR-COST-04 | 已实现 | `codes.py:12-25` | 五类 + 受控扩展 |
| FR-COST-05 | 已实现 | `cost/gate.py:229-241` | — |
| FR-COST-06 | **未实现** | —（grep 全仓无"不构成/线索依据"文案） | P0。结果 JSON / handoff / 签核界面都没有"本结果为线索，不构成拒付认定"的声明字段 |
| FR-COST-07 | 部分 | `catalog/version.py:285-296` | 属地优先 ✓；冲突提示仍缺（1.13 的 `detect_local_conflicts` 只覆盖规则层，且条件过窄：R8-Q4） |
| FR-COST-08 | 部分 | `models/code_mapping.py`（`old_service_code`） | 新旧项目映射未进闸门一 |
| FR-DRUG-01 | 部分 | `drugs/review.py`、`drugs/ddi.py` | 三线齐；**疗程（duration）仍无字段无判定** |
| FR-DRUG-02 | 已实现 | `drugs/review.py:391-560` | 字段级出处（表.字段 + 说明书版本） |
| FR-DRUG-03 | 部分 | `elements.py:65-85`、`drugs/review.py:516-574` | 只做病例侧祖先展开；双向匹配另一半仍缺（R6-Q4 未回） |
| FR-DRUG-04 | 部分 | `drugs/review.py:492-514` | 黑框提示 ✓；**院内高警示药品清单**仍无 |
| FR-DRUG-05 | 部分 | `models/ddi.py:31-45`、`drugs/ddi.py:177-197` | 分级受控 + 管理策略 ✓；"哪档要处置"仍是代码常量 |
| FR-DRUG-06 | 已实现 | `drugs/review.py:548-574` | 候选线索降级 |
| FR-DRUG-07 | 未实现 | — | 药事会制度/专科路径/集采目录未建模 |
| FR-DRUG-08 | 已实现 | `drugs/review.py:663-680` | `check_matrix` 五线（含 interaction） |
| FR-RULE-01 ▲ | 已实现 | `rules/importer.py`（S1/S2 批次与候选导入、异常报告）、`rules/pipeline.py:256-275`（S3-S6）、`rules/__init__.py` | 解析七要素齐、异常不静默；`needs_human` 清单产出。**注意 S5/S7 的形式化与样例缺陷（R8-B5）** |
| FR-RULE-02 ▲ | 部分 | `pipeline.py:373-414`（confirm/reject，保留批次号、条款文本、转换人） | **PRD S8 要求药师+医保办+规则维护岗三方全量必审（L1173/L1197），现在只有单字段 `confirmed_by`**（R8-B6①）；跨类裁决无出口（R8-Q3） |
| FR-RULE-03 ▲ | 部分 | `rules/impact.py:47-146`（目录版本差异 + 影响面） | 差异比对 ✓；**"受影响规则"维度在真实数据上恒为空**（R8-B7）；只覆盖目录线，编码/价格/分组差异未做 |
| FR-RULE-04 ▲ | 已实现 | `pipeline.py:417-475`（release / rollback / active_releases，灰度按 family/dept/global） | 灰度 + 回滚 + 留痕齐；同码发布覆盖是缺陷（R8-B6②） |
| FR-RULE-05 ▲ | 部分 | `models/rule.py:89-91`（namespace/region_code/priority）、`pipeline.py:496-523` | 命名空间 `LOCAL-{统筹区}-{年份}-{序号}` 与冲突留痕有实现，但**判定条件过窄 + 同码静默覆盖**（R8-Q4、R8-B6②） |
| FR-RULE-06 ▲ | 部分 | `rules/report.py:47-105`（命中分布、驳回率误报清单、样本量不足单列） | 机制齐（阈值 0.3、min_samples=3，PRD 未给数值）；**但输入数据不可信**：命中号与发布号两套、`rule_hit` 重复累积（R8-B4） |
| FR-APPEAL-01 | 已实现 | `appeal.py:107-163`（clue_id 校验、强制理由与期望处置、六层按主体分支） | 上轮的结构阻断已修；同主体多线索定位仍会串（R8-S8） |
| FR-APPEAL-02 | 已实现 | `appeal.py:141-152`、`models/appeal.py`（`snapshot_id`） | 快照固化 + 组包只读快照；时序面建议按版本取条目（第五节 R7-B6 残留） |
| FR-APPEAL-03 | 部分 | `appeal.py:180-370` | 六层按主体分支 ✓；『编码』层对药对给全量处方、『目录条目』层内容仍偏薄（无剂型规格/限价），R8-S8 的定位歧义影响『规则条款』层 |
| FR-APPEAL-04 | 部分 | `appeal.py:72-77,420-500` | 四类结论与状态映射 ✓；"修正规则走 FR-RULE-02"现在**有地方接了**（`decide_appeal` 的 `rule_fix_published=false` + 1.13 候选流水线），但仍无自动登记为候选的动作 |
| FR-APPEAL-05 | 未实现 | — | 申诉结果回流规则迭代看板仍无（`suspected_false_positives` 是第一个数据源，缺 join） |
| FR-GATE-01 | 已实现 | `signoff.py:329-396` | 分侧角色 + 资格登记 + 同一人不得签两岗 |
| FR-GATE-02 | 部分 | `signoff.py:230-256,482-523`（`pending_actions` + `notification_sink`） | 挂起与待办机制齐；实际通知投递与超时检测（DG-9）仍无 |
| FR-GATE-03 | 已实现 | `signoff.py:398-412`、`covers` 子集 | 六要素 + 可选依据子集（R7-Q2 的两个选项都给了） |
| FR-GATE-04 | 部分 | `signoff.py:691-700`（`audit_trail`）、轮次 | 事件流齐；历史轮次不在同一视图（R8-S10） |
| FR-GATE-05 | 部分 | `signoff.py:661-689`（escalate 不放行）、`pending_actions_json` | 超时检测（DG-9）与归档失败处理仍无（归档动作本身仍未执行，见下） |
| FR-GATE-06 | 已实现 | `signoff.py:598-637`（④证据四要素校验 + 六要素 + 双岗 + 冲突 + 降级确认） | 本轮闭合 |
| FR-GATE-07 | 已实现（结构上） | 全本地 SQLite、无外发 | — |

**汇总**：已实现 15 / 部分 14 / 未实现 13（42 条）。**仍未闭合的 P0**：`FR-COST-06`（线索口径声明）、`FR-CAT-04` 的差异清单落库、`FR-CAT-07/08`、`FR-DRUG-07`、`FR-APPEAL-05`，以及**案件状态机的 `ARCHIVING/ARCHIVED` 仍无任何写入路径**（归档动作没实现，`can_archive` 只是判定——PRD 8.5 的终态因此还是空的，也正是 R8-B8 能随便 reopen 的原因）。

## 七、验证与复现命令

```bash
cd "D:/桌面/AIagent_project/医疗项目/.worktrees/评审"

# 全量：ruff + pytest(270) + 冒烟 + 各测试文件用例数
PYTHON="C:/Users/DELL/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe" \
  bash scripts/verify.sh

.venv/Scripts/python.exe -X utf8 -m pytest medgate/tests/test_rules.py medgate/tests/test_evaluation.py
.venv/Scripts/python.exe -X utf8 -m pytest medgate/tests/test_review_round7_fixes.py medgate/tests/test_migrate.py
.venv/Scripts/python.exe -X utf8 scripts/migrate_s2.py      # 默认只报告

# 取证探针（R8-B1~B8 与各建议项实测输出；脚本在仓库外，未入库）
.venv/Scripts/python.exe -X utf8 \
  "C:/Users/DELL/AppData/Local/Temp/medgate_r8_probe/probe8.py"
.venv/Scripts/python.exe -X utf8 \
  "C:/Users/DELL/AppData/Local/Temp/medgate_r8_probe/probe8b.py"
```

探针关键输出（原样摘录）：

```
B1  cross_domain_probe(worktree根) → 5 个目标文件全部不存在 → violations=[] passed=True
    cross_domain_probe(构造的含越权 import 目录) → violations=['DrugLabel','CatalogEntry'] passed=False
B2  E1：classification_accuracy=0.6667 missed=3 false_positive=2 coverage_mismatch=1
    hard_metrics={0,0,0} → passed=True verdict=通过
B3  金标：synth 用 match_elements/load_index 反推期望与诊断名（与 scope.py 同一函数）
    分层 = {L1:1, L2:6, L3:5, L4:2} 共 14 条
B4  同一案件两次影子：rule_hit 6 → 12；unsupported_clues = 全部命中（两套号）；
    双岗全集签核后 false_negative 恒空
B5  not_in 样例：正例求值 False、反例求值 True
    gt/gte：正例 1.35 / 反例 -0.65，两种算子跑同一对样例结果一致
    formalize("line.price;line.unit","gt;eq","0.35;粒;盒") → eq 拿到 "粒;盒"
    generate_samples 全仓无调用点
B6  production_rules 同 rule_code 两条发布 → 只剩一条，候选元数据取 .first()（namespace=CN）
B7  impact_analysis：diff.changed=3 而 affected_rules=[]；departments 计入全部案件
B8  ARCHIVED 件 reopen_case → ok=True round=2 status=G1_PENDING
R7  双岗签完有 cross 未裁决 → archivable=False（守卫生效）
    未登记资格签核 → ok=False；case_status 只列当前轮次（reopen 后 signoffs=0）
    纯费用件：pending 列出 drug/cross，但 gate_requirements 只有 cost/cross
    删 NRDL-2025 条目后组包 → hard_block=HB-10、六层全缺（读快照 ✓）
    severity 脏值 → SEVERITY_RANK.get=0（最轻），线索照出
```

## 八、做得好的地方

- **第 7 轮七条全部修在根上，而且修法是"补结构"不是"加判断"**：归档从单条件变成四道闸（`signoff.py:566-637`）、轮次进了模型与唯一键、签核资格做成可注入 `Principal` + 可登记表（两条路都给）、`case_status` 的 `pending` 与归档条件同源、申诉快照三个字段真的写了值、`_most_severe` 取保守侧。`case.py` 的 `pending_actions` + `notification_sink` 也把"提醒没有出口"这句落成了接口。
- **`rules/` 的分层是本项目迄今最干净的一次**：S1—S10 每步一个函数、`needs_human` 把"必须人工"显式化、`classify_and_bind` 一次跑完 S3—S6、`rule_code_registry` 单独成模块并按启用区间解析（R7-S9 的正解）。而且它守住了本项目最贵的一条纪律：**DSL 解析不出来就返回 None（不可判定），不猜**（`pipeline.py:180-199`）。
- **`report.py` 的误报清单写了"样本量不足也单独列出"**（`:84-93`），避免"没进清单"被读成"驳回率低"——这正是前几轮反复强调的"未判定不能当通过"，在统计口径上的正确推广。
- **`impact.py` 把版本差异的四个维度（新增/调出/变更/不变）算清楚了**，虽然受影响规则的匹配方式有致命缺陷（R8-B7），但方向与数据结构是对的，修的是匹配而不是骨架。
- **评测层的分层思路与 PRD 12.6.1 的四层完全对得上**，`denominator_note` 也写明了"分母含被拒、被降级、被过滤"——口径意识是对的，缺的是阈值与独立金标（R8-B2/B3）。
- **冒烟把双岗签核与申诉回环做成了端到端断言**（含"单岗不得归档、跨闸冲突未裁决不得归档"），这是第一次把放行条件放进 CI 可见的位置；配合 `test_migrate.py` 5 条，迁移脚本也不再是裸奔代码。

