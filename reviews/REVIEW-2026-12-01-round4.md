# 评审报告 · MedGate 第 4 轮（增量 1.6 限定支付范围 + 1.7 限价判定）

- **评审范围**：`medgate/src/medgate/cost/scope.py`、`cost/price.py`、`cost/gate.py`、`cost/__init__.py`、`catalog/importer.py`（`import_price_standards()`）、`models/catalog.py`（`price_standard.unit/source_ref`）、`seed/price_sample.csv`、`seed/fee_case_sample.json`、`cli.py`（`import-prices` / `review-fee`）、`tests/test_cost_scope.py`、`test_cost_price.py`、`test_cost_gate.py`、`scripts/smoke_catalog.py`
- **评审提交**：`ae2fee2`（含 `90f20b9` 1.6/1.7 与 `ae2fee2` 第 2/3 轮阻断项修复）；工作分支 `review/medgate-v1`，与 `main`、`origin/main` 同点
- **验证方式与结果**：`PYTHON=<py3.12> bash scripts/verify.sh` → ruff `All checks passed!` → pytest **104 passed**（`-q` 无汇总行，按点数计）→ 冒烟「价格标准 12 条；闸门一组合 覆盖 3/3、线索 1（支付范围不符）」→ `全部通过。`
  任务书写的是 91 passed，已过时：`ae2fee2` 增加 `test_review_fixes.py` 13 条回归。`scripts/verify.ps1` 在本机被 `-ExecutionPolicy` 拦住，按既有约定改用 `verify.sh`。
- **取证方式**：只读探针脚本（临时目录，未入仓库）在种子库上复现每条结论，标「探针」处均有实测输出。

## 一、结论（一句话）

四态/多态的纪律设计对了、注释也讲清了理由，但**两侧都比错了对象**：支付范围把"病例没数据"当成"病例不符合"、把"词典里更宽的标签"当成"条款要求的要素"，限价在闸门一入口用反了属地优先级——三个方向都会产出**错的业务结论**（误拒与漏判同时存在），价格导入又缺目录导入已有的键冲突纪律，故**需修改后合并**。

## 二、阻断项（必须改才能合并）

