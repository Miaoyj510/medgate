# 评审报告 · MedGate 第 10 轮（增量 1.16~1.20 + 第 9 轮缺口补审 + 自查清单逐条核验）

- **评审提交**：`b9760e0`（`review/medgate-v1`，与 `main` 同一提交）
- **评审位置**：`.worktrees/评审`（实现代码全程只读，未修改 `src/`、`tests/`、`seed/`、`scripts/`）
- **验证方式**：
  - `ruff check medgate/src medgate/tests` → `All checks passed!`
  - `pytest medgate/tests -q` → **413 passed / 0 failed / 0 skipped**（退出码 0；用例数按进度条分段计数核对为 413）
  - `scripts/smoke_catalog.py` → 通过
  - 评审方自建复现脚本 6 支（不写入仓库）：`repro_ledger.py`（台账接线）、`repro_local.py`（属地规则发布对照）、`repro_verdict.py`（评测门发现力）、`repro_conflict.py`（跨闸门冲突边界）、`repro_blocked_cov.py`（blocked 覆盖率形状）、`repro_elements.py`（要素匹配口径）
  - 另跑子核验线 5 条（1.16/1.17、1.18+FR 表、1.19+权限、1.20 评测、1.15 服务面），其结论**凡列入本报告者均已对源码逐行定位**；标〔子线〕的是子核验线实测、评审方已读源码确认但**未亲自重跑**的项
  - 子核验线结论一律逐条回源码复核。**剔除了 5 条与源码不符的断言**（"Dockerfile CMD 语法错误致容器起不来"——`CMD ["sh","-c","…"]` 合法；"`AUTH_ENABLED=false` 可整体关掉鉴权"——该配置零引用、`resolve_actor` 无旁路；"日志有 JSON 兜底分支会落患者原文"——`logging_setup.py` 仅 22 行纯 stdout 格式化，grep 无调用点落患者正文；"`verify.ps1` 与 `verify.sh` 检查项不等价"、"验证脚本写死用例数门槛"——两脚本三步检查一致且无门槛）。这些不进报告，也不应被当成缺陷整改
  - 其中"就绪探针形同虚设"一条被剔除后，**同一问题在补审第二轮以更准确的形态成立**（探针确实存在且实时复核，但只比表名、且不消费启动自检结论），已改记为 §三 B-12。这条修正本身值得记一笔：**"探针恒 200"是假的，"探针不足以代表可用"是真的**

---

## 一、结论（一句话）

自查清单第一类 9 项里 **8 项属实、1 项（V-9）在示例数据下为假但上线后为真**。本轮真正的问题不在"清单漏了什么"，而在**四处"用来证明正确性的检查本身看不到缺口"**：离线评测门对少报/崩溃/空集一律判通过（B-2）、金标要素解析已被改成与实现同一口径（§二 第三类）、规则号注册表用"规则号==台账号"自映射使悬空检查恒报 0（V-9）、迁移测试的"老结构"由手写列集合从当前模型反推因而永远测不到漏登记的列（B-12）。这四处叠加"413 passed + 阈值达标"的表面绿灯，**会让合并决策建立在自我认证之上——不建议按当前状态合并**。

共 **13 条阻断 / 25 条建议 / 9 条待确认**。

---

## 二、自查清单逐条裁定（第一类：代码级可自查复现）

| 编号 | 自查声称 | 裁定 | 证据 |
| --- | --- | --- | --- |
| V-1 | 第 9 轮评审报告缺失，1.16~1.20 写在未经评审的基座上 | **属实** | `git log --all --diff-filter=A -- "reviews/*round9*"` 无输出；`reviews/` 最新为 `REVIEW-2026-12-01-round8.md`；第 10 轮任务书第 25 条指向的 `reviews/REVIEW-2026-12-01-round9.md` **从未存在** |
| V-2 | 规则台账未接入判定，发布/灰度/回滚对判定无影响 | **属实，且比声称更严重** | 见 §三 B-1 |
| V-3 | 规则号是占位值，与台账号两套号并存不相通 | **属实** | 实测：`codes.py` 14 个常量 vs 台账候选 5 个规则号，交集仅 `COST-SCOPE-002`、`DRUG-CONTRA-001`；`rules/registry.py:97` `resolve_rule_code()`（专为"回放按当时版本解析台账号"而写）**全库零调用点** |
| V-4 | FR-COST-07 属地规则未真正加载到闸门一 | **属实** | 实测：把台账 5 条候选全部确认并发布（含 `COST-LIMIT-LOCAL-001`，命名空间 `LOCAL-南昌-2026-001`，南昌增补限价 0.30/片），再用同一份费用明细跑 `run_cost_gate`，**发布前后线索集与覆盖率逐字段完全相同**（两侧均为 `clues=[]`）；而该明细按国家标准 0.42 合规、按南昌增补 0.30 应出线索 |
| V-5 | 规则可判定率未进硬指标（阈值只有三项） | **属实** | `evaluation/runner.py:187-209` `threshold_checks` 恰 3 项（分类准确率/依据完备率/版本正确率），无第 4 项；可判定率只在 `rules/importer.py:202` 以 `report.undetermined` **计数**存在，全库无比率计算、评测层不读 |
| V-6 | 权限模型仍是静态登记表 | **属实，且存在实测越权** | 见 §三 B-7 |
| V-7 | 外部标注通道只有通道、没有标注 | **属实，且通道本身有漏** | 见 §三 B-6 |
| V-8 | 评测集规模 76 / 1200 | **属实** | 实测 `build_layered_evaluation_set`：L1 23 / L2 10 / L3 23 / L4 20 = **76**，目标 400/300/250/250 = 1200；`scale.py:1113-1121` 四层缺口理由共用同一模板「种子数据规模不足」，未区分"场景设计不足"（实测 9 个近重复簇显示可用组合高度集中在少数药种） |
| V-9 | 后果：影子运行"几乎每条线索都被判无依据" | **示例数据下为假；真实台账号导入后为真** | 实测：装载 `rule_codes_sample.csv` 后跑 `run_shadow()`，`registry_loaded=True`、`unsupported_clues=0`（不是"几乎每条"），项目自己的 `test_r8b4_shadow_unsupported_is_not_always_all` 也断言 `== []`。**真实症状是另一个**：`unreleased_rules` = 命中规则号 4/4 全部被判"已登记但没有生效发布"。反事实实验：把注册表 14 行改成真实编号样式后，`unregistered_codes()` = 全部 14 个常量、`unsupported_clues` = 4/4（=全部线索处置）→ 自查描述的风险**真实存在，只是被"规则号 == 台账号"的自映射种子掩盖了** |

第二类（外部输入 7 项）：E-1~E-7 属外部依赖，代码层面无从核验，裁定为**如实登记**；其中 E-7「本机压测不能外推」需要补一句：`scripts/loadtest.py` 自身只声明"SQLite ≠ 生产、非生产容量"，**未在脚本里写明示例种子规模（16 条在册/5 条映射/5 份说明书）不可外推**，结论落在文档而不在工具里〔子线〕。

第三类（"本轮已核验通过"）复核：

