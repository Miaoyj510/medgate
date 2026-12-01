# 评审报告 · MedGate 第 6 轮（增量 1.9 DDI + 1.10 编排 + 第 5 轮整改复核）

- **评审范围**
  - ① 增量 1.9：`models/ddi.py`（`ddi_rule` / `ddi_scope`）、`drugs/ddi.py`（`evaluate_ddi()`）、`drugs/importer.py`（`import_ddi_rules()` / `import_ddi_scope()`）、`seed/ddi_rules_sample.csv`、`seed/ddi_scope_sample.csv`、`tests/test_ddi.py`
  - ② 增量 1.10：`orchestration/case.py`（`run_case()` + 三类冲突）、`orchestration/__init__.py`、`seed/case_sample.json`、`tests/test_orchestration.py`、`cli.py`
  - ③ 第 5 轮整改：`drugs/review.py`、`drugs/units.py`、`elements.py`、`cost/scope.py`、`codes.py`、`common/time.py`、`catalog/version.py`、`models/drug_label.py`、`tests/test_review_round5_fixes.py`
- **评审提交**：`4f299ae`（实现提交 `22f5096`，评审报告已并入 `17f2e11`）；`HEAD = review/medgate-v1 = main = origin/main`，四方同点
- **验证方式与结果**：`PYTHON=<py3.12> bash scripts/verify.sh` → ruff `All checks passed!` → pytest **168 passed** → 冒烟「DDI 规则 4 条、库覆盖 8 条；用药侧 4 张处方（已核 4、带线索 4）、DDI 药对 3 对（已核 3、发现 1）；编排：状态 needs_human、冲突 2 处、线索 6 条」→ `全部通过。`（`verify.ps1` 本机仍被执行策略拦，按约定走 sh 版）
- **取证方式**：仓库外只读探针（`%TEMP%/medgate_r6_probe/probe6*.py`），标「探针」处均为实测输出；另附测试清点（反向断言占比、无用例边界）
- **上一轮遗留的 `reviews/_d.py`、`reviews/_digest.txt`**：未提交（本次提交只加报告文件）；删除动作被权限层拦下（不可逆删除既有未跟踪文件需用户确认），**仍在工作区里等你处置**

## 一、结论（一句话）

第 5 轮的 6 个阻断项确实收口了（说明书选取、剂型、剂量口径、名称归一、父要素闭包都修在根上，`elements.py` / `units.py` / `common/time.py` 的抽公共件是本项目第一次真正按根因收敛），但新增的两块都栽在**"声称已完成"与"实际没跑"的边界**上：闸门一崩了整件仍报 `completed`、DDI 不进覆盖矩阵、`ddi_scope` 用一张无校验的声称表把"没有数据"重新登记成了"无已知相互作用"——而 1.9 的 docstring 恰恰写着要避免这件事。需修改后合并。

## 二、阻断项（必须改才能合并）