| 编号 | 文件:行 | 问题 | 为什么是问题（触发条件） | 建议改法 |
| --- | --- | --- | --- | --- |
| R4-B1 | `medgate/src/medgate/cost/gate.py:58` → `cost/price.py:88-93` | 闸门一按 `(province, region, "CN")` 传 `region_codes`，而 `_priority()` 的契约（`price.py:89` 注释）与全项目权威口径是**统筹区 > 省 > CN**（`catalog/version.py:120-128`、`catalog/query.py:308-315`）——省被排在了统筹区前面 | 只要同一目录条目在同一价格版本下**既有省行又有统筹区行**，闸门一就用省价、`query_catalog(PURPOSE_LIMIT_PRICE)` 用统筹区价，两条路径给不同结论。探针：二甲双胍 NRDL-2025 加一条南昌 0.30（省里是 0.42），明细单价 0.35 → `query_catalog` 权威限价 **0.3000**，`run_cost_gate` 得 `price_state=compliant、clues=[]`，直连按权威顺序则 `over_limit`。真超限被静默放过，且违反 PRD FR-COST-07「属地规则优先」与「冲突不得静默覆盖」 | ①最小修：`gate.py:58` 改成 `(region, province, "CN")`；②根治：删掉 `_priority()`，让 `evaluate_price` 接受一个由 `catalog.version` 提供的"已选价格标准行"（或共享的 `pick_price_row(session, entry, version_key)`），属地优先级、生效区间、多义判定只留一份实现——现在同一规则有 `version.py:120`、`query.py:308`、`price.py:88` 三处实现，已经分叉了 |
| R4-B2 | `cost/scope.py:156-159`、`cost/gate.py:82-95` | 病例要素集为空时判 `not_matched` 并出线索：**"没有数据"被当成"证据"**。`case_elements()` 返回空集（`diagnoses=[]`、诊断只有 `local_code` 而映射查不到、诊断既无名称也无码）→ `hit` 必为空 → `missed=required` → 出「支付范围不符」，置信度 0.85 | 与模块自己的纪律正面冲突（`scope.py:13-14`「把"我们不知道"说成"不符合"就是凭空造出一条会影响医师与医保办的拒付线索」）。探针：`restriction="限用于 2 型糖尿病患者"`、`diagnoses=[]` → `state=not_matched`、reason=「限定条件涉及的全部要素均未在病例诊断中出现」；经 `run_cost_gate` 跑同一案件 → `clues=[('支付范围不符',0.85)]` 且 `covered=1/1`——凭空造线索 + 覆盖率还显示全核完。急诊/门诊未传诊断、诊断段晚于费用到的真实场景每天都踩 | 病例侧也要有"未登记"出口：`case_elements()` 返回 `(elements, details, resolvable)`，当诊断列表为空或所有诊断都无法解析出任何要素时返回 `SCOPE_UNKNOWN`（`reason="病例诊断要素缺失，未判定"`），只有**病例确有已登记要素且与条款无交集**才 `not_matched`；`determined` 与覆盖率随之变化 |
| R4-B3 | `cost/scope.py:60-69`（`required_elements` 子串包含）＋ `cost/scope.py:157-159`（病例侧精确相等） | 要素比对停留在**原始文本层**，两侧规则还不对称：条款侧"词典标签是条款文本的子串就算条款要求的要素"，病例侧"病例要素字符串归一后必须等于标签"。三个可复现后果见右 | ①**词典子串污染 → 放过**：种子词典同时有「2型糖尿病」和「糖尿病」，条款"限用于 2 型糖尿病患者"解析出 `required={2型糖尿病, 糖尿病}`，病例只要带「糖尿病」标签即 `matched`——1 型糖尿病或只写大类的诊断被判符合限定（探针实测 `state=matched`，用仓库自己的 seed 就能复现）；同理条款"限用于 妊娠期糖尿病患者"被认成要求「糖尿病」→ `matched`。②**病例只给 ICD 码 → 误拒**：探针 `diagnoses=[{"icd_code":"E11.900"}]` → `not_matched`，而 DX0001 的映射里 E11.900 就是 2 型糖尿病——真实 HIS 明细常只带 ICD，这类一律误拒。③**"且"型条款按"或"判 → 放过**：`hit` 非空即 `matched`（`scope.py:161`），探针"限用于 心力衰竭且房颤患者"、病例只有心衰 → `matched`；"2 型糖尿病合并肾病"、病例只有 2 型糖尿病 → `matched` | 要素必须是**有身份的编码对象**而不是文本：①`required_elements` 改为"最长匹配优先 + 命中即占用"（子标签被父标签覆盖时不再并列计入），或给要素词典加 `parent/alias` 关系，比对走 `DiagnosisMapping.icd_code` 归一后的集合；②病例侧同样做子串/别名归一（把诊断名与 `icd_code`/`icd_name` 都映到要素 ID），使两侧对称；③条款文本出现"且/并/同时/合并/伴/不低于"等连接词时**不得按"或"判定**，直接 `SCOPE_UNKNOWN` 并在 detail 里标 `relation="AND?"`；`test_cost_scope.py:115` 目前把"命中其一即满足"钉成了期望，需一并改为"仅在明确枚举（顿号/逗号）时才按或" |
| R4-B4 | `cost/scope.py:52-57`、`cost/scope.py:91-99` | 诊断映射的**生效区间完全不参与**：`known_scope_elements()` 全表扫 `DiagnosisMapping` 不过滤日期；`case_elements()` 按 `local_code` 查映射时既无 `effective_from/to` 条件、也**无 `ORDER BY` 就 `.first()`**。`evaluate_scope()` 的签名里根本没有 `service_date`/`version_key`，架构上就无法过滤 | 探针：给 DX0009 插两行（2023 已废止 tags=`肝炎`；2026 现行 tags=`肝硬化`）→ 条款"限用于 肝炎的患者"、病例 2026 就诊 → `state=matched 命中=['肝炎']`（已废止要素仍算已登记、仍算命中）；条款"限用于 肝硬化的患者" → `not_matched 命中=[]`（现行标签反而没参与——`.first()` 取到的是插入序第一条）。`uq_diag_link(local_code, icd_code, effective_from)` 明确允许多行，所以这不是边角。与本轮已修的 R3-B1（条目按就诊日期过滤）、R2-B2（价格行按区间过滤）是同一类缺口，也是 NFR-03「版本正确性零容忍」的例外 | 词典与映射都按 `version_key.service_date` 过滤（复用 `coding/review.py:98 _valid_at`）；`local_code` 命中多行时不得 `.first()`——按现行有效行取，仍多义则返回"要素归属不唯一"→ `SCOPE_UNKNOWN` 并进待办；`evaluate_scope()` 增加 `version_key`（或 `service_date`）形参，由 `gate.py:84` 传入 |
| R4-B5 | `catalog/importer.py:721-734` | 价格行定位目录条目用 `generic_name+dosage_form+spec` 加"条目区间覆盖价格行生效日"，再 `order_by(CatalogEntry.catalog_version.desc()).first()` —— **价格文件没有目录版本列**，多版本重叠时静默取"版本字符串最大"的一条 | 正是本项目已裁决禁止的做法（R2-B3：版本权威是 `catalog_version` 登记表，不得从已入库条目反推、不得取最新兜底）。探针：给二甲双胍新增一个与 NRDL-2025 区间重叠的 `省版-2026` 条目后导入价格文件 → 新价格行挂到了 **省版-2026** 的条目上，报告 `inserted=1、issues=0`，没有任何提示；而 NRDL-2025 条目的判定按 `catalog_entry_id` 取价，读到的仍是它原来那一行——**刚导入的支付标准对本案完全不生效，且没有任何"未绑定到该版本"的诊断**。换版过渡期是常态（HB-1 就是为它存在的），而 `desc()` 是字符串序：中文"省版…"永远排在"NRDL…"后面，选中的到底是哪版没人能预测 | 价格文件增加「目录版本」列（与 `import_catalog` 的 `catalog_version` 同源）并按它定位条目；缺列时**不得 `desc()` 兜底**：命中 0 条报 error，命中 >1 个版本报 error（"该价格行生效日同时被 X/Y 两个目录版本覆盖，请标注目录版本"）。顺带把版本登记表 `catalog_version` 用起来校验，而不是从条目反推 |
| R4-B6 | `catalog/importer.py:736-762` | 同 `(catalog_entry_id, price_version, region_code)` 的行**静默覆盖**（`limit_price`、`unit`、`effective_from`、`effective_to` 一起改写），既无 `import_catalog` 那样的文件内 `seen` 查重（`importer.py:430-436`），也不报区间重叠、不报"改价" | 探针：同一文件内两行——(2026Q1, 江西, 45.00, 01-01~06-30) 与 (2026Q1, 江西, 60.00, 01-01~12-31) → 报告 `updated=2、invalid=0、异常=[]`，库里只剩 60.00 且区间被改成全年；对 2026-03-14 单价 50 的明细判 `compliant`，而真实 H1 限价是 45，应为超限。重复导入同一个文件也会把上一轮的值无声改掉。价格是唯一能直接产生拒付线索的字段，静默覆盖等于让导入顺序决定业务结论 | 与 `import_catalog` 对齐：文件内同键重复报 `error`（保留首条并指出行号）；跨文件更新已有行时报 `warning`（"2026Q1/江西 的支付标准由 45.00 改为 60.00，生效区间随之改写"），并要求改价必须显式给出旧行废止方式；同一 `(条目,地区)` 的多个价格版本区间重叠也要报出来（见 R4-Q2） |
| R4-B7 | `cost/gate.py:71-75`、`cost/gate.py:120-132` | 闸门一缺「目录不符」类线索：`query_catalog` 返回 `not_found` / `candidate` 时只往 `reasons` 里加一个聚合计数，**不出任何线索**，`out_lines` 也不带原因 | PRD FR-COST-01 要求逐条给出五项对照（含**目录存在性**）、FR-COST-04 把「目录不符」列为五类线索之一且不得合并。探针：明细"不存在的药"（编码 XY0002 有效）→ `covered=0/1`、`reasons={'目录未精确命中（not_found）'}`、`clues=[('编码不符','COST-CODE-004')]`——评审员在这条上看到的唯一线索是"院内码映射"，"这个药不在目录里、不予支付"这一结论完全不存在。"药被调出目录"恰是闸门一最主线的场景（测试侧 C3 也这么写） | 目录未精确命中时产出 `category="目录不符"` 线索（`rule_code` 先占常量位，见 R4-Q6），`quote` 取目录侧可核验文本（如 `目录版本 NRDL-2025 中不存在通用名「…」`——`query.py:201` 已有这句），`source_ref=目录 + 版本`、`version_triple` 照旧；候选集情形出"待人工确认"型线索并把 `cat.candidates` 放进 detail；`not_found` 时不得再跑 1.6/1.7（现在是 `entry is None` 自然跳过，保留） |
| R4-B8 | `medgate/src/medgate/cli.py:133-134` | `review-fee` 入口对 `region` / `service_date` 做了**示例值兜底**：`case` 里没有就用「江西-南昌」「2026-03-14」 | 版本键的三个轴（省份 × 就诊日期 × 年度）是本项目唯一允许的定版入口，也是 HB-1 的守面对象；用示例省份和示例日期把版本键**造出来**，等于在最外层开了一条绕过 HB-1 的路：一份漏写 `region` 的真实案件会被静默按江西 2026-03-14 解析目录与价格，整案结论都建在错版本上，且没有任何告警（同文件的 `_cmd_resolve_version`/`_cmd_query_catalog` 都是缺参即报错退出） | 缺 `region` 或服务日期时直接报错退出（`return 1`，提示"业务件必须自带参保地与服务日期，CLI 不做默认值"），示例值只放在 seed 文件里而不是代码里；`_cmd_review_fee` 之后 `assert_resolved` 已有，不要在最前面替它把钥匙配好 |