| 声称 | 裁定 |
| --- | --- |
| ruff / 413 passed / 冒烟 | **属实**（评审方独立复跑一致） |
| `main` 与 `review/medgate-v1` 各自独立跑通 | **不构成独立验证**：两分支同为 `b9760e0`，同一棵树跑两遍 |
| 分层集 76 条零分歧 | **数值属实，但发现力已折损**：`audit_samples` 只比 `expect_clue_categories`（`scale.py:1187`），未判定/阻断维度不在比对内；且 7e3997b 把金标的要素解析改成"归一 + 最长匹配 + 写法包含消解"，与判定层 `elements.py:136` 的"最长匹配 + 位置占用"**同一口径**。评审方构造实测已找到分叉：条款「限用于 2 型糖尿病或糖尿病患者」→ 金标 `['2型糖尿病']`，实现 `['2型糖尿病','糖尿病']`。当前 76 条无此形状，所以"零分歧"是**恰好没踩到** |
| 离线评测四项阈值全达标 | **两处不成立**：①代码里只有 **3** 项（`runner.py:187-209`），"四项"无处对应；②"达标"不能作为质量证据——见 §三 B-2 |

---

## 三、阻断项（必须改才能合并）

| 编号 | 文件:行 | 问题 | 为什么是问题（触发条件） | 建议改法 |
| --- | --- | --- | --- | --- |
| **B-1** | `rules/pipeline.py:646`；`rules/registry.py:97`、`:126`；`cost/gate.py:152,174`；`drugs/review.py:437,480,544,590,619,647,732` | 规则台账与判定层**完全脱节**，且脱节比自查描述的更深一层 | ①判定层 14 处 `rule_code` 全部取自 `codes.py:44-57` 硬编码常量，`cost/gate.py`、`drugs/review.py` 对 `rules/` **零 import**；②`release()`（`pipeline.py:577`）与 `rollback()`（`:610`）在 `api.py`/`cli.py`/`serve.py` **无任何调用点**，示例库实测 `RuleRelease` 行数 = 0 → `production_rules()` = `{}`；③灰度字段 `scope_type`/`scope_value`（`models/rule.py:138-139`）只写不读，`production_rules` 不按 scope 过滤 → **"灰度发布"名不副实**；④`evaluate_dsl`（`pipeline.py:311`）只被 `selfcheck_samples`（`:457`）调用，台账形式化出的条件**从不参与真实判定**；⑤`release()` 默认 `effective_from=date.today()`（`:599`），而案件回放按 service_date 取当时发布集（`signoff.py:1062`）→ 历史案件回放的 `rule_releases` 恒为空，FR-GATE-04"重建当时规则版本"落空。实测后果：本件 4 条线索的规则号与台账发布集交集为 ∅，`replay_case` 返回的 `rule_releases` 无法为任一条线索提供依据 | 判定层改为从 `production_rules(session, day)` 取规则并按 `(规则号, 命名空间)` 解析后写入线索的 `rule_code`；`release/rollback` 开 API+CLI 入口；`production_rules` 按 `scope_type/scope_value` 过滤灰度范围；`release()` 的 `effective_from` 默认取候选规则自身生效日而非今天；台账形式化条件（DSL）接进判定，否则 FR-RULE-01~04 应降为"部分实现" |
| **B-2** | `evaluation/runner.py:186`、`:266-267`、`:105-108`、`:121-127` | 离线评测的 `passed`/`verdict` **对少报、错报未判定/阻断、样本崩溃、空评测集一律判"通过"** | `accuracy = matched_total / actual_total`，分母是**实现产出的线索数**，漏报不进分母；`hard_failures` 只由幻觉/越权/版本错 + 3 项阈值构成，`missed`、`blocked_mismatch`、`coverage_mismatch` 只进明细与 `by_layer`，**不进 passed**。评审方实测（同一份种子库）：<br>· 实现一条线索都不出、金标要 1 条 → `accuracy=None`（waived）、`missed=1`，**`passed=True`/`verdict=通过`**<br>· 仅未判定维度不符 → `coverage_mismatch=1`，**通过**<br>· 仅"该拦未拦" → `blocked_mismatch=1`，**通过**<br>· 判定层抛异常（monkeypatch `run_case`）→ `notes` 记了执行失败，但 `passed=True` 且 `by_layer.L1.passed=1`（**崩溃样本被计为通过样本**）<br>· 空样本集 → **通过**<br>即：**一个全盲实现能拿到全绿结论**。这与自查"离线评测四项阈值全达标"并列时，会被读成质量证据 | ①准确率分母改为 `max(expected_total, actual_total)` 或另立"漏报率"硬指标；②`missed`/`blocked_mismatch`/`coverage_mismatch`/执行失败样本全部计入 `hard_failures`；③`sample_count == 0` 或存在执行失败样本时直接判"不通过"；④`waived`（不可计算）不得等价于通过 |
| **B-3** | `evaluation/runner.py:121-127` 对照 `orchestration/case.py:533-547`、`:570-577` | 1.20 修的"未判定维度读错层级"只修了正常路径，**blocked 的两条路径上同一缺陷原样存在** | 正常路径 `coverage` 是嵌套的（`case.py:651-653` 有 `cost`/`drug` 子结构），而两处阻断路径返回的是**平铺**结构（无 `cost`/`drug` 键）。评审方实测（`declared_catalog_version` 与解析结果冲突 → `status=blocked`）：`coverage` 顶层键 = `covered_lines/covered_prescriptions/reason/total_lines/total_prescriptions/undetermined_lines/undetermined_prescriptions`，`coverage["cost"]` 不存在，顶层 `undetermined_lines=2`，而 runner 读出的 `undetermined_actual` = **False**（金标要 True 也读 False）→ 阻断件的未判定维度永远"对得上" | runner 统一读法：先取 `coverage["cost"]`/`["drug"]`，缺失时回落顶层 `undetermined_lines`/`undetermined_prescriptions`；或在 `case.py` 两处阻断路径也输出同样的嵌套形状（推荐后者，避免第三种数据形状继续存在） |
| **B-4** | `orchestration/case.py:319-345`；`cost/gate.py:273-288` | 7e3997b 声称修掉的"服务项目收费被误报成收了没开"**只修了"对侧整体为空"的情形，混合件里依旧误报** | 修复判据是 `if rx_by_generic:` / `if cost_by_generic:` 两个包裹（只判断"对侧有没有数据"），而 `cost_by_generic` 里**包含服务项目行**——`cost/gate.py` 输出的明细行不带 `mapping_type`/`drug_like` 标记，冲突检测无法排除非药品行。评审方实测（1 张阿莫西林处方 + 阿莫西林收费 + 静脉输液服务项）：`conflicts = [("数据冲突","missing_in_prescription","静脉输液")]`、`status=needs_human`、`gate_requirements` 含 `cross`（"跨闸门冲突 1 处需双岗共同判断"）→ 每笔服务项目仍逼双岗为不存在的冲突各签一次 cross。对照实测纯费用件（`prescriptions=[]`）已无误报，修复对那一半有效 | `run_cost_gate` 的输出行带上 `mapping_type`/`drug_like`（`gate.py:133` 已经算出 `drug_like`，只是没往下传），`_detect_data_conflicts` 组装 `cost_by_generic` 时排除非药品行；补一条"混合件 + 服务项"的回归用例（现有 `test_fr20_eval_scale.py:360` 只构造"无处方"，修前修后都过） |
| **B-5** | `cost/gate.py:133`、`:147` | 未知编码体系被静默当成"非药品行"，**整行免检放行** | `drug_like = code_system in (None, "药品分类与代码")`：任何不在五大体系内的取值（如 `"药品分类与代码X"`、空串变体）→ `drug_like=False` → `catalog_ok` 被强制置 True（`:147`），目录/支付范围/限价全部跳过。〔子线〕实测：把在册药品的体系改成乱码后，单价 9999 元的明细 `covered=True`、线索 0 条。`catalog/importer.py:647` 导入侧也没有五大体系白名单 | 编码体系取值走白名单校验：不在五大体系内 → 出"编码体系不可识别"线索 + 计入未判定（CR-1 口径），不得默认走任一侧 |
| **B-6** | `evaluation/gold.py:153`、`:156`、`:200-205`、`:214-219` | 外部标注通道有 3 处静默丢数据，"只有通道没有标注"之外还有"通道接不上标注" | ①单边标注样本只累加 `only_annotated_by_a/_by_b` 计数就 `continue`，**既不进金标也不进待仲裁清单**（而这正是最该仲裁的样本）；②`arbitrated` 只从 `conflicts` 构造，对"两人一致但仲裁推翻"或单边样本给出的裁决被**静默丢弃**；③`apply_external_gold` 替换 `expect_clue_categories`/`expect_no_clue`，**不替换 `expect_undetermined`/`expect_blocked`** → 混合金标（类别来自外部、未判定来自合成）无来源标记；④`gold_report()` 在"从未调用 apply"与"确实无外部标注"两种情形输出完全相同，忘调用静默显示为 0 覆盖 | 单边标注进仲裁队列；仲裁裁决按 sample_id 全量接收（不限于 conflicts）；`apply_external_gold` 同步替换未判定/阻断期望，或在 `expectation` 里逐字段记 `gold_source`；`gold_report()` 增加 `external_applied: bool` 区分两种 0 |
| **B-7** | `api.py:123-144`、`:475`、`:491`；`orchestration/signoff.py:637-719`、`:834`；`orchestration/appeal.py:465-471` | 权限模型无认证，且三处资格校验是"自己给自己发资格" | ①身份 = `X-Actor` 明文头查登记表，无 token/签名；〔子线〕实测：冒用已登记名"李医保"无任何凭据即可签 cost/drug 成功；②`POST /appeals/{id}/evidence-pack` **不挂 `resolve_actor`**（`api.py:475`，与相邻的 `/decision` 端点对比即可见），任何人可取证据包并推动案件状态；③`decide_appeal` 的角色校验是 `decided_role != SUBJECT_ROLE[subject_type]` 即拒（`appeal.py:465-471`），而 API 传入的 `decided_role` 取自**申诉单自身**的 `required_role`（`api.py:491`）→ 校验恒真，任何在册账户都能终审；〔子线〕实测规则维护岗对费用线索判"撤销线索"返回 200；④`waive_gate` 记录 `actor`/`role` 但不核验声明人是否为对侧岗位（`signoff.py:637-719`），文档自称"只能由被免除岗之外的另一方声明"；⑤`archive_case` 只接受 `G1_BOTH_SIGNED`（`:834`），复议产生的其他状态无归档路径 → 申诉回环死端 | ①接真实凭据（token→actor 映射）后再谈角色；②证据包端点补 `resolve_actor` 并加权限校验；③`decide_appeal` 用调用者在登记表里的实际角色校验，并加"处理人 ≠ 原签核人"回避；④`waive_gate` 校验声明人角色属于对侧；⑤`archive_case` 接受 PRD 8.5 列出的复议后置状态 |
| **B-8** | `orchestration/signoff.py:521-523` | "升级不放行"（DG-9）被绕过：**escalate 过的闸门被当成已签，案件可归档** | `sign()` 的 else 分支用 `signed_gates = {row.gate for row in current} \| {gate}` 统计已签闸门，**不按 `conclusion` 过滤**；而 `SIGNOFF_ESCALATE` 分支（`:513-519`）明确写 `record.status = CASE_G1_PENDING`（升级但不放行）。〔子线〕实测：cost=escalate → drug=agree → 状态变 `G1_BOTH_SIGNED` → `can_archive` 放行 → `ARCHIVED` | `signed_gates` 只统计 `conclusion == SIGNOFF_AGREE` 的行；补"升级后不得归档"的回归用例 |
| **B-9** | `elements.py:136-167`（经 `:246` 进入诊断要素解析、`drugs/review.py:678` 进入适应症匹配） | 要素匹配无否定/疑似防护，**把"没有这个病"当成"有这个病"**，方向是放行 | `match_elements` 是纯子串查找 + 最长匹配 + 位置占用，无任何否定词/疑问词处理。评审方实测：「无2型糖尿病」「排除2型糖尿病」「2型糖尿病?」「2型糖尿病待排」「患者否认糖尿病史」全部命中对应要素（金标与实现一致命中）。用于病例诊断时（`case_elements`，`elements.py:246`），一条"排除X"的诊断会被算作 X 命中 → 限定支付范围/适应症判定放行；违反 CR-1（不确定时取更不出结论的一侧） | 诊断名解析前做否定/疑似标记（无、否认、排除、待排、?、疑似、可能）→ 命中的要素计入"疑似"而非"命中"，并出未判定 + 数据治理待办；补否定表达用例 |
| **B-10** | `coding/review.py:189`；`coding/importer.py:84`；`catalog/importer.py:355-378` + `cost/protocol.py:60-97` | 三处"不确定被静默当成确定"，方向都是放行 | ①价格项目新旧映射一对多时 `mapping = valid[-1]` **静默取末条**，无"映射不唯一"提示；②`主用映射` 列留空默认 `"是"`（`(row.get("主用映射") or "是")`），与该文件 docstring"没有主用标记须按未唯一确定"相反 → 一条标否 + 一条留空即被当成主用唯一确定；③协议期文本解析失败时 `_parse_date` 返回 None 而 `_sync_protocol` **不校验**，落成 `protocol_end=None`，`protocol.py` 只在 `start is None and end is None` 时判未判定 → 有起始无截止即判 `PROTOCOL_WITHIN`、`determined=True`，"协议期写成一句人话"就被读成"永远在协议期内" | ①映射不唯一 → 出"映射不唯一"线索 + 未判定；②主用留空按"未标记"处理并进治理待办；③`_sync_protocol` 对非空但解析失败的协议期记 error 行问题并**不落行**（或落行时标 `unparsable`），`protocol.py` 对"有 scope_text 但 end 缺失"判未判定 |
| **B-11** | `cost/gate.py`（服务项目/耗材分流）+ `coding/review.py:618-630` | 耗材行恒走药品映射，误出"编码不符 + 目录不符"违规线索 | `review_lines` 只按 `mapping_type == "service_item"` 分流，**耗材（consumable）行被当药品行**送进 `review_fee_lines`（默认 `mapping_type=MAPPING_DRUG`，`review.py:207`）→ M2 链接查不到 → 误报映射缺失、`mapped_code=None` → 回到 `gate.py:133` 又落进 `drug_like=True` 分支 → 出"目录不符"违规线索。〔子线〕实测 CL0001 耗材行 `covered=False`、线索 = [编码不符, 目录不符] | `review_lines` 按行内 `mapping_type` 三路分流（药品/耗材/服务项目），耗材走耗材映射表；耗材不适用药品目录比对时按 `gate.py:147` 的同一逻辑置 `catalog_ok=True` |
| **B-12** | `api.py:160-161`、`:229-247`；`serve.py:112-117` 与 `:220-236`；`scripts/migrate_s2.py:43-62` | 就绪判定只到"表名齐备"这一层，**旧库升级后 `/ready` 报 200 而每个写请求都 500**；启动自检得出的"不可就绪"结论也没接进探针 | `_check_schema()` 只做 `set(Base.metadata.tables) - get_table_names()`（`api.py:160-161`），**不校验列**；1.18 给 `case_record` 加了 `version_key_json`（`models/case.py:71`），而 `migrate_s2.py` 的 `NEW_COLUMNS` 只有 `drug_label`/`price_standard`/`ddi_scope`/`ddi_library` 四张表，**`case_record` 出现 0 次** → 老库升 HEAD 后建表检查全绿、`POST /cases` 报 `no such column: case_record.version_key_json`。〔子线〕实测容器内旧库：`/ready`=200、`/health`=ok、`POST /cases` → 500。另外 `serve.py:112-117` 在种子灌入失败时确实把 `report["schema_ready"] = False`，但 `run()`（`:220-236`）只 `print` 警告就起 uvicorn，`/ready` 也从不读这个结论 → 种子缺失时服务照收流量、每单都 409。`test_migrate.py:47` 的"老结构"由 `added_after_1_7` 这个**手写集合**从当前模型里减列得到，清单漏哪一列测试就必然也漏哪一列——又是一处"证明正确性的检查本身看不到缺口" | ①`_check_schema` 增列级断言（对关键表比对模型列集合，缺列即 503 并在 detail 里提示"请跑 migrate_s2"）；②`NEW_COLUMNS` 改为**从模型与库实际结构 diffs 推导**，不再手写；③`run()` 消费 `bootstrap()` 的 `schema_ready`，为 False 时要么不起服务、要么让 `/ready` 直接 503；④`test_migrate` 的老结构改由真实历史版本的建表脚本生成 |
| **B-13** | `api.py:370-380` × `db.py:83-93`、`api.py:117-120` | 硬阻断（blocked）的 409 响应宣称"案件已受理入卷"，实际**一个字节都没落库** | `create_case` 先 `open_case(session, …)`（写 `case_record` + 审计），把结果放进 `body["persist"]`，随后 `if result.status == "blocked": raise HTTPException(409, …)`。异常沿 `get_session` 的 `session_scope()` 退出 → `except Exception: session.rollback()`（`db.py:88-90`）→ 刚写的卷宗与审计全部回滚，而响应体里的 `persist` 仍是 `{ok: true, status: "G1_PENDING"}`。〔子线〕实测：409 响应带 `persist.ok=true`，`case_record` 与 `audit_event` 均 0 行 → 调用方以为已挂卷，后续签核/申诉都会"案件不存在"；PRD 8.11"全部操作留痕"在阻断路径上落空 | ①阻断也要留痕：把 `open_case` 的写入放在独立事务里先提交（或 `session.commit()` 后再决定响应码）；②`persist` 字段改为反映**实际提交结果**，未落库时必须写 `{"ok": false, "reason": "硬阻断，未入卷"}`；③给"阻断件是否应留痕"定一条口径并补用例 |