| 编号 | 文件:行 | 问题 | 为什么是问题（触发条件） | 建议改法 |
| --- | --- | --- | --- | --- |
| R6-B1 | `medgate/src/medgate/orchestration/case.py:70-93,108-120,268` | **闸门执行失败不影响案件状态，也没有降级声明字段**。两个 `_run_*` 把异常吞成 `error` 字段后，`status` 只由 `conflicts` 决定（`:268`），结果对象里没有 PRD L988–992 明确要求的 `degradation_flags` / `cross_gate_flags` / `audit_ref` / `gate_requirements` 任何一个 | 探针（明细 `name=123` → `run_cost_gate` 抛 `AttributeError`）：`cost.error='AttributeError: …'`、`cost.coverage.undetermined_lines=1`，但 **`status='completed'`、`hard_blocks=[]`、`total_clues=0`**。任何按 `status` 或线索数判断的下游（受理流转、P6 面板、批量统计）都会把"费用侧整个没跑成"读成"核完且没有问题"——这正是本项目六轮里反复处理的同一个错误，只是这次出现在汇合层，影响面是整件。PRD 8.10 L1063 的汇合条件是"返回线索集**或降级声明**"，现在既没有声明字段也没有状态区分 | ① 任一闸门结果带 `error` → `status` 至少 `needs_human`（或新增 `STATUS_DEGRADED`），并追加 `hard_blocks(code="GATE_ERROR")`；② 顶层输出 `degradation_flags`（PRD 已给字段名，值为 `闸门一执行失败` 之类），并把 `error` 摘要并进去；③ 补一条用 monkeypatch 让闸门抛异常的用例（现在 `test_orchestration.py` 7 条里没有） |
| R6-B2 | `drugs/ddi.py:160-163`（对照 `:13-14` 的承诺） | **多库并存时静默择一**：同一药对同日命中多条规则，只有"严重程度不一致"才判未判定；严重程度相同时按 `(library_version, effective_from, id)` 排序**取第一条**，模块 docstring 承诺的「多版本不择一」在这种情况下不成立 | 探针：库里有 `DDInter-示例-2025`（二甲双胍+阿莫西林，轻微），再插一条 `A-院内库`（同对、同严重程度"轻微"、机制与管理策略完全不同）→ `libraries=['A-院内库','DDInter-示例-2025']`，线索取 **A-院内库** 的机制原文，`pairs_checked=1/1`，线索里**没有任何"另一库并存、结论仅基于其中一库"的痕迹**。选中的依据是库名字典序，等于"谁名字靠前用谁"。测试清点：`test_ddi.py` 无该场景用例 | 与价格行选择同构处理：要么由数据侧声明库优先级（见 R6-Q2）后按优先级取，要么"同日多库命中"一律 `ambiguous → 未判定 + 治理`；无论哪种，`detail` 必须写 `all_libraries`（用过哪几库、依据来自哪一库），否则 11.5 留痕与 HB-10 回放无法复原当时依据 |
| R6-B3 | `models/ddi.py:73-85`、`drugs/ddi.py:199-205` | `ddi_scope` 是一张**没有任何校验、也没有生效区间的声称表**，而判定端拿它当"库确实覆盖"的事实用 | 探针：往 `ddi_scope` 加「达比加群酯」「特比萘芬」两行，`ddi_rule` 里一条相关规则都没有 → `pairs_checked=1/1`、`clues=0`、`governance=0`，语义即"**已核，无已知相互作用**"。机构只要把药名抄进覆盖表（或导出脚本按目录全量灌表），未导规则的部分就会集体变成"没问题"——`ddi_scope` 想防的"把没有数据当成没有问题"（`models/ddi.py:14-16` 原话，并称"已因此翻了五次车"）从这张表本身回来了。另外 `ddi_scope` 列只有 `id/library_version/generic_name/source_ref`，**没有生效区间**，而 `_active_libraries`（`ddi.py:88-92`）按日期筛规则——覆盖事实无法随库版本切换复原（HB-10） | ① 导入 `ddi_scope` 时按 `(库版本, 通用名)` 反查 `ddi_rule`，为 0 条则报 warning「声称覆盖但该库无该药任何规则」；② `in_scope` 增加同等条件（该库该药至少有一条生效规则才算覆盖）；③ `ddi_scope` 加 `effective_from/effective_to` 并按 `day` 过滤，与规则表同口径 |
| R6-B4 | `orchestration/case.py:130-133`、`:154-176`、`:140-141` | 跨闸门冲突检测**三类都缺一块，且对齐键是未归一的原始名称字符串** | ① 语义冲突只认 `scope_state == SCOPE_NOT_MATCHED`。PRD 8.10 L1064 写的是"**目录不支付** + 说明书无禁忌"，而"药根本不在目录"（目录不符）是最典型的不支付。探针：明细"不存在的药"（`catalog_match=not_found`、线索「目录不符」violation）+ 该药说明书禁忌判定 `ok` → `conflicts=[]`、`status=completed`；限价不符同理不在判定集合内。② 数据冲突只比 `spec`（PRD L1065 写"药品/**剂量**不一致"）。探针：明细 `dose=500` vs 处方 `dose=1000` → 无冲突；**处方有药而明细里没有该药**（RX2 地高辛）、**明细有药而无处方**（L2 二甲双胍）→ `case.py:163-164` 直接 `continue`，一声不响。③ `_detect_semantic_conflicts` 用 `line["name"]` 与 `{rx.name, rx.generic_name}` 做字符串相等。探针：明细写商品名"阿莫仙"（规格 0.5g）、处方写"阿莫西林胶囊"（0.25g）→ 同一药品、规格真实不一致，却没有任何冲突。测试清点：目录不符触发冲突、对侧缺项、剂量不一致——**均无用例** | ① 语义冲突的"不支付"集合扩到 `{目录不符, 支付范围不符, 限价不符}`（并按 PRD 分别措辞 detail）；② 数据冲突补"剂量不一致"与"对侧缺项"（收了没开 / 开了没收）两类；③ 两侧先归一（`generic_name` + 规格）再对齐，归一失败的记 `aligned=false` 并要求人工，不用原始名硬比 |
| R6-B5 | `drugs/review.py:576-594`、`:651-660`；`coverage` 键 `:663-680` | **DDI 不进任何一张处方的判定线矩阵**，相互作用整块没跑也不减覆盖 | 探针（库里一条 DDI 都没导）：`covered=1/1`、`clean=1`、`check_matrix` 只有 `label/contraindication/dose/indication` 四项，而 `libraries=[]`、`ddi_pairs_total=0`——用药侧对外报"已核完且无问题"，FR-DRUG-01 三类判定之一整块未执行。覆盖率口径本轮刚按 R5-Q5 改成"参与判定的判定线都有结论"，但新加的判定线没有纳入这个口径 | `check_matrix` 增加 `interaction`（该处方参与的药对全部已核才算 determined；单张处方无药对时记 `na` 而不是 determined），或把 `covered` 定义为五线全判定并单列 `ddi_coverage`；`libraries` 为空时给"相互作用库未导入"未判定 + 治理待办 |
| R6-B6 | `drugs/ddi.py:179-181`、`drugs/importer.py:293-299` | DDI 线索的依据不可回溯，且**重导会静默抹掉依据原文** | ① `quote=(rule.mechanism or "")[:300]`，而 `mechanism` 可为 NULL：探针（导入一行 mechanism 留空）→ `quote=''` 的线索照样是 `group=violation、confidence=0.95`。PRD HB-4（L1003）是"缺 quote 即丢弃并计数"，L1139 要求每条结论携带"原文片段"——现在是空原文的违规线索。② 线索**不含依据自身版本与生效区间**：`effective_from/to` 只在 `findings` 里，`version_triple` 填的是**目录**三元组 `2026-01-01~2026-12-31@NRDL-2025`，库版本只在 `source_ref` 的字符串里 → HB-10 回放无法复原当时用的是哪版 DDI 库。③ `detail.field="drug_interactions"` 是说明书字段名，依据其实来自 `ddi_rule` → 出处错位。④ `import_ddi_rules` 命中已有行时整行赋值，新行的 `mechanism/management` 为空就把原文改成 NULL，`inserted=0 updated=1 issues=[]`（探针复现，随后 quote 变空） | ① `quote` 为空 → 不出线索（降级为未判定 + 治理，或丢弃并计数，按 HB-4）；② 线索 detail 增加 `library_version`、`effective_from`、`effective_to`、规则行 `id`，并加 `evidence_version` 与目录三元组并列；③ `field` 改 `ddi_rule.mechanism`；④ 导入时"非空→空"的覆盖必须报 warning（对齐本轮 `import_price_standards:871-884` 的旧值→新值纪律） |