## 三、建议项（可以改，不阻塞）

| 编号 | 文件:行 | 问题 | 建议 |
| --- | --- | --- | --- |
| R4-S1 | `cost/__init__.py:5-15, 26-33` | R3-B2 新增的 `PRICE_AMBIGUOUS` **没有对外导出**（探针 `from medgate.cost import PRICE_AMBIGUOUS` → ImportError），`test_cost_price.py:17-27` 因此只能导入 8 个态，第 9 个态无断言 | 补 `__all__` 导出并加一条"同优先级多条 → ambiguous"的用例（要真能造出来，见 R4-Q2）；导出面缺一态也会让下游按"八态"写穷举分支 |
| R4-S2 | `cost/price.py:5-19` | 文件头写「八种状态」，实际 9 个常量（`PRICE_AMBIGUOUS` 是后加的）；`开发进度.md:188` 起的 1.7 一节同口径 | 改「九种状态」并把 ambiguous 列入状态表，避免下一轮又出现"文档口径与代码不同"的回归（同类问题 R1-S11 / R2-S9 / R3-S11） |
| R4-S3 | `cost/gate.py:71-72, 83-90, 99-100` | 闸门一以 `purpose=PURPOSE_EXISTENCE` 调 `query_catalog`，随后直接读 `entry.restriction_text` 与 `entry.spec` 做 1.6/1.7 判定——**绕过了"按用途取字段"的隔离**（`query.py:27-31` 的设计意图，R3-S9 已提过一次，本轮变成实际依赖） | 目录命中后按用途分别取：`PURPOSE_REIMBURSEMENT_SCOPE` 读 `cat.restriction_text`、`PURPOSE_LIMIT_PRICE` 只用于"限价是否可得"的口径展示，判定仍走 `evaluate_price`；或在 `CatalogQueryResult` 上做字段白名单，EXISTENCE 结果里的 `restriction_text` 直接置 None，让越界取用在编译期就不可见 |
| R4-S4 | `cost/gate.py:120-143` | 未判定只进 `coverage["reasons"]` 聚合计数，`out_lines` 里没有该条的未判定原因字段；1.6/1.7 的 6 个未判定态（`not_public`/`unit_mismatch`/`spec_mismatch`/`ambiguous`…）一条线索都不出 | FR-COST-05 要的是「未判定条目数**及逐条原因**」、UI-4 要逐条原因与线索同屏；建议 `out_lines[i]["undetermined_reason"]` 落该条原因，并考虑出「信息缺失」类线索（编码侧已经这么做了，`review.py:182-190`），否则评审员看到"覆盖 20/35"却不知道是哪 15 条、为什么 |
| R4-S5 | `catalog/importer.py:277-285` | `_parse_money` 把支付标准量化到 4 位（默认 `ROUND_HALF_EVEN`）后再入库，而明细单价刻意不量化（`price.py:96-107`）——**边界两侧精度不对称**，任务书 B3 问的"明细 0.42005 vs 目录 0.4200"确实存在，且两个方向都会翻：探针 `_parse_money("0.42005")→0.4200`，明细 0.42005 判**超限**（其实等于限价，误拒）；`_parse_money("0.42015")→0.4202`，明细 0.42015 判**合规**（其实高于限价，漏判） | 导入侧对超过 4 位的支付标准报 `error`（"支付标准精度超出存储口径，请核对源文件"）而不是静默舍入；或把列宽提到 `Numeric(14,6)` 并在 `models/catalog.py:17-19` 的裁决注释里同步理由 |
| R4-S6 | `cost/price.py:96-107, 136-141` | 单价为 `0` / 负数（红冲退费行常见）时 `_to_decimal` 返回有效值 → 判 `compliant` 且计入覆盖；探针 `-0.01 → compliant`、`0 → compliant` | 非正单价归 `missing_price`（或新增 `invalid_price`）并在 reason 里写"单价非正，疑为退费/冲正行"，别让它充当"限价已核对"的证据；顺带明确红冲行是否该进限价核对（多半不该） |
| R4-S7 | `cost/scope.py:147`、`cost/gate.py:64-72` | 每条明细都全表扫一次 `diagnosis_mapping`（`known_scope_elements`），每个诊断再单查一次映射；`run_cost_gate` 每行调 `query_catalog`，而 `review_fee_lines` 内部（`review.py:306`）又对同一名称查一次目录 | 千行级住院账单会是 1000 次全表扫 + 2000 次目录查询。建议词典与映射在 `run_cost_gate` 开头各取一次（按 `service_date` 过滤后传进去），目录查询结果按 `(name, spec)` 做本轮缓存；`review_fee_lines` 与 `run_cost_gate` 共享一次命中结果 |
| R4-S8 | `cost/scope.py:170-176`、`cost/price.py:231-246` | 线索的 `source_ref` 兜底成表名/列名（`"医保目录限定支付范围（备注列）"`、`"price_standard（价格标准）"`），`entry.source_ref` 为空时就只剩这一句；限价线索的 `version_triple` 用的是**目录**三元组，价格行自身的生效区间在 `detail` 之外不可见 | 出处要能指回可核验的那一行：`source_ref` 缺省时拼出条目定位串（`drug_catalog#<id> / 目录版本 / 通用名+剂型规格`、`price_standard#<id> / 2026Q1 / 江西 / 2026-01-01~2026-12-31`）；HB-4 是"缺四项即丢弃"，兜底文案不该让线索看起来已满足四要素 |
| R4-S9 | `cost/gate.py:82, 117-118` | 状态用字符串字面量比较（`"unknown"`、`"not_restricted"`、`"matched"`、`"compliant"`、`"over_limit"`），而 `scope.py:28-31`、`price.py:33-41` 已有常量；改一次状态名，覆盖率会静默算错且 ruff/测试都拦不住 | `from .scope import SCOPE_*` / `.price import PRICE_*`，或直接复用 `ScopeEvaluation.determined` / `PriceEvaluation.determined` 属性（现成的 `determined` 在 gate 里一个都没用上） |
| R4-S10 | `cost/price.py:217-227` | `spec_mismatch` 在闸门一路径上不可达：`query_catalog` 已保证 `entry.spec == 明细 spec` 才算精确命中（`query.py:171`），进 `evaluate_price` 后必然相等——测试是直连 `evaluate_price` 传不同 spec 才覆盖到的 | 二选一：把比较对象改成**价格标准行对应规格**（`PriceStandard` 目前没有 spec 维度，说明季度价可能挂整盒），或删掉该态并在 `gate.py` 注释里写明"规格一致性由 1.4 命中条件保证"，别让一个入口永不触发的态充当安全网 |