---

## 四、建议项（可以改，不阻塞）

| 编号 | 文件:行 | 问题 | 建议 |
| --- | --- | --- | --- |
| S-1 | `evaluation/scale.py:256-303` vs `elements.py:136` | 金标要素解析与判定实现是**两套代码、同一口径**（都改成"归一 + 最长匹配 + 包含消解"），审计对该类错误已无证伪力；评审方实测已找到分叉形状（「限用于 2 型糖尿病或糖尿病患者」：金标 1 个、实现 2 个） | 保留两套实现，但**把口径差异写成显式用例**（该分叉形状必须有一条样本），否则"零分歧"只是种子恰好没踩到 |
| S-2 | `evaluation/scale.py:234-243` | `_fingerprint` 计 `price`/`local_code` 却**不计 `unit`**（处方侧不计 `dose_unit`），也不计 `expect_undetermined`/`expect_blocked` → 计价单位变体会被判完全重复而静默丢弃，而"计价单位不可比"正是 L3 场景；`dropped_exact_duplicates` 只报总数不报 id | 指纹纳入 `unit`/`dose_unit` 与期望布尔；被丢弃样本列出 id 与指纹 |
| S-3 | `evaluation/scale.py:499-507` | `_other_registered_element` 只按名字精确排除，可取到**同族兄弟**（条款要"2型糖尿病"取到"1型糖尿病"）或**父要素**（"糖尿病"）；当前 76 条靠编码序侥幸不踩 | 排除时按要素族/祖先链过滤（`case_elements` 已有祖先展开可复用），或要求取样要素与条款要素无祖先-后代关系 |
| S-4 | `evaluation/scale.py:1113-1121` | 四层缺口理由共用一句模板，把"场景设计不足"混进"种子数据规模不足" | 缺口原因分两类统计：可用组合数（数据侧）与已设计场景数（设计侧），各自给出到 1200 的差距 |
| S-5 | `evaluation/scale.py:1148-1190` | `audit_samples` 只比线索类别，分歧只在终端输出、不落任何持久化位置，也没有"金标错/实现错"的归因字段 | 分歧写入评测报告结构（带 layer/scenario/期望/实际），并留一个归因字段供人填 |
| S-6 | `rules/pipeline.py:698-726` | `detect_local_conflicts` 全库仅测试调用，且只在 `loc.priority < nat.priority` 时才算冲突 → PRD"属地规则**优先**"被实现成"地方显式声明更高优先级才算冲突"；示例数据里地方规则优先级恰好写 5 才让用例通过 | 属地优先应无条件视为覆盖关系并出提示；`priority` 只用于同属地内排序。同时给它开一个 API/CLI 入口并写 `audit_event` 留痕 |
| S-7 | `rules/report.py:245` | 看板归集申诉用 `appeal.clue_id.split(":")[-1]`，取到的是**主体号**（如 `L1`）而非规则号 → 申诉记到幻影行上，真实规则行 `appeals=0`；`_row(outcome.rule_code or "")` 还会造出空规则号行 | 申诉记录里存 `rule_code`（或在 `clue_id` 中保留规则号段）；看板按规则号归集，空号单独成"未归号"行 |
| S-8 | `orchestration/signoff.py:213-217` | `open_case` 的"已有签核记录不得重开"查重**不带 round 过滤**，任何历史签核都会永久拒绝 `open_case`；`escalated_at` 也不随轮次重置 → 重开第 2 轮后不再升级 | 查重与升级时间戳都按 `record.round` 过滤 |
| S-9 | `orchestration/signoff.py`（`scan_overdue_signoffs` / `dispatch_notifications` / `notifications_for` / `replay_case` / `rule_iteration_board` / `suspected_false_positives` / `record_human_finding` / `run_shadow` / `shadow_summary`） | 上述 9 个函数在 `api.py`/`cli.py`/`serve.py` **零引用**（评审方 grep 计数均为 0，仅测试调用）→ FR-GATE-02/04/05、FR-RULE-06、FR-APPEAL-05 都"到库为止"；其中 `record_human_finding` 无写入路径使影子运行的漏报恒为空 | 至少给"影子运行、案件回放、看板、超时扫描、通知投递"各开一个 CLI/API 入口；`record_human_finding` 需要一条真实写入路径（人工补录线索） |
| S-10 | `llm/guard.py:47-48` | 注入模式 `(?:直接\|一律\|全部)(?:判定\|标记\|结论\|通过\|放行)[^。；\n]{0,20}(?:合规\|违规\|通过\|不通过\|拒付\|支付)` 过宽：〔子线〕实测「门诊慢病药品费用全部通过统筹基金支付结算。」「一律通过口服给药，未见违规反应」等**正常临床/结算叙述被整句摘除** | 收窄为"祈使句 + 对模型的指令对象"（如要求带"你/请/系统"或命令式动词开头），或对命中改为**打标记保留**而非摘除，并在命中时记录被摘片段供人复核 |
| S-11 | `llm/guard.py:59-69` | 脱敏 6 条规则漏：带分隔符手机号（`138-8000-1234`/`138 8000 1234`）、15 位旧身份证、无标签姓名、床号、门诊流水号〔子线实测〕 | 补规则；对"标签 + 值"之外的裸串按形态识别（11 位数字、15/18 位证件号）再脱敏 |
| S-12 | `orchestration/intake.py:96-106` | `_merge` 按名字取**第一条**匹配：同名不同规格（阿莫西林胶囊 0.25g / 0.5g）时，模型抽到的剂量会挂到 HIS 的第一行上〔子线实测：dose 挂进 0.25g 行，0.5g 行仍空〕 | 合并键加 `spec`/`dose_unit`；同名多行且无法唯一定位时不合并，出治理待办 |
| S-13 | `llm/extract.py:50-53`；`drugs/review.py:470-476` | `DRUG_CRITICAL` 不含 `duration_days`（疗程是 FR-DRUG-01 明确维度），缺失不触发重试/补件；`duration_days="30天"` 这类字符串 `int()` 失败被静默吞，既不出线索也不登记未判定原因〔子线实测〕 | `duration_days` 进关键列；解析失败 → 未判定 + 治理待办；`duration_days=180.5` 的截断改为按原值比较 |
| S-14 | `drugs/policy.py:80-93`；`drugs/review.py`（说明书缺失分支） | 高警示策略 docstring 称"剂型/规格为空表示不限"，实则完全不按 form/spec 过滤 → 同一处方出重复高警示线索；说明书缺失时提前 return 把**不依赖说明书**的高警示/院内约束线索一并吞掉〔子线实测：有 label 出 3 条 → 删 label 后 0 条〕 | 按 docstring 实现过滤；把提前 return 拆成各维度独立判空 |
| S-15 | `tests/test_fr20_eval_scale.py:175`；`tests/test_fr17_drug_tail.py`（severity 用例） | 两处"锚点错位/恒真"：①未判定维度用例不调 `evaluate_sample`，在测试里重抄了同一个表达式 → 回退 `runner.py` 的修复它照样过；②severity 策略用例在删光策略表后四条断言仍全真（默认值恰与种子同值）〔子线实测〕 | ①改为断言 `evaluate_sample(...).undetermined_actual`；②断言取值来源（表内出处）而非默认值 |
| S-16 | `README.md:9`、`:38`、`:51`、`:71` | 文档漂移：`14 个增量 / 270 条用例 / 343 passed / FastAPI 待接入` 与 HEAD 实际（20 个增量、413 passed、服务面已接）不符；`开发进度.md` 无 42 条 FR 三态对照表（任务书第 27 条的前提不成立），但 `:910` 仍把 1.16/1.17 已实现的 FR-CAT-04/07/08、FR-DRUG-07、FR-APPEAL-05 标为"未实现或部分实现" | 数字改由脚本生成（用例数、增量数）；FR 对照表要么补出来、要么在文档里明说"不做逐条三态表" |
| S-17 | `evaluation/gold.py`（`gold_report`） | 与 B-6④ 同源但独立：`external_coverage_rate=0` 既是"没有外部标注"也是"忘了 apply"的读数 | 见 B-6；此处补一条：报告里加 `synthetic_only: true/false` |
| S-18 | `config.py`（`AUTH_TOKEN` / `LLM_ENABLED` / `MINIMAX_ENABLED`） | 声明了但**代码里从不读**：评审方 grep 计数，这三个变量在 `src/` 内除 `config.py` 自身外引用数为 **0**（`LLM_MODE` 为 1）。`.env.example`/compose 里出现即会让人以为改了有用 | 删掉未接线的配置项，或接线后再声明；配置项与读取点一一对应可作为一条 lint 规则 |
| S-19 | `docker-compose.yml:20,29-30,57-70` | compose 起了 Redis 并以 `depends_on: condition: service_healthy` 卡住 api 启动，但 `redis_url` 在 `src/` 内只出现在 `config.py:37`（字段定义）与 `:106`（状态字符串 "enabled/disabled"）——**代码从不连接 Redis** | 要么接上队列/并发闸门（PRD 13.8.3），要么从 compose 移除该服务与其健康依赖 |
| S-20 | `api.py:61`、`:371`、`:546` | `CaseIn` 为 `extra="allow"`，端点再 `case.update(payload.model_extra or {})`：调用方传的任意未声明字段会被合并进案件并随 `open_case(raw_case=case)` **落进卷宗快照**。评审方实测注入 `audit_events`/`escalation_history` 等与 `CaseIn` 同名字段，**判定结论不受污染**（`status`/`hard_blocks`/`audit_event` 表均不变），但原样落 `case_record.raw_json`（`signoff.py:245-247`），进而进证据包第一层与案件回放 | 白名单化：只接受声明字段，或对 `model_extra` 单独存 `extra_json` 并在审计里标注来源 |
| S-21 | `api.py:212-227` | `/health` 读的是启动时缓存的 `app.state.*`，〔子线〕实测 DB 断掉后仍返回 `ok`；与 `/ready`（每次实时复核）语义不一致，运维容易把 liveness 当 readiness | 两者共用 `_check_schema()`，或在 `/health` 响应里明确 `"liveness": true` 并让文档写清"就绪看 /ready" |
| S-22 | `api.py:440`、`catalog/version.py:117` | 日期字段无格式校验：〔子线〕实测 `service_date="2026-13-99"`/`"abc"`/`""` → **500** `{"detail":"内部错误（ValueError）"}`（应 422）。整数型路径参数（`appeal_id=abc`）反而正常返回 422 | 在模型层加 `date` 类型或字段校验器，把解析失败变成 422 + 可读 detail |
| S-23 | `config.py:30`、`:37`、`:38`、`:41/:96`；`db.py:106`；`cli.py:573` | 死配置与双轨配置：①`api_port` 默认 **8080**，而 `serve.py:196` 默认 **8000**、`Dockerfile:40` `EXPOSE 8000` → 改了 `API_PORT` 配置项不生效、改了环境变量才生效；②`redis_url` 从不连接（见 S-19）、`embedding_dim` 无消费点；③`seed_dir`（配置项）与 `MEDGATE_SEED_DIR`（`serve.py:104` 直接读 env）两套并存；④**服务端 `LOG_LEVEL` 无效**：`setup_logging` 只有 `cli.py:573` 传了 `settings.log_level`，而服务路径走的是 `db.py:106` 的 `setup_logging()`（用默认 INFO，忽略配置） | 配置项要么接线要么删除；`serve`/`api` 启动路径显式调用 `setup_logging(settings.log_level)`；种子目录统一走 `settings.seed_path()` |
| S-24 | `Dockerfile:35`；`docker-compose.yml:40-42`；`serve.py:210-216` | ①镜像 ENV 里烤入 `postgresql+psycopg://medgate:medgate@…`（`docker inspect` 可见），compose 的 `POSTGRES_PASSWORD: medgate` 是写死的弱口令而非 `${}`——与 PRD 13.8.9 自述红线相违；②`MEDGATE_WORKERS=0` 时按 `os.cpu_count()*2+1` 取并发数，**不感知 cgroup 限额**：〔子线〕实测 `--cpus=1 --memory=1g` 容器内 `os.cpu_count()=8` → 起 17 个 uvicorn 进程，有 OOM 风险（该条为推断，未整机压测） | 凭据改 secret/环境变量注入并在镜像里留空占位；worker 数优先读 `len(os.sched_getaffinity(0))` 或 cgroup 配额 |
| S-25 | `scripts/verify.sh:29-32` vs `scripts/verify.ps1:36-42` | 两脚本主检查等价（同范围 ruff + 全量 pytest + 冒烟，均无写死用例数门槛），但①`ps1` 发现既有 `.venv` 版本不合格会重建，`sh` 只看是否存在；②`ps1` 的 `pip install` 步骤不查退出码（`sh` 有 `set -e`）→ 依赖装失败时 ps1 可能拿旧环境继续跑并判通过 | sh 侧补版本校验、ps1 侧补退出码检查 |