## 三、建议项（可以改，不阻塞）

| 编号 | 文件:行 | 问题 | 建议 |
| --- | --- | --- | --- |
| R6-S1 | `drugs/review.py:308-316,362` | `allergies=None`（没传）与 `allergies=[]`（明确记录"无过敏史"）被 `allergies = allergies or []` 折叠成同一个值 → 探针两种都是 `no_allergy_data`、`covered=False`：**认真登记了"无过敏史"的机构，配伍禁忌永远未判定** | 用 `allergies is None` 区分：显式空数组 = 已登记无过敏 → 禁忌判 `ok`（前提是关键词列已填）；未提供才 `no_allergy_data`。同时把 `allergies` 改成结构化入参（`{"recorded": true, "items": []}`）以免依赖 None/[] 这种隐式语义 |
| R6-S2 | `drugs/review.py:374-384` | 关键词命中但**禁忌原文里没有该词**时，仍然出 `confidence=0.9` 的违规线索，只额外记一条治理"字段之间不自洽"；此时 `quote` 走 `_quote(contra_text, ("禁用于","禁用","不得"))`，取到的可能是讲**另一个**过敏原的句子 → 依据与结论不配对 | 不自洽时降级：或 `confidence` 降到 ≤0.6 并在 detail 标 `keyword_not_in_text=true`，或直接判未判定 + 治理（推荐后者——说明书字段自相矛盾本来就是数据缺陷，不该由系统替它圆场） |
| R6-S3 | `drugs/review.py:651-655`、`drugs/ddi.py:199-218` | 名称归一不唯一时 `generic_name=None` → DDI 拿**未归一的原始名**去比库，未命中后治理原因写成"不在 DDI 库覆盖范围内 / 请补录覆盖范围"。探针（商品名"复方XX"映射到两个通用名、无主用）：`reasons={'药品对（地高辛片/复方XX）不在 DDI 库覆盖范围内…'}`，而真实原因是"名称归一不唯一" | 归一失败的处方**不参与 DDI 配对**（而不是拿原名去查），治理写"名称未归一，药对无法比对，请先指定主用别名"；方向上仍是未判定、安全 |
| R6-S4 | `drugs/review.py:283-294`、`drugs/importer.py`（版本重叠只 warning） | 换版过渡期：`lookup_label` 对同日命中多版本一律 `version_ambiguous`。探针（v1 01-01~12-31、v2 03-10~12-31）：就诊日 03-01 → `ok`；03-14 → 整品种全部判定线未判定。真实说明书改版时新旧区间重叠几天到几周很常见，代价是整个品种在该窗口内**什么都不判** | 要么导入层升级为 error（重叠区间本身就是数据缺陷，与本轮 `import_price_standards` 的 overlap 处理对齐），要么支持"过渡期取 `effective_from` 最新一版 + `detail.transitional=true` 留痕"。选哪个都请写进 `开发进度.md`，别留给下次评审重新发现（任务书 C19） |
| R6-S5 | `tests/test_ddi.py:150,164`；`tests/test_drugs.py:47`、`test_ddi.py:46` vs `test_orchestration.py:54`、`test_review_round5_fixes.py:49` | 两个导入用例只请求 `tmpfile`、**不覆写 `DATABASE_URL`**，`db.session_scope()` 因此连的是工作区默认库 `medgate/data/medgate.db`（该文件存在且未入 git）。现在只因这两条用例的行都在"查询之前"被判错短路才没碰库——将来同一文件加一条合法行用例，就会静默读写开发者本地库。另外 fixture 的 commit 口径两套：编排/整改类显式 commit，`test_drugs`/`test_ddi` 不 commit（同会话可见），一旦有人在这两个文件里改用 `run_case` 就看不到种子 | 给 `conftest.py` 加一个 autouse 的"默认库隔离"（每个用例独立 `DATABASE_URL`，不依赖用例自己记得改），或让这两条用例也走 `session` fixture；并在需要跨会话可见的文件里统一 commit 口径 |
| R6-S6 | `elements.py:39-42` | `norm()` 只做去空白/分隔符 + `lower()`，**没有全角→半角**；而 `drugs/units.py:38-45` 用了 `NFKC`。真实中文文本里「２型糖尿病」（全角数字）匹配不上要素 → 落进"未登记要素"未判定 | `norm()` 复用 `units._halfwidth`（或把它提到 `common/text.py`），两侧同口径 |
| R6-S7 | `orchestration/case.py:241-249` | 并行没有可测收益且带来会话风险：探针 seed 案件 并行 13ms / 串行 11ms（`parallel=True` 与 `False` 输出完全一致 ✓）；而 `run_case` 一次开 **3 个 session**（版本键 1 + 两闸门各 1）。SQLite 下两个 session 并发写会 `database is locked`，将来判定层要写线索/留痕（1.11、11.5）就会撞上 | 按引擎方言开关（SQLite 强制串行），或让两闸门复用调用方事务的只读快照；同时在 `run_case` 文档里写清"必须先提交数据"（见 R6-Q5） |
| R6-S8 | `orchestration/case.py:213-239` | 阻断路径的结果里 `coverage={}`、`cost={}`、`drug={}`（探针 P15b）→ 界面拿不到"本件哪些条没核"；版本声明冲突的 `detail` 只有一句话，没有 PRD P6（L1460–1468）要求的"两侧依据并列" | 阻断结果也带 `coverage`（至少 total 与原因）；冲突对象补 `cost_evidence` / `drug_evidence` 两侧引用（线索 subject_ref + 原文出处），处置四选与审计事件字段留给 1.11，但**现在就把形状定下来** |
| R6-S9 | `orchestration/case.py:29-31,209,230` | 冲突类型、状态、`"HB-1"` 都是裸字符串，而本轮刚把受控枚举统一到 `codes.py`；`test_orchestration.py:84,106,116` 也在断言文案子串 | 把 `CONFLICT_*` / `STATUS_*` / `HB-*` 收进 `codes.py`（与 PRD 事件名 `crossgate.conflict.flagged`、`degrade.triggered`（L1076–1083）对齐），断言改引用常量 |
| R6-S10 | `开发进度.md:174,207,280,412` | 文档口径**连续第六轮**漂移：`test_cost_scope.py` 写 7 条实为 **14**、`test_cost_price.py` 写 10 条实为 **9**、`test_drugs.py` 写 10 条实为 **17**（本轮大改后没同步）；`:412` 写"6 个阻断项全部修在根因上"，而 R5-B6 只修了 1.6 一侧（见第五节）。同类问题：R1-S11 / R2-S9 / R3-S11 / R4-S8 / R5-S9 | 用例数、状态表、判定线清单一律由脚本产出后粘贴（例如 `scripts/smoke_catalog.py` 顺手打印每个测试文件的 `def test_` 计数），别再手抄 |
| R6-S11 | `models/drug_label.py:36`（`dosage_form` NOT NULL）、`models/catalog.py:152-153`（`catalog_version`）、`models/scope.py`、`models/ddi.py`（新表）；`db.py:99-103` | 本轮加了 NOT NULL 列与四张新表，但建表仍是 `Base.metadata.create_all`（`db.py` 自己注明"生产环境用迁移工具接管"）→ **已有库不会加列**，一查就 `OperationalError`；叠加 R4-B5 之后老价格文件也整批导不进来，仓库里没有迁移脚本也没有"重建库"说明 | 给一个 `scripts/migrate_s2.py`（或 README 一节）：加列 + 回填（`dosage_form` 从目录条目反查、价格 `catalog_version` 从条目取）+ 无法回填时列明清单；明确"S2 之前不保证升级路径"也是一种答案，但要写下来（任务书 C20） |