## 四、待确认（可能是设计取舍）

| 编号 | 文件:行 | 你的疑问 | 两种可能改法 |
| --- | --- | --- | --- |
| R4-Q1 | `cost/gate.py:116-122` | 覆盖率口径：`over_limit` / `not_matched` 都算"已判定"因而算覆盖（`test_cost_gate.py:70` 把它钉成期望）。按 PRD「已核 X / 共 Y / 未判定 Z」的"已核"语义这是对的，但对外只有一个 `covered_lines`，很容易被读成"核过且没问题"（R3-Q2 已提过一次，本轮叠加 R4-B2 后更危险：探针里凭空造线索的那条也计入 `covered=1/1`） | ①保持现口径，另出 `clean_lines`（已判定且无该条线索）与 `clue_lines`，三层一起报；②把 covered 改名 `determined_lines`，"覆盖"一词留给"核对完成且无线索" |
| R4-Q2 | `models/catalog.py:145-148` | `price_standard` 唯一键是 `(catalog_entry_id, price_version, region_code)`，**不含生效区间**——意味着同一季度内调价只能用新行覆盖旧行（即 R4-B6 的根因），而 `effective_from/to` 两列又暗示允许分时段多行；结果 `PRICE_AMBIGUOUS` 在真实数据下几乎不可达（同优先级不可能两行），这个守卫是空的。seed 里阿莫西林 2026Q1（01-01~12-31）与 2026Q2（07-01~12-31）区间重叠，任何 7 月后的就诊都会被判"价格版本多义"→ 未判定，示例数据本身就埋了这个雷 | ①唯一键加 `effective_from`，允许分时段多行，判定侧真的按 ambiguous/最新生效行处理（并把 seed 的 2026Q1 改成 01-01~06-30）；②保持唯一键，明写"一版一地区一行，调价必须换价格版本"，导入侧据此校验重叠并拒绝，同时删掉不可达的 ambiguous 分支 |
| R4-Q3 | `cost/scope.py:52-57` | 要素词典是**闭集且无维护入口**（任务书 A2/A1）：全部来自诊断映射的 `scope_tags`，没有人工补充口、没有省份/版本维度、没有覆盖率反馈。若医院只登记 5 个病种，其余限定条款一律 `unknown`——1.6 的实际价值面有多大、谁为词典负责，代码和文档都没回答 | ①加"候选要素待登记"出口：条款文本里出现但词典未命中的片段（切词后的 Top-N）落进待办池（复用 `mapping_backlog` 形态），人工确认后写入词典；②明确 1.6 只在词典覆盖范围内出结论，并在进度文档里给"词典覆盖率"作为 1.6 的前置指标，别让人以为 unknown 是安全兜底 |
| R4-Q4 | `cost/price.py:195-214` | 单位/规格不可比一律未判定——方向我认同（比"按最小单位折算"诚实），但这是**数据治理问题**，现在只体现为覆盖率计数，治理侧看不到积压（任务书 B2） | ①新增 `price_backlog`（与 `mapping_backlog` 并列），逐条落"明细单位 vs 目录单位"差异清单，含 `unit_mismatch`/`spec_mismatch`/`missing_price`；②不加清单，但在 PRD/进度文档里写明"单位口径由 1.11 数据治理专项处理"，避免这条被默认"系统已兜住" |
| R4-Q5 | `cost/gate.py:99-111` | 目录版本与价格版本是两条独立时间轴：闸门一只校验"价格行落在就诊日期生效区间内"，从不校验价格版本与目录版本是否相配。2026 版目录配 2025Q4 价格现在会被正常判超限（任务书 B6），而这恰是"用了过期支付标准"最常见的形态 | ①在 `VersionKey` 上比对目录版本年度与价格版本年度，不一致时出降级标记（`degraded_flags += 价格版本与目录版本跨年度`），判定继续但线索 detail 留痕；②确认"价格与目录本就独立换版、跨年度合法"，那就在 `price.py` 顶部注释写清并加一条正向用例 |
| R4-Q6 | `cost/scope.py:33-34`、`cost/price.py:43-44`、`coding/review.py:30-31` | 三类线索的 `rule_code` / `category` 都是各文件硬编码常量（任务书 C9）。接 1.13 规则台账时编号必然要改（台账里 `LOCAL-{统筹区}-{年份}-{序号}`），届时三处散改 + 断言里的字符串全崩；PRD 还要求"分类只能来自受控枚举" | ①现在就把 5 类 category 与 rule_code 收进一个 `cost/rules.py` 常量表（含 `category → rule_code` 映射 + 断言"不得越表"），1.13 只换查表实现；②等 1.13 再改，但在进度文档里登记这笔已知返工 |