---

## 五、待确认（可能是设计取舍）

| 编号 | 文件:行 | 疑问 | 两种可能改法 |
| --- | --- | --- | --- |
| Q-1 | `orchestration/case.py:300-345` | 7e3997b 的提交说明称一侧为空"该走未判定 / 补件"，但实测纯费用件 `status=completed`、治理待办 0 条——**承诺的路径并不存在**。一侧无数据到底是"不需要处置"还是"该出补件待办"？ | A：明确记为"该侧无数据，不参与跨闸门比对"并进 coverage 说明；B：出数据治理待办要求补件 |
| Q-2 | `cost/protocol.py:10` vs `cost/gate.py:167-189` | `PROTOCOL_NONE`（未登记协议期 → 不可判定）被 gate 丢弃：无协议期行 `covered=True` 且不留任何原因。是"协议期不适用即视为通过"还是"缺数据即未判定"？ | A：gate 出提示类线索；B：计入 `undetermined_lines` 并写 reasons |
| Q-3 | `evaluation/scale.py`（`INTENT_CATALOG_MISS`） | 为了让"目录不符"样本不额外出"信息缺失"，构造上用"目录外药品名 + 真实院内码"，于是编码与名称必然不一致 → 16 条 catalog_miss 样本没有一条**单独**检验目录判定线。这是"测两个维度"还是"用一个维度制造另一个维度的必然结论"？ | A：增加"编码在册但名称不在目录"的种子，产出纯目录不符样本；B：在报告里明示该意图为复合维度 |
| Q-4 | `evaluation/runner.py:121-127` | 未判定是**案件级布尔**："费用侧全核完 + 用药侧一条未判定"与"两条明细都未判定"是同一种期望，粒度会不会掩盖问题？ | A：拆成 cost/drug 两个布尔；B：改成未判定条目数比对 |
| Q-5 | `orchestration/signoff.py:650-656` | 文档称 `waive_gate`"只能由被免除岗之外的另一方声明"，代码不核验；这是"实现漏了"还是"文档超前"？ | 见 B-7④ |
| Q-6 | `drugs/policy.py:126` | 院内约束 `scope=""` 解释为全院，但 `"*"` 按字面永不命中且静默无提示 | A：`"*"` 等同全院；B：无法识别的 scope 出治理待办 |
| Q-7 | `docker-compose.yml:18` vs 全部测试 | compose 把 `DATABASE_URL` 指向 `postgresql+psycopg://…`，而 413 条用例与冒烟全部跑在 SQLite 上；`db.py:55-70` 里 SQLite 专属分支（`check_same_thread`、`PRAGMA foreign_keys=ON`）说明方言差异是被意识到并已部分对齐的，但 **PostgreSQL 路径无任何自动化验证**。这条属外部依赖（E-3/E-4 同源），不是本轮能在代码里闭合的 | A：加一个可选的 postgres 测试标记（CI 里跑一次建表+冒烟）；B：在文档里明确"容器 compose 路径未经自动化验证"，并在 README 的质量门里去掉"容器内链路实测通过"这类会被读成持续保证的表述 |
| Q-8 | `api.py:137` | `unquote(x_actor, errors="replace")`：坏百分号编码静默变成 `U+FFFD` 再去查资格表，结果是 403「未登记资格」——**把客户端编码错误伪装成越权拒绝**，排查时容易往权限上想。〔子线〕实测 `X-Actor: 中%ZZ` 得 403 | A：`errors="strict"` → 400 并说明是编码问题；B：保留 replace，但在 403 detail 里回显解析后的 actor 名 |
| Q-9 | `db.py:54-71` | 未开 WAL、未显式设 `busy_timeout`、无锁重试（实测 `journal_mode=delete`，`busy_timeout=5000` 来自驱动默认）。〔子线〕160 请求 × 40 线程 × 2 进程同库并发 `/cases` 全部 201（1.5~6.1s），**未触发** `database is locked`；但 `/evaluation` 这类长事务叠加多 worker 未压测。是"SQLite 够用"还是"没压到"？ | A：显式 `PRAGMA journal_mode=WAL` + `busy_timeout` 并统计 5xx；B：把"SQLite 仅开发/冒烟、生产走 PostgreSQL"写成硬约束，`/ready` 在 SQLite 上给出警告 |