## 四、待确认（可能是设计取舍）

| 编号 | 文件:行 | 你的疑问 | 两种可能改法 |
| --- | --- | --- | --- |
| R6-Q1 | `models/ddi.py:48-71` | DDI 规则按**通用名**建索引，没有剂型/规格维度（PRD 未规定，任务书 A3）。真实库里同一通用名不同剂型（缓释 vs 普通、注射 vs 口服）相互作用强度确有差别 | ① 保持通用名粒度（召回优先），在 `detail` 标注"按通用名匹配，未区分剂型"，由药师裁定；② 规则表加可选 `dosage_form`，命中时优先精确剂型、无则回落通用名并在 detail 写明用了哪层 |
| R6-Q2 | `drugs/ddi.py:145-163` | 多库并存是常态（院内库 + 国家级库，任务书 A5）。现在"严重程度不一致 → 未判定"，两库分级不同就会**整片药对永远未判定**，覆盖率上不去；而分级相同时又是静默择一（R6-B2）。同一个分支两头都不对 | ① 数据侧声明库优先级（类似属地优先级的 `library_priority` 表），按优先级取并在 detail 留痕，仅当同优先级多库时未判定；② 一律未判定 + 治理待办，把"该选哪版库"当成人工口径决策 |
| R6-Q3 | `orchestration/case.py:218-239` | 版本声明冲突**无条件硬阻断**：只要案件内嵌版本与解析结果不一致就整件 blocked。PRD L1066 写的是"标冲突并要求人工确认，**必要时**硬阻断"，而"必要"的条件 PRD 未定义（任务书 B14）。现在一件本来能人工确认继续的件被卡死，连 `coverage` 都不产出（R6-S8） | ① 保持硬阻断（HB-1 语义"版本错用零容忍"），但补 `coverage` 与两侧依据，并在文档写明"必要时=版本声明冲突一律阻断"；② 分级：偏差 1 个版本以内 → `needs_human` 继续跑判定（结果标 `version_unconfirmed`），跨年度/跨体系才阻断 |
| R6-Q4 | `elements.py:71-85`、`cost/scope.py:176-189`；`tests/test_cost_scope.py:125` | 父要素只向**病例侧**展开：条款要父、病例写子 → matched ✓；但**条款要子、病例写父 → not_matched + 误拒线索**（探针：条款"限用于 2 型糖尿病患者"+病例"糖尿病"；另一组同样）。而 PRD CR-1（L1536）说"冲突不确定取更保守的一侧（更倾向不出结论、出未判定）"——现在这一侧是出结论的。`test_cost_scope.py:125` 还把 NOT_MATCHED 钉成了期望（任务书 C23） | ① 保持现状（宽诊断不满足窄限定＝不符，宁误拒不漏判），但把 `confidence` 降下来并在 detail 标 `parent_case_only=true`，让药师知道这是"写得太粗"而不是"确定不符"；② 该方向改判 unknown + 治理待办（"病例诊断粒度不足"），与"没有数据不等于不符合"同口径——两种都要同时改 `test_cost_scope.py:125` 与适应症侧 |
| R6-Q5 | `orchestration/case.py:190,203`；`tests/test_orchestration.py:54` | `run_case(case)` 不接受外部 session，自己开 3 个 → **调用方未提交的数据一律不可见**（探针：同会话 flush 未 commit 的说明书，编排器判 `label=missing`）。测试里是靠显式 commit 绕过的（`test_orchestration.py:54`），真实 API 层怎么保证"导入与编排同一事务快照"没有约定（任务书 B10） | ① `run_case(session, case, *, parallel=False)`：版本键与两闸门共用同一 session（放弃并行，见 R6-S7），语义是"同一快照"；② 保持自建 session，但在函数 docstring/CLI 里写明"必须先提交"，并加一个 `snapshot_isolation` 检查（读到空库时给明确告警而不是静默 missing） |
| R6-Q6 | `drugs/review.py:334-355`；`orchestration/case.py:255-267` | 说明书缺失不再出线索（R5-Q1 已按建议改），只剩治理待办。探针：全品种说明书缺失时 `clues=0`，`coverage.undetermined_prescriptions=N`、`governance_count=N`——数据够了，但**只看线索数的界面会读成"用药侧没问题"**（任务书 C25）。同理 P6 的"跨闸门问题"区现在只有 `conflicts` 一个数组（任务书 B15） | ① 主屏同时展示「已核 / 未判定 / 数据缺口」三个数（`governance_count` 上主屏），P6 区按类型分组并带两侧依据；② 给数据缺口保留一类"降级声明"（非线索、非冲突，PRD 的 `degradation_flags` 正好是它的容器），与 R6-B1 一并实现 |
| R6-Q7 | `orchestration/case.py:16-24` | 编排层只 import 了两个闸门的判定函数与 `SCOPE_NOT_MATCHED` / `CONTRA_OK` 常量，符合 PRD 9.4 L1160"只交换成分标识、病例要素、冲突标记"。**但**冲突检测读的是两个闸门的**内部状态字段**（`scope_state` / `states.contraindication`），不是对外契约字段 | ① 在 Handoff 契约里显式给出 `cross_gate_flags`（不支付标志、禁忌标志）+ 成分标识，编排层只读契约（PRD L988–992 已有字段名）；② 维持现状但在两闸门模块 docstring 里注明"这两个状态字段是跨闸门契约的一部分，改名需同步编排层" |