## 五、验证与复现命令

```bash
cd "D:/桌面/AIagent_project/医疗项目/.worktrees/评审"

# 全量：ruff + pytest(104) + 冒烟（verify.ps1 在本机被执行策略拦，走 sh 版）
PYTHON="C:/Users/DELL/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe" \
  bash scripts/verify.sh

# 单块
.venv/Scripts/python.exe -m pytest medgate/tests/test_cost_scope.py medgate/tests/test_cost_price.py medgate/tests/test_cost_gate.py

# 取证探针（R4-B1~B8 / S5 / S6 的实测输出，脚本在 %TEMP%/medgate_r4_probe/probe.py，未入仓库）
.venv/Scripts/python.exe "C:/Users/DELL/AppData/Local/Temp/medgate_r4_probe/probe.py"
```

探针关键输出（原样摘录）：

```
P1  query_catalog 权威限价=0.3000  gate 传入 region_codes=('江西','南昌','CN')
    按 gate 顺序 → compliant limit=0.4200 / 按权威顺序 → over_limit limit=0.3000
    run_cost_gate → price_state=compliant clues=[]
P2  diagnoses=[] → state=not_matched clue=有；整件无诊断 run_cost_gate → clues=[('支付范围不符',0.85)] covered=1/1
    病例只给 ICD=E11.900 → state=not_matched
P3  条款"心力衰竭且房颤"+病例只有心衰 → matched；"2型糖尿病合并肾病"+病例只有2型糖尿病 → matched
P4  要素词典=['2型糖尿病','呼吸道感染','心力衰竭','房颤','糖尿病','肺炎']（全库、无日期过滤）
P5  已废止行标签「肝炎」→ matched=['肝炎']；现行行标签「肝硬化」→ 命中=[]
P6  新价格行挂到 目录版本=省版-2026（报告 inserted=1, issues=0）
P7  同键两行 → updated=2、异常=[]，库内只剩 60.00；2026-03-14 单价 50 → compliant
P8  目录 not_found → clues 只有 ('编码不符','COST-CODE-004')，无「目录不符」
P9  from medgate.cost import PRICE_AMBIGUOUS → ImportError
P10 0.42005→落库0.4200→判超限；0.42015→落库0.4202→判合规
P11 -0.01 → compliant
```