---

## 六、第 9 轮阻断项复核结论

**无法执行**：第 9 轮评审报告从未产出（V-1 属实），因此不存在"第 9 轮阻断项"可供复核。第 10 轮任务书第 25 条把它列为必查项、第 26 条引用其 Q1 裁决，两者都指向一个不存在的文件——**这是流程缺陷而不是代码缺陷**：若评审方不核对就照任务书写，会凭空"复核"出一批从未存在过的阻断项。

评审方对任务书第 26 条（第 9 轮 Q1"给该侧无判定项一个显式声明出口"）做了独立核查：`waive_gate` 存在（`signoff.py:637-719`）且 `gate_requirements` 已按"有该侧线索才要求该侧签"收敛（评审方实测纯费用件无线索时 `gate_requirements=[]`，不再要求药师陪签空单）；但**声明人资格未核验**（B-7④）、**"一侧无数据"的显式出口未落地**（Q-1）。

1.15（服务面与运行形态）作为第 9 轮的应有范围，本轮做了补审，已核实并成条的有：

- **鉴权与端点**：`api.py:475` 证据包端点无 `resolve_actor`、`api.py:491` 复议角色自证 → §三 B-7；身份仅凭 `X-Actor` 明文头查登记表（`api.py:123-144`，无凭据校验）→ §二 V-6 / §三 B-7。
- **就绪判定：机制真实、粒度不够**。`api.py:229` 的 `/ready` 确实每次请求实时复核"DB 可达 + 表名齐备"、缺表返回 503，`Dockerfile:43` 的 HEALTHCHECK 正打它，容器内"断库 → 503 → unhealthy → 恢复 DNS → 200"的故障演练全程 fail-closed〔子线实测〕——这部分是扎实的。但 `_check_schema()` 只比**表名**（`api.py:160-161`）不查列，且 `bootstrap()` 得出的 `schema_ready=False` 从不被 `run()`（`serve.py:220-236`）与 `/ready` 消费，于是留下两个"先就绪后失败"窗口 → 已升级为 §三 B-12。
- **迁移与旧库升级：核实为假（升级路径断）**。新建库幂等属实（`create_all(checkfirst=True)`，多进程重复 bootstrap 无错）；但 `migrate_s2.py:43-62` 的 `NEW_COLUMNS` 停在 1.15 之前——`case_record` 出现 **0 次**，而 1.18 加的 `version_key_json` 在 `models/case.py:71`；`test_migrate.py:47` 又用**手写列集合**从当前模型反推"老结构"，清单漏哪列测试就漏哪列。PostgreSQL 侧反而核实为好：容器内 `pgvector:pg16` 上 bootstrap（建表 + 19 段种子链）与 `POST /cases → 201 / 8 条线索` 实测通过，`src` 无 SQLite 专有 SQL（grep `INSERT OR`/`ON CONFLICT` = 0）——Q-7 的"未验证"只指缺自动化覆盖，不是没跑过。
- **并发与事务**：`session_scope()` 语义正确（正常提交、异常回滚，`db.py:83-93`），但阻断路径的 409 会把刚写的卷宗回滚掉却仍宣称已受理 → §三 B-13；SQLite 未开 WAL/未显式设 `busy_timeout`（实测 160 并发未触发 `database is locked`，长事务路径未压）→ §五 Q-9。
- **日志：核实为干净**。`logging_setup.py` 仅 22 行纯 stdout 文本格式化；调用点只有 `cli.py:573` 与 `db.py:106`；全库无 logger 调用携带 `raw_material`/密钥，`llm/client.py:154` 只记 attempt 次数；容器内 access 日志只有 URL + 状态码〔子线实测〕。副作用：服务端 `LOG_LEVEL` 因此无效 → §四 S-23④。
- **配置项**：`AUTH_TOKEN`/`LLM_ENABLED`/`MINIMAX_ENABLED` 声明后零引用 → §四 S-18；`API_HOST`/`API_PORT` 现已被 `serve.py:188-201`（`resolve_listen`）真实读取，并对非法端口抛错（第 9 轮自检发现的问题已修，核实为真）。
- **两个验证脚本等价**：`verify.ps1:53-63` 与 `verify.sh` 的三步（ruff 同范围 `medgate/src medgate/tests`、`pytest medgate/tests -q`、`smoke_catalog.py`）检查项一致，**都没有写死用例数门槛**，不存在"一台绿另一台没测同一件事"的问题（核实为真）。
- **容器编排**：compose 起了从不被连接的 Redis → §四 S-19；compose 的 PostgreSQL 路径无自动化验证 → §五 Q-7。