## 五、第 5 轮 6 个阻断项复核结论

| 原编号 | 是否已解决 | 证据（file.py:行） | 残留问题 |
| --- | --- | --- | --- |
| R5-B1 配伍禁忌缺未判定态 | **已解决** | `drugs/review.py:359-407`（四态 `hit/ok/no_allergy_data/no_keywords` + 关键词与原文不自洽进治理 `:377-384`）；探针：`allergies=[]` → `no_allergy_data`、`covered=False`（不再静默 ok）；回归 `test_review_round5_fixes.py:80,89` | `None` 与 `[]` 折叠（R6-S1）；不自洽仍出 0.9 违规线索（R6-S2） |
| R5-B2 说明书选取三处取第一条 | **已解决** | `drugs/review.py:172-300`：新增 `LABEL_NAME_UNRESOLVED / FORM_AMBIGUOUS / SPEC_UNMATCHED / VERSION_AMBIGUOUS` 五个出口，规格不再回落、多版本不再 `valid[0]`，每个出口都带治理；探针：v1/v2 重叠 → `version_ambiguous`（不再拿旧版判剂量异常）；回归 `round5:104,120` | 过渡期整品种未判定的代价未评估（R6-S4 / 任务书 C19）；导入端重叠只 warning 不 error |
| R5-B3 `drug_label` 缺剂型维度 | **已解决** | `models/drug_label.py:29-31,36`（`dosage_form` NOT NULL + 唯一键含剂型）、`drugs/importer.py`（剂型必填 error）、`review.py:226-251`（剂型不匹配 / 多剂型未判定）；回归 `round5:140,155`（同名两剂型不再互相覆盖） | 没有存量库迁移路径（R6-S11）；说明书仍无批准文号/页码级定位，`source_ref` 到字段名为止 |
| R5-B4 `dose` 语义未定义 | **已解决** | `drugs/review.py:324,413-490`（`dose_basis` 必填否则未判定；`single` 时按 `dose×frequency` 折算日总量，或退到 `max_dose_per_single`；`compare_basis` 写进 detail）、`models/drug_label.py:47`（新增 `max_dose_per_single`）、seed 已补 `dose_basis/frequency`；回归 `test_drugs.py:126,138` | 单次分支不再同时校验单次上限（`:441` 是 `elif`，两个上限都有时只比日总量）；`frequency` 传中文"每日3次"会解析失败→静默走无频次分支 |
| R5-B5 闸门二不走名称归一 | **已解决** | `drugs/review.py:188-207`（先直查通用名，未命中走 `resolve_alias`；归一不唯一 → `LABEL_NAME_UNRESOLVED` + 治理）；探针：商品名"阿莫仙"→ `generic_name=阿莫西林胶囊`、`label=ok`（上一轮是"说明书缺失"）；回归 `test_drugs.py:194` | 归一失败时 `generic_name=None` → DDI 拿原始名去比库、治理原因误导（R6-S3） |
| R5-B6 `parent_code` 不参与判定 | **部分解决** | 父条款被子要素满足：`elements.py:65-85`（`ancestors`/`expand`）+ `:251`（病例侧向上展开）；命中顺序确定：`elements.py:92`（`order_by(code)`）+ `:157`（`(-(长度), code)` 稳定取舍）；父子断裂 → 未判定 + 治理：`cost/scope.py:161-174`；回归 `round5:178,190,202` | ① 断裂只挡住 **1.6**：`drugs/review.py:538-548` 不看 `case.governance`，同一份断裂词典在 **1.8 照常出 `indication=matched` 且 `covered=True`**，治理待办也丢（探针：`evaluate_scope→unknown` vs `evaluate_prescription→matched`）——`case_elements` 返回的 `governance` 至今无人使用；② 条款要子、病例写父 仍判不符并出误拒线索（`test_cost_scope.py:125` 钉成期望）→ R6-Q4；③ 成环检测（`elements.py:110-121`）**无用例**；④ `elements.py:251,257`：`index=None` 时既不展开祖先、又把治理待办清空，与传 index 的调用路径语义不同（当前两个调用方都传了，属潜伏分叉）；④ `allergies`/`norm` 侧的全角归一缺口 R6-S6 |
| R5-Q1 / Q2 / Q5 与 S1/S2/S3/S4/S6/S7/S8/S11 | 全部落地：Q1 说明书缺失改治理（`review.py:334-355`，`round5:222` 断 `clues==()`）；Q2 `units.py` 别名归一与换算分离（探针 `MG/毫克/mg每` 可比、`g/mcg` 未判定）；Q5 `covered = all(check_matrix)`（`review.py:576-594`）；S1 `governance_backlog` 真正写入；S2 三组分组计数（`review.py:671-676`）；S3 `rx_ref`；S4 `_quote` 按关键词定位（`review.py:152-163`）；S6 `codes.py` 移到包顶层并被 `price.py`/`coding` 复用；S7 `_valid_at` 收敛到 `common/time.py`（三份变一份）；S8 状态一律用常量、死代码删除并补"未判定（原因缺失）"兜底（`gate.py:194-213`）；S11 `pick_price_standard` 缺省取条目自身目录版本（`version.py:320-326`，`round5:272` 有回归） | 见左 | 残留集中在 1.9/1.10 新增面（R6-B2/B3/B5/B6）与文档口径（R6-S10） |