## 六、做得好的地方

- **"只有一种状态能出结论"的纪律在 1.6/1.7 里是真的落地的**，而且注释写的是理由不是结论：`scope.py:13-14` 把"不知道 ≠ 不符合"讲清了，`price.py:16-18` 关于"目录支付标准挂最小规格单位、明细可能记整盒价"的说明是本轮最有价值的一段——盒价 vs 粒价不判超限这个取舍，比任何"自动折算"都诚实，探针 P1 也说明它确实挡住了误判方向。
- **`_to_decimal` 刻意不量化明细单价**（`price.py:96-107`）并把"量化会吃掉真超限"写进注释——方向选对了，剩下的只是存储侧对称问题（R4-S5）。
- **闸门一没有把未判定当通过**：`gate.py:6-9` 的口径注释、`coverage["reasons"]` 的原因分布、`assert_resolved` 在入口再挡一次（`gate.py:53`，R3-B5 的一致性做到了）；`test_cost_gate.py:80-106` 把"未判定算未覆盖、且不得出现支付范围不符线索"钉成了断言，这是本轮最有价值的两条测试。
- **第 2/3 轮的修复基本在根因上**：`_entries_of` 补了条目级生效区间（R3-B1）、`_with_limit_price` 把价格行区间与属地优先级都纳入筛选并多义降级（R2-B2 / R3-B2）、`resolve_alias` 不再静默取第一条（R3-B3）、`run_cost_gate`/`review_fee_lines` 双入口都过 `assert_resolved`（R3-B5）——本轮 1.7 的问题正是"同一规则又实现了一份"（R4-B1），不是旧修复回退。
- **冒烟一入库就扩了断言**（价格 12 条、闸门 3/3、线索 1 类），且断的是行为数字不是退出码；`fee_case_sample.json` 用地高辛做"或"型条款样本，正好把误拒方向暴露成了一条真线索。
- **seed 刻意留异常样本**的做法延续到了价格表（2026Q2 季度调价），虽然它同时暴露了 R4-Q2 的重叠问题——但那是好数据换来的好问题。