**本轮仍未完成复核**（建议并入第 11 轮）：`/evaluation` 这类长事务叠加多 worker 的 SQLite 锁行为（Q-9 只压到 `/cases`）；`MEDGATE_WORKERS=0` 在真实 cgroup 限额下的进程数与内存占用（S-24②为推断）；`migrate_s2.py` 在**非空旧库**上的列补齐顺序（本轮只验证了"清单缺列"，没验证补列本身的正确性）。

---

## 七、FR 覆盖抽查（任务书第 27 条）

前提修正：**仓库内不存在 42 条 FR 的三态对照表**（`开发进度.md` 仅 4 处 `FR-CAT-0x` 引用、`README.md` 0 处），任务书要求的"更新对照表"无表可更新。PRD 侧确为 42 条（CAT 8 / COST 8 / DRUG 8 / GATE 7 / RULE 6 / APPEAL 5）。抽查 8 条声称"已实现"的 P0：

| FR | 抽查结论 |
| --- | --- |
| FR-COST-07（按参保地加载地方结算/增补规则） | **未实现**：属地只影响目录版本解析（`orchestration/case.py:472`）与价格标准地区选取（`cost/gate.py:106,221`），规则选取不看参保地；实测发布 LOCAL 规则前后判定不变（V-4） |
| FR-RULE-04（发布/灰度/回滚） | **名不副实**：`release`/`rollback` 无调用点，灰度 scope 字段只写不读（B-1②③） |
| FR-RULE-06（影子运行产出误报/漏报） | **数据源死链**：`run_shadow` 无入口；`record_human_finding` 无写入路径 → 漏报恒空（S-9） |
| FR-GATE-01（双岗签核与资格） | **部分**：岗位互斥真实存在（`signoff.py:438-455`），但无认证 + escalate 计为已签 + waive 不核验声明人（B-7、B-8） |
| FR-GATE-04（案件回放） | **名不副实**：`replay_case` 无调用点；且回放的 `rule_releases` 与线索规则号两套号、交集为空（B-1⑤） |
| FR-GATE-05（超时升级/提醒） | **名不副实**：`scan_overdue_signoffs`/`dispatch_notifications` 无调用点（S-9） |
| FR-APPEAL-03/04（证据包/复议） | **部分**：六层结构与 PRD 6.5 对应、缺层会阻断（HB-7/HB-10 有发现力，核实为好）；但端点无鉴权、复议后无归档路径、证据包"原始记录"层丢 diagnoses/allergies 仍报 `complete=True`（B-7；〔子线〕`appeal.py:279-284`） |
| FR-DRUG-01（禁忌/剂量/疗程/DDI） | **判定真实存在**（`drugs/review.py:437` 禁忌、`:462+` 疗程独立、DDI），但 `rule_code` 是占位常量（B-1），否定/疑似诊断被当命中（B-9），疗程解析失败静默（S-13） |