## 六、验证与复现命令

```bash
cd "D:/桌面/AIagent_project/医疗项目/.worktrees/评审"

# 全量：ruff + pytest(168) + 冒烟
PYTHON="C:/Users/DELL/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe" \
  bash scripts/verify.sh

# 分块
.venv/Scripts/python.exe -X utf8 -m pytest medgate/tests/test_ddi.py medgate/tests/test_orchestration.py
.venv/Scripts/python.exe -X utf8 -m pytest medgate/tests/test_review_round5_fixes.py

# 取证探针（R6-B1~B6 与各建议项的实测输出；脚本在仓库外，未入库）
.venv/Scripts/python.exe -X utf8 "C:/Users/DELL/AppData/Local/Temp/medgate_r6_probe/probe6.py"   # 要素/过敏史/单位/说明书选取；B6（mechanism 留空 → quote=''、重导 updated 抹空原文）
.venv/Scripts/python.exe -X utf8 "C:/Users/DELL/AppData/Local/Temp/medgate_r6_probe/probe6b.py"  # R6-B1/B4 编排三类冲突、B2 多库同严重程度、B3 覆盖声称、并串一致、阻断结果
.venv/Scripts/python.exe -X utf8 "C:/Users/DELL/AppData/Local/Temp/medgate_r6_probe/probe6c.py"  # B5 无 DDI 库仍 100%、C3 子条款+父病例、说明书缺失时名称已归一
.venv/Scripts/python.exe -X utf8 "C:/Users/DELL/AppData/Local/Temp/medgate_r6_probe/probe6d.py"  # 名称归一失败 → DDI 用原始名
```