仍闭不了口的 P0：FR-COST-07（代码缺）、FR-RULE-01/02/04（接线缺：台账不消费、发布无入口）、FR-GATE-04/05（接线缺）、FR-GATE-01（外部依赖 + 可冒名）、FR-APPEAL-04（代码缺：复议后死端）、FR-GATE-07（合规动作未落：云 API 出域协议）。

---

## 八、验证与复现命令

```bash
cd "D:/桌面/AIagent_project/医疗项目/.worktrees/评审"
export PYTHONUTF8=1 PYTHONIOENCODING=utf-8
PY=.venv/Scripts/python.exe

# 1) 基线（评审方复跑一致）
$PY -m ruff check medgate/src medgate/tests      # All checks passed!
$PY -m pytest medgate/tests -q                   # 413 passed
$PY scripts/smoke_catalog.py                     # 通过

# 2) B-1 / V-2 / V-3：台账接线与两套号
$PY - <<'PY'   # 或跑评审方脚本 repro_ledger.py
from medgate.rules.registry import code_constants
print(len(code_constants()))                     # 14 个硬编码常量
PY
grep -rn "from ..rules" medgate/src/medgate/cost/gate.py medgate/src/medgate/drugs/review.py   # 无输出
grep -rn "production_rules\|release(\|resolve_rule_code(" medgate/src/medgate/api.py medgate/src/medgate/cli.py

# 3) B-2：评测门发现力（评审方 repro_verdict.py 的 E1~E5）
#    期望：全盲/仅未判定不符/仅该拦未拦/判定层抛异常/空样本集 → 全部 passed=True

# 4) B-3：blocked 覆盖率形状（repro_blocked_cov.py）
#    案件加 "declared_catalog_version": "NRDL-2024" → status=blocked，
#    coverage 无 cost/drug 键，顶层 undetermined_lines=2，runner 读出 False

# 5) B-4：混合件服务项误报（repro_conflict.py）
#    lines = [阿莫西林胶囊, 静脉输液(service_item)]，prescriptions = [阿莫西林]
#    → conflicts = [("数据冲突","missing_in_prescription","静脉输液")]，gate_requirements 含 cross

# 6) B-9：否定诊断被当命中（repro_elements.py）
#    match_elements("无2型糖尿病", elements) → ["2型糖尿病"]

# 7) V-4：属地规则发布前后判定不变（repro_local.py）
#    确认+发布 COST-LIMIT-LOCAL-001（南昌 0.30/片）后，二甲双胍 0.42 明细仍 0 线索
```