> 注意：`run_case` 自开 session，探针里必须 `commit()` 后编排层才看得到种子数据——这本身就是 R6-Q5 的复现步骤。

探针关键输出（原样摘录）：

```
B1  闸门一 name=123 → cost.error='AttributeError…' undetermined_lines=1
    status=completed hard_blocks=[] total_clues=0；结果无 degradation_flags/audit_ref
B2  libraries=['A-院内库','DDInter-示例-2025']（两条都是"轻微"）→ 取 A-院内库，pairs_checked=1/1
B3  ddi_scope 加两行、零规则 → pairs_checked=1/1 clues=0 governance=0
    ddi_scope 列 = ['id','library_version','generic_name','source_ref']（无生效区间）
B4  明细 not_found + 说明书 contra=ok → conflicts=[] status=completed
    明细 dose500 vs 处方 dose1000 / RX2 无处方侧 / L2 无明细侧 → conflicts=[]
    明细"阿莫仙"0.5g vs 处方"阿莫西林胶囊"0.25g → conflicts=[]
    正例：地高辛 scope=not_matched + contra=ok → [('语义冲突','地高辛片')] status=needs_human
B5  无 DDI 库 → covered=1/1 clean=1 check_matrix=['label','contraindication','dose','indication']
B6  quote='' group=violation confidence=0.95；线索无 effective_* 字段；version_triple=目录三元组
    重导空 mechanism → inserted=0 updated=1 issues=[]，原文被抹 NULL
R5  条款父+病例子 → matched ✓ ｜ 条款子+病例父 → not_matched（线索有）
    父子断裂：evaluate_scope=unknown ✓ ｜ evaluate_prescription indication=matched covered=True 治理=[]
    allergies=None 与 [] 同为 no_allergy_data；说明书重叠 → 03-01 ok / 03-14 version_ambiguous
    单位 MG·毫克·mg每 → 可比；g·mcg → 未判定；basis 缺失 → 未判定
并行  parallel=True 13ms / False 11ms，输出完全一致
测试  反向断言占比：test_ddi 3/8、test_orchestration 1/7、round5 1/15、test_drugs 2/17
      无用例：两库同严重程度、mechanism 为空、成环、闸门抛异常、目录不符触发冲突、对侧缺项、allergies=None
```

## 七、做得好的地方

- **本轮的整改是"按根因抽公共件"，不是就地打补丁**：`elements.py`（要素词典 + 祖先闭包 + 断裂治理）让 1.6 与 1.8 共用一份词汇表并写明为什么不违反 9.4；`units.py` 把"别名归一"与"单位换算"切开（`毫克/MG → mg` 归一、`g↔mg` 一律未判定）正是我在 R5-Q2 希望的方向；`common/time.py` 把三轮里复制了三份的 `_valid_at` 收敛成一份并补了 `overlaps`。这三件事一起做完，后续模块复用它们的成本第一次低于绕过的成本。
- **`lookup_label` 的状态划分是本轮最好的一段代码**：`name_unresolved / missing / form_ambiguous / spec_unmatched / version_ambiguous` 五个出口各自带 reason 与治理项（`review.py:172-300`），把上一轮"取第一条"的三种表现分别落成了可诊断的状态，而不是笼统一句"说明书缺失"。
- **`check_matrix` 把"覆盖"从单一布尔变成了判定线矩阵**（`review.py:576-594`、`round5:230`），这是覆盖率口径第一次可以说清"核了哪几条、哪条没核"——R6-B5 只是没把 DDI 纳进去，方向完全正确。
- **`ddi.py` 的 docstring 与 `ddi_scope` 这个设计本身值得肯定**：为了不让"查不到这一对"变成"没有相互作用"而专门建一张覆盖范围表，并写下"本项目已因此翻了五次车"——意识是到位的（本轮问题在于这张表自身没人校验，R6-B3）。严重程度走受控枚举并在导入层拒绝越表值（`importer.py:245-247`）、区间倒置拒绝（`:254-256`）、反向录入归一到有序对（`:262`），这几条都对。
- **编排层守住了 9.4 的边界**：冲突只作为独立计数与 `conflicts` 数组输出（不并入线索、不自动消解），两闸门互不读对方知识库，`parallel=True/False` 输出完全一致（探针实测）——PRD L1067 与 P6「不可自动消解」的要求落地了。
- **冒烟继续断行为数字**，1.9/1.10 一入库就把"DDI 药对 3 对 / 已核 3 / 发现 1""编排 needs_human / 冲突 2 / 线索 6"钉进断言，且本轮 `开发进度.md` 的 168 passed 与实际一致（只有历史条数没同步，R6-S10）。