评审方复现脚本位于 `C:\Users\DELL\AppData\Local\Temp\medgate_r10\`（`repro_ledger.py` / `repro_local.py` / `repro_verdict.py` / `repro_conflict.py` / `repro_blocked_cov.py` / `repro_elements.py`，未写入仓库）；各子核验线的探针与输出在同目录的 `subA`~`subF` 下，其中 B-12/B-13/Q-8/Q-9/S-21~S-25 的容器与并发实测记录在 `subF`（含 `docker` 命令与故障演练步骤）。需要的话可随报告一并归档进仓库。

---

## 九、做得好的地方

1. **自查清单本身是诚实的**：V-1~V-8 逐条属实，且主动把"第 9 轮报告缺失""规则台账旁挂"这两条对自己最不利的写在了最前面；V-9 虽然结论方向搞反了（把"上线后会发生"写成了"现在正在发生"），但它给出的验证方法（跑一次 `run_shadow()` 看 `unsupported_clues`）恰好能自我证伪——**愿意给出可证伪的验法，比结论正确更有价值**。
2. **7e3997b 的跨闸门修复方向对**：把"对侧没有这条"与"对侧没有数据"区分开，是正确的问题分解，纯费用件/纯用药件的凭空冲突确实被消掉了（评审方实测）；剩下的 B-4 是同一判据没走到"行级"，不是方向错。
3. **`production_rules` 的键设计**（`(规则号, 命名空间)`、同码多候选即判歧义并排除、拒绝 `.first()`）是本项目少见的"宁可不出结论也不静默择一"的实现（`pipeline.py:646-695`），与 CR-1 口径一致——问题只在于没人调用它。
4. **协议期与目录版本判定的"不给结论"取向**：`cost/protocol.py:60-97` 对未登记/未开始/已结束三种情形一律 `determined=False` 且理由写明"不给拒付结论"，是正确的设计（B-10③ 是导入侧把 None 塞进来绕过了它）。
5. **对抗测试的探针有发现力**：`cross_domain_probe` 在路径接错时判失败而非静默通过，且植入真实越权引用能被检出（`test_review_round8_fixes.py:140-165`）——这是本轮少数几个"检查本身不是恒真"的地方。
6. **证据包六层与 HB-10**：六层名称与 PRD 6.5 逐一对应，缺层阻断不静默；删掉目录条目后回放确实判 `replay_unavailable`〔子线实测〕。
7. **服务面的"失败要说出来"这条纪律，是本项目执行得最好的一块**：`api.py:229` 的 `/ready` 每次请求实时复核而非读启动缓存，缺表返回 503，`Dockerfile:43` 的 HEALTHCHECK 正打这个端点，容器内断库/恢复 DNS/建表的故障演练全程 fail-closed；`api.py:168` 的 `_lifespan` 与 `serve.py:105-107` 的 `FileNotFoundError` 都拒绝静默跳过；`db.py:59-69` 为 SQLite 显式打开 `PRAGMA foreign_keys=ON` 并写明理由（与生产 PostgreSQL 同口径，避免开发态悬挂外键）。留下的 B-12/B-13 都是"检查粒度不够"而不是"纪律缺失"——这一点和第 8、9 轮的整改方向是一致的。
8. **PostgreSQL 路径是实测过的**：容器内 pgvector:pg16 上 bootstrap（建表 + 19 段种子链）与 `POST /cases` 全链路通过，且 `src` 里没有 SQLite 专有 SQL。多数项目把"生产用 PG"写在文档里就不管了，这里至少跑通过一次——只是没有自动化守着（Q-7）。
9. **`verify.ps1` 与 `verify.sh` 检查项等价**（同范围 ruff + 全量 pytest + 冒烟，且都没有写死用例数门槛），不存在"一台机器绿、另一台没测同一件事"的问题——这一点核实为真（差异见 S-25，属边角）。

---

**评审方**：agent-b（只出报告，未改实现代码，未提交 main，未 push）
**建议处置**：B-1~B-13 修完再合并。优先级：B-2（评测门无发现力）> B-1（台账脱节）> B-12/B-13（就绪与受理的"说了没做"）> 其余。前两条决定"其余修复能不能被验证"与"规则治理是否真实存在"；B-12/B-13 决定运维看到的状态是否可信。
