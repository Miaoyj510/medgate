# 评审报告 · MedGate 第 5 轮（增量 1.8 + 第 4 轮整改复核）

- **评审范围**
  - ① 增量 1.8：`medgate/src/medgate/models/drug_label.py`、`drugs/importer.py`、`drugs/review.py`、`drugs/__init__.py`、`cost/codes.py`、`seed/drug_labels_sample.csv`、`seed/prescription_case_sample.json`、`tests/test_drugs.py`
  - ② 第 4 轮整改：`catalog/version.py`（`canonical_region_codes` / `pick_price_standard`）、`catalog/importer.py`（`import_scope_elements` / `import_price_standards`）、`catalog/query.py`、`models/scope.py`、`models/catalog.py`、`cost/{scope,price,gate,codes}.py`、`cli.py`、`tests/test_review_round4_fixes.py`
- **评审提交**：`9117da0`（含实现提交 `0a5bdf0`）；`main` 另多一个 docs 提交 `fc4822e`（只改 `开发进度.md` 2 行，不在评审范围）
- **验证方式与结果**：`PYTHON=<py3.12> bash scripts/verify.sh` → ruff `All checks passed!` → pytest **131 passed** → 冒烟「要素词典 10 条、说明书 5 条、用药侧 3 张处方（已核 3、带线索 3）」→ `全部通过。`（`verify.ps1` 本机仍被执行策略拦，按约定走 sh 版）
- **取证方式**：仓库外只读探针（`%TEMP%/medgate_r5_probe/probe5.py`、`probe5b.py`），标「探针」处均为实测输出

## 一、结论（一句话）

第 4 轮的 8 个阻断项**确实修在根上**（属地优先级、要素编码化、价格键纪律、目录不符线索、CLI 兜底都能在探针里验到闭环），但 1.8 把上一轮刚刚纠正过的老毛病**原样带进了闸门二**：说明书查找靠"取第一条"、剂型维度缺失导致整行覆盖、过敏史或关键词缺失就判"禁忌无问题"并计入覆盖——**闸门二目前报出的"已核完且无线索"里，五类判定线实际只跑了一到两类**，故仍需修改后合并。

## 二、阻断项（必须改才能合并）

| 编号 | 文件:行 | 问题 | 为什么是问题（触发条件） | 建议改法 |
| --- | --- | --- | --- | --- |
| R5-B1 | `medgate/src/medgate/drugs/review.py:141-162`（配合 `:247` 覆盖率） | **配伍禁忌没有"未判定"态**：`hit_allergens` 为空就 `states["contraindication"]="ok"`。而"为空"有四种完全不同的原因——① 上游没传过敏史（`allergies=[]`）；② 说明书 `allergen_keywords` 列没填；③ 关键词填了但禁忌文本里不含该词（`kw in contra_text` 这一条把 ②③ 又耦合起来）；④ 真的命中了禁忌。四种里只有④是判定结果，其余三种是数据缺失，却统统记成 `ok` | 探针（阿托伐他汀，`allergies=[]`、`diagnoses=[]`）→ `states={'label':'ok','contraindication':'ok','dose':'ok','indication':'unknown'}`、`covered=True`、`clean=True`、`clues=[]`——**一条只核对了剂量一项的处方，被报成"已核完且无线索"**。这正是第 4 轮 R4-B2 的同一根因（"没有数据"当成"结论"），在同一个提交里刚于 `cost/scope.py:272-280` 修掉，1.8 又复发。禁忌是闸门二唯一会直接伤患者的判定线，静默放过的代价最高 | `contraindication` 改四态：`hit` / `ok`（有过敏史且有关键词、确认无交集）/ `no_allergy_data`（过敏史缺失）/ `no_keywords`（说明书关键词缺失，后者同时进 `governance_backlog`）。后两态**不得算 covered**，并在 `undetermined_reasons` 里写明；覆盖率口径改为"参与判定的判定线都有结论"（见 R5-Q5） |
| R5-B2 | `drugs/review.py:76-86`（`find_label`） | 说明书选取**三处都在"取第一条"**：① `valid[0]` / `exact[0]` 都没有 `ORDER BY`，同 `(通用名,规格)` 多版本且生效区间重叠时任取；② 处方 `spec` 在说明书里没有对应行时**静默回落到别的规格**（`exact` 为空 → `return valid[0]`），既不报未判定也不记原因；③ `spec=None` 时直接取任意规格 | 探针①：二甲双胍 v1（max 2000）与 v2（max 2500）区间完全重叠 → `find_label` 返回 **v1**，`dose=2200` 判「剂量异常」0.95 线索，而按现行 v2 应合规 → 凭空造出一条会打扰医师的用药违规；`import_drug_labels` 报告 `issues=[]`，重叠在导入层完全不可见（唯一键是 `(通用名,规格,版本)`，不禁止区间重叠）。探针②：处方 `spec="0.125mg"`（说明书只有 0.25mg）→ 返回 0.25mg 那版，`dose=0.5` 判 `ok` 且 `covered=True`，reasons 里没有任何"规格不匹配"——**规格不同意味着单片含量不同，日剂量上限根本不是一个量**。与本项目已四次裁决的"不得静默取第一条"（R3-B3、R4-B5、本轮 R4-B6 修复）同一类 | ① 选取必须确定：按 `effective_from` 降序 + `version` 次键，且**同一日命中多版 → 判未判定**（说明书版本歧义），同时导入层对同品种区间重叠报 warning/error（对齐本轮 `import_price_standards` 的 overlap 检查）；② `spec` 给定却无精确匹配时**不得回落**，返回 `label_state="spec_unmatched"` → 未判定 + 进 `governance_backlog`；③ `spec=None` 时若该通用名有多规格说明书 → 未判定 |
| R5-B3 | `models/drug_label.py:26-33`、`drugs/importer.py:39-46,66-72` | `drug_label` **没有剂型列**，唯一键 `(generic_name, spec, version)` 也不含剂型；CSV 里却有「剂型」列，导入时被丢弃。而目录主键是 `(目录版本,通用名,剂型,规格)` | 探针：先导种子（阿莫西林胶囊 / 胶囊 / 0.25g / v1，max 3000、禁忌"对青霉素类药物过敏者"），再导入一份同名同规格但**剂型=片剂**的说明书 → 报告 `updated=1、issues=[]`，库里那一行变成 `max=4000.0000` 且禁忌文本被整行换掉，**剂型信息彻底丢失、两条业务事实互相覆盖**。同名同规格不同剂型在真实目录里很常见（缓释片/普通片、胶囊/片），后果是剂量上限与禁忌都取错版本。`开发进度.md:271` 还写着本表含"剂型"列——文档与模型不一致 | 模型加 `dosage_form` 列并纳入唯一键（与 `uq_catalog_entry` 对齐）；导入时剂型必填或从目录条目反查校验；对"同名同规格不同剂型命中同一行"的情况，在没有剂型列之前必须先报 error 而不是静默 update（参照本轮 `import_price_standards` 的 duplicate 处理） |
| R5-B4 | `drugs/review.py:114,177` ＋ `seed/prescription_case_sample.json` | `dose` 字段语义未定义，代码直接当**日总量**与 `max_dose_per_day` 比；处方结构里没有频次/疗程/给药途径，模型也没有，因此**无法**从单次推出日总量 | 种子文件自己就两种语义混用：二甲双胍 `dose=500`（说明书原文"起始 0.5g 每日一次"→ 这是**单次**）与阿莫西林 `dose=1500`（"一次 0.5g，一日 3 次"→ 这是**日总量**）。探针：地高辛 `dose=0.25` → `ok`，而真实用法 0.25mg×4 次/日=1mg 早已超过 0.5mg/日上限 → **漏判**；反过来若上游统一给单次剂量，二甲双胍 `dose=2500` 那种日总量写法又会被当成单次误判超限。剂量是闸门二最硬的判定线，语义歧义直接决定结论方向 | ① 处方结构显式加 `dose_basis`（`single` / `daily`）与 `frequency`，缺 `dose_basis` 时判未判定（不猜）；② 只有 `daily` 才与 `max_dose_per_day` 比，`single` 则需说明书另有单次上限字段才能判；③ seed 与 `开发进度.md` 的判定表把语义写清，`test_drugs.py:78` 的用例改成显式带 `dose_basis` |
| R5-B5 | `drugs/review.py:76-81,121`（名称解析） | 闸门二**不复用 1.4 的名称归一/别名表**，`find_label` 直接 `DrugLabel.generic_name == name` 精确比对；而闸门一同一个名称会走 `resolve_alias` 命中目录 | 探针：别名表里的商品名「阿莫仙」→ 闸门一 `query_catalog` 得 `match_type=exact、通用名=阿莫西林胶囊`；闸门二对同一名称 → `states={'label':'missing'}`、`covered=False`、**出「说明书缺失」线索**。同一份审核结果里，费用侧认为这个药在目录内、用药侧却说"没有说明书"，且后者还会作为线索进入临床端待办。任何用商品名/院内名开立的处方都会整批落到"说明书缺失" | 判定入口统一走 1.4：先用 `resolve_alias`/`query_catalog` 归一到通用名（并带上剂型规格），再查说明书；归一不唯一时按"名称归一不唯一"未判定（与 `query.py:179-184` 同口径），而不是判说明书缺失 |
| R5-B6 | `cost/scope.py:282-284`、`models/scope.py:33`（`parent_code`） | 第 4 轮 R4-B3 要求"要素是有身份的编码对象、父要素决定取哪些要素"，实现建了 `parent_code` 并由导入器写入，**但比对只用编码集合相等**，父子关系完全不参与判定（`grep parent_code` 全仓仅 `importer.py:721,728` 与模型定义三处） | 探针（干净场景，病例不带 local_code）：条款"限用于 **糖尿病**患者"（required=`E-DM-DM`）+ 病例诊断"2型糖尿病"（case=`E-DM-2TYPE`）→ `state=not_matched` 并出「支付范围不符」线索——而词典里明确记着 `E-DM-2TYPE.parent_code=E-DM-DM`。真实目录条款大量写大类（"糖尿病患者""呼吸道感染患者"），病例写具体子型是常态，这条会**批量产生误拒线索**，正是本轮最想避免的方向。同理"限用于 呼吸道感染患者"+ 病例"肺炎" → 判不符（词典没建这层父子，属治理缺口，但代码也没给治理出口） | 判定用祖先闭包：`case_codes` 扩展为"命中要素 + 其所有父要素"（或 required 侧展开为"自身 + 所有子孙"，按条款语义选一侧），使父条款被子要素满足；`parent_code` 缺失/成环时判未判定并进 `governance_backlog`（要素词典待治理），别退化成"不符" |

## 三、建议项（可以改，不阻塞）

| 编号 | 文件:行 | 问题 | 建议 |
| --- | --- | --- | --- |
| R5-S1 | `drugs/review.py:51,298-302` | `DrugReviewResult.governance_backlog` 字段声明了但**没有任何写入**（探针返回 `()`）；同一轮 `cost/gate.py:148-155` 已把"单位/规格不可比"送进闸门一的治理待办。剂量单位不可比在闸门二只进 `reasons` 计数 | 把三类治理问题写进去：说明书缺失（按品种去重）、剂量单位/规格不可比、适应症要素未登记；结构与 `gate.governance_backlog` 一致（`{name, spec, reason, detail, hint}`） |
| R5-S2 | `drugs/review.py:195-206,278-283` | 黑框警告（提示类，0.8）与剂量异常（违规类，0.95）混在同一个 `clues` 列表和同一个 `clued_prescriptions` 计数里。探针跑 seed 案件：`clued=3/3、clean=0`，其中 #0 只有「配伍禁忌+说明书提示」、#2 只有「适应症候选越界 0.5」 | 拆 `violation_clues` / `advisory_clues` / `candidate_clues` 三组计数与分组返回（PRD FR-DRUG-04 要"显著提示"，但"有线索处方数"这个指标被提示稀释后不能再用于评估处方质量） |
| R5-S3 | `drugs/review.py:135-138,248-251` | 处方结果与线索都**没有处方标识**：返回键只有 `name/spec/states/clues/covered`，`detail` 里也没有。探针：seed 前两张都是"二甲双胍缓释片 0.5g"，输出完全同形，无法知道哪根线索属于哪张处方（`gate.py:75` 有 `line_ref`） | 加 `rx_ref`（缺省 `RX{index}`），线索 detail 同步带上；与费用侧 `line_ref` 同一套规则，便于 1.10 跨闸门合并 |
| R5-S4 | `drugs/review.py:153,182,200,229` | 线索 `quote` 一律 `[:200]` 截断。剂量线索的 quote 是 `dosage_text[:200]`——"每日最大剂量"这句话是否落在前 200 字里全凭运气（种子刚好落在前面） | 按关键词定位截窗（含"每日/最大/不超过/禁用于"的句子 ± 上下文），并在 detail 里记截窗偏移；PRD HB-4 的"原文"要能支撑结论，不是能过非空校验 |
| R5-S5 | `drugs/importer.py:56-60,48-49` | 导入校验不足（任务书 A6 逐条实测）：**生效区间倒置**（2026-12-31~2026-01-01）照常入库、`issues=[]`，问题只在判定端表现为"说明书缺失"；**缺每日最大剂量/剂量单位**（种子里的干扰素就是）不告警，后果是该品种每张处方永远 `dose=unknown`；剂量单位写"毫克"也不告警（见 R5-Q2）。另外 `_flat` 不走 `FIELD_ALIASES`，表头别名（"规格型号""药品名称"）直接读不到 | 补倒置校验（对齐 `importer.py:308-310`）；`max_dose_per_day` 与 `dose_unit` 缺任一时报 warning 并写明"该品种剂量判定将全部未判定"；单位做大小写/全半角归一 + 白名单；表头走 `FIELD_ALIASES` |
| R5-S6 | `cost/codes.py:18-25` vs `cost/price.py:43-44`、`coding/review.py:27-31` | R4-Q6 的"类别与规则号集中管理"只做了一半：`price.py` 与 `coding/review.py` 仍各自定义同名常量（值相同、两处定义），判定层用的是自带那份（`price.py:212-213`），于是 `codes.LIMIT_OVER / CODE_INVALID / INFO_MISSING / RULE_CODE / RULE_INFO` 实际无人引用 | 让 `price.py`、`coding/review.py` 改从 `codes` 导入并删除本地定义；`codes.py` 里再加一句断言或测试，确保"类别全集"与台账枚举同源（否则 1.13 接台账时还是要扫五个文件） |
| R5-S7 | `coding/review.py:98`、`cost/scope.py:96`、`drugs/review.py:62` | `_valid_at` 现在有**三份**实现；`load_elements()` 在 `evaluate_scope:230`、`case_elements:156`、`drugs/review.py:213` 各调一次 → 每张处方/每条明细至少 3 次 `scope_element` 全表扫，R4-S7 提的 N+1 未处理且被 1.8 放大 | 抽 `medgate/common/time.py`（或 `models/base` 附近）一份 `_valid_at`；要素词典与诊断映射在批处理入口各加载一次并传下去（`run_cost_gate` / `review_prescriptions` 开头） |
| R5-S8 | `cost/gate.py:112,130,162,166-167` | 仍用字符串字面量比较状态（`"unknown"`、`"compliant"`、`"over_limit"`），而 `SCOPE_*`/`PRICE_*` 常量都在（R4-S9 残留）；并且 `:166` 的 `not line_reasons` 守卫是**死代码**——`scope_state=="unknown"` 的两条来源都已在 `:109`（目录未命中）或 `:125`（scope 未判定）追加过原因 | 统一用常量或直接用 `ScopeEvaluation.determined` / `PriceEvaluation.determined`；删掉死分支，改为"该条明细无任何原因却未覆盖"时兜底填 `"未判定（原因缺失）"`，这种兜底才有诊断价值 |
| R5-S9 | `cost/price.py:5-14`、`开发进度.md:271` | 文档/注释口径：`price.py` 仍写「八种状态」（实为 9，含 `ambiguous`）；`开发进度.md` 写 `drug_label` 表含「剂型」列（模型没有，见 R5-B3）、写导入器有"生效区间校验"（只有解析、无倒置校验，见 R5-S5）。同类问题连续第五轮（R1-S11 / R2-S9 / R3-S11 / R4-S8） | 注释与进度文档按实现改写；建议把"用例条数 / 表字段 / 校验清单"从手写表格改成由 `scripts/smoke_catalog.py` 打印后拷贝，杜绝再次漂移 |
| R5-S10 | `cost/codes.py:30,38` | `DRUG_INTERACTION` / `RULE_INTERACTION` 定义了但全仓无引用（1.9 预留），`CODE_AMBIGUOUS` 同样无引用；读者会以为相互作用已判定 | 在常量旁标 `# 预留：增量 1.9 启用，当前不产出该类别线索`，并在 `codes.py` 顶部区分"已启用/预留"两段；`interaction_text` 已在库不判定这点 `开发进度.md` 写了，代码侧 `drugs/review.py` 里也值得留一行注释 |
| R5-S11 | `cost/price.py:113`、`catalog/version.py:303,317-319` | `evaluate_price(catalog_version=None)` 默认**不加目录版本过滤**——即跨目录版本取价；`pick_price_standard` 同样只在非空时过滤。`entry` 自身就带 `catalog_version`，正确值不需要调用方提供。`test_cost_price.py:67-76` 本轮未跟进这个新形参（该文件 diff=0），等于这条修复没有测试覆盖 | 直接 `catalog_version=entry.catalog_version`（或把形参改成必填），`pick_price_standard` 里删掉可选分支；`test_cost_price.py` 的 fixture 补传并加一条"2026 目录配 2025Q4 价格 → 不匹配 → 未判定"的用例（同时覆盖 R4-Q5） |

## 四、待确认（可能是设计取舍）

| 编号 | 文件:行 | 你的疑问 | 两种可能改法 |
| --- | --- | --- | --- |
| R5-Q1 | `drugs/review.py:122-138` | 说明书缺失**既出线索又算未覆盖**（任务书 A5）。没建说明书库的机构，每张处方一根「说明书缺失」（置信度 0.4），线索集被自身数据缺口淹没，而"数据没到位"和"处方有问题"在同一个列表里同权呈现。PRD 的线索分类枚举里也没有这一类 | ① 不出线索，只进 `governance_backlog` + 覆盖率原因（与 R4-Q4 对闸门的处理一致），界面单独一栏"数据缺口"；② 保留线索但**按品种去重**（一药一条，不是一方一条）并打 `advisory` 标记，同时给机构侧一个"说明书覆盖率"指标代替线索数 |
| R5-Q2 | `drugs/review.py:174-176` | 单位一律不折算（任务书 B7）。`"MG"`、`"毫克"` 这种**纯别名**与 `g↔mg` 这种**确定性换算**被同一规则挡掉：探针显示 `MG` / `毫克` / `mg/日` 全部 `dose=unknown` → 覆盖率直接塌。别名归一是零风险的，不该和换算混在一起拒绝 | ① 导入层做别名归一（大小写/全半角/中英对照表），判定层只拒绝真正的换算（`mg` vs `g`、`支` vs `盒`），并把被拒绝的单位对写进 `governance_backlog`；② 若临床口径要求"单位必须逐字一致"，那就让导入侧直接拒绝非白名单单位（`mg/g/ml/…`），把问题挡在数据入口而不是判定端 |
| R5-Q3 | `seed/prescription_case_sample.json` | 剂量语义（R5-B4）到底是"上游只给日总量"还是"给单次+频次"？这决定 `drug_label` 要不要再加单次上限、以及 1.8 的判定线定义 | ① 约定 `dose` 恒为日总量，缺 `dose_basis="daily"` 标记即未判定，seed 与文档同步改写；② 加 `dose + frequency + duration`，日总量由系统算（但换算规则属临床口径，需要药师评审）——两种都要改 seed 与用例 |
| R5-Q4 | `drugs/review.py:121` 与 `cost/gate.py:74-158` | 两闸门对**同一个药**各出各的线索（限价不符 + 剂量异常 + 说明书提示），既不合并也不交叉校验（任务书 B13）。1.10 的编排层会做冲突检测，但判定层现在连"同一药品的多条线索"的共同键都没有（明细侧有 `line_ref`，处方侧没有，见 R5-S3） | ① 判定层先给每条线索补主体键（`subject_type/subject_ref`：明细号 / 处方号 / 通用名+规格），1.10 只做合并；② 现在不动，等 1.10 一起设计——但要在进度文档登记，否则 1.10 会发现两路输出无法对齐 |
| R5-Q5 | `drugs/review.py:247` | 覆盖率只认「说明书命中 + 剂量已判定」，禁忌与适应症未判定**不减覆盖**（任务书 B14）。这与 R5-B1 是同一枚硬币：现在 `covered` 的含义其实是"剂量这一条核完了"，但输出字段名叫 `covered_prescriptions`，读起来像"这张处方核完了" | ① `covered` 定义为"参与判定的判定线都有结论"，禁忌/适应症按 `no_allergy_data` 之类扣覆盖；② 保留现口径但把字段名改成 `dose_determined_prescriptions`，并加一张 per-check 覆盖矩阵（每条判定线各自 已核/未判定/命中） |
| R5-Q6 | `cost/codes.py:13`、`cost/gate.py:94` | 新增类别「目录待确认」（`CATALOG_CANDIDATE`）不在 PRD FR-COST-04 的五类枚举里（我理解是为了区分"候选集需人工"与"确实不在目录"）。受控枚举的口径变更需要先落 PRD/台账，否则 1.13 台账里没有这个类别的容身之处 | ① 保留，在 `codes.py` 标注"PRD 五类之外的受控扩展，需台账同步"；② 折回「目录不符」，用 `undetermined_reason` 区分（现在候选态线索的 `undetermined_reason=None`，见第五节 R4-B7 残留） |

## 五、第 4 轮 8 个阻断项复核结论

| 原编号 | 是否已解决 | 证据（file.py:行） | 残留问题 |
| --- | --- | --- | --- |
| R4-B1 属地优先级传反 | **已解决** | `catalog/version.py:285-296`（`canonical_region_codes` 返回 `region, province, CN`）、`:298-340`（`pick_price_standard` 唯一实现）、`cost/gate.py:64,140`、`catalog/query.py:287-293`；探针：`canonical=('南昌','江西','CN')` → 取南昌 0.30 → `run_cost_gate` 得 `over_limit`，与 `query_catalog` 限价一致 | 同一规则仍有**三份机制**并存：`version.py:120 _region_priority`（仍被 `_resolve_price_version:267` 使用，硬编码 2/1/0）、`canonical_region_codes`、`pick_price_standard.prio`。当前顺序一致，但仍是"三处各自维护同一优先级"（R5-S7 同源问题） |
| R4-B2 空诊断凭空造线索 | **已解决** | `cost/scope.py:262-280`（`ambiguous` / `not resolvable` → `SCOPE_UNKNOWN`）、`cost/gate.py:124-125`；探针：`diagnoses=[]`、`[{"name":"未登记的新病种"}]`、`[{"local_code":"DX9999"}]` 三种都 `state=unknown`、无线索；整件无诊断 → `covered=0/1`，原因写明"没有数据不等于不符合" | 同根因**在 1.8 复发**（R5-B1）：禁忌判 `ok`、说明书规格回落（R5-B2）。纪律没有被写成跨模块的公共件（如统一的"不可判定"出口），所以下一个模块又自己发明一遍 |
| R4-B3 要素是文本不是对象 | **部分解决** | 新建 `models/scope.py ScopeElement`（编码/名称/父要素/别名/生效区间）+ `catalog/importer.py:665-735 import_scope_elements`（文件内重复编码 → error）+ `cost/scope.py:116-145 match_elements`（最长匹配 + 占用）；探针：条款"2 型糖尿病"不再被宽标签「糖尿病」并列污染；病例只给诊断名也能经别名归一到编码 | ① **`parent_code` 不参与判定** → 条款写父、病例写子一律误拒（R5-B6）；② 明确写"或"的条款被 `scope.py:250` 判 `AND?` 未判定（探针："房颤或心力衰竭"/"房颤或者心力衰竭" → unknown）——OR 关系反而没有识别；③ `load_elements:107` 无 `ORDER BY`，同长度重叠命中时取谁取决于 DB 返回顺序（探针：两个要素都含「房颤」→ 取到 `E-AF-AF`，插入顺序反过来就是另一个）；④ 词典里同名/同别名跨要素没有导入校验 |
| R4-B4 诊断映射不看生效区间 | **已解决** | `cost/scope.py:96-101 _valid_at`、`:148-189`（`load_elements(day)` + 映射行按 `day` 过滤 + 多行 → `ambiguous` → unknown）；探针：已废止标签不再算命中；`evaluate_scope` 现在收 `version_key`（`:216`） | 仍是"每个模块自己实现一份 `_valid_at`"（三份，见 R5-S7）；`test_review_round4_fixes.py` 里没有 B3/B4 的编号用例（回归散在 `test_cost_scope.py:101-226`），追溯性弱一点 |
| R4-B5 价格文件缺目录版本 | **已解决** | `catalog/importer.py:801-806`（缺列 → error）、`:812-826`（命中 0 条 → error；`len(matched)>1` → error 并列出冲突目录版本）、`models/catalog.py:147-152`（`PriceStandard.catalog_version`）、seed 已补列；探针：老格式文件 `invalid=1、inserted=0`，报"价格文件缺少「目录版本」列" | ① **没有存量迁移路径**：升级后老价格文件整批导不进去，仓库里也没有补列脚本/文档（任务书 C17），建议给一个 `scripts/` 一次性加列工具或在 README 写清人工补列步骤；② 判定侧的 `catalog_version` 仍是可选形参，默认跨版本取价（R5-S11） |
| R4-B6 同键价格行静默覆盖 | **已解决** | `catalog/importer.py:830-837`（文件内同键 → error 保留首条）、`:871-884`（跨文件改价 → warning 写明旧值→新值）、唯一键含 `effective_from`（`models/catalog.py:148`）；探针：三行同键/重叠文件 → `inserted=1 updated=1 invalid=1` + duplicate error | **同一价格版本内的区间重叠不报**（overlap 检查限定 `price_version != 本行版本`，`:855-870`）：探针两条 2026Q1 行（01-01~06-30 与 03-01~12-31）双双入库、`issues=[]`，直到判定 `pick_price_standard` 才 `ambiguous=True` → 未判定。方向是安全的，但数据质量问题在导入层看不见（与本项要解决的"治理可见性"目标不符） |
| R4-B7 闸门一缺「目录不符」线索 | **已解决** | `cost/gate.py:88-109`（`CATALOG_NOT_FOUND` / `CATALOG_CANDIDATE` 线索 + 候选集进 detail）、`codes.py:12-13,22`；探针：3 条目录查不到的明细 → 3 条「目录不符」线索、`reasons` 有逐条原因、`undetermined_lines=3` | ① 候选态线索的 `undetermined_reason=None`（`gate.py:102`），而它其实未判定——四要素里的"未判定原因"该填；② 同一品种多条明细会重复出同一根线索（探针 3 条 = 3 根），界面侧需要按品种聚合；③ 新类别未与 PRD 五类对齐（R5-Q6） |
| R4-B8 CLI 兜底示例参保地/日期 | **已解决** | `cli.py:133-138`、`:176-182`（缺 `region`/`service_date` 直接报错返回 1），新增 `import-scope-elements` / `import-labels` / `review-prescriptions` 三个入口 | ① 两个命令里同样的 6 行校验与错误文案复制了两遍（建议抽 `_require_case_identity()`）；② 任务书 C19 问的体验问题：现在缺参只有一句报错，没有 `--dry-run` 或示例命令提示，建议 `--help` epilogue 给一条可直接粘贴的示例（seed 路径已有，只是没串起来） |
| R4-Q1 / Q4 / Q5 / Q6 | Q1 **已解决**（`gate.py:170-201` 三栏 covered/clean/clued，探针可见）；Q4 **部分**（闸门一有 `governance_backlog`，闸门二字段空转 R5-S1）；Q5 **已解决**（`pick_price_standard` 按 `catalog_version` 过滤 + seed 价格版本区间不再重叠）；Q6 **部分**（`codes.py` 建了，但 `price.py:43-44`、`coding/review.py:27-31` 仍是本地常量，R5-S6） | 见左 | 见左 |

## 六、验证与复现命令

```bash
cd "D:/桌面/AIagent_project/医疗项目/.worktrees/评审"

# 全量：ruff + pytest(131) + 冒烟（verify.ps1 本机被执行策略拦，走 sh 版）
PYTHON="C:/Users/DELL/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe" \
  bash scripts/verify.sh

# 分块
.venv/Scripts/python.exe -m pytest medgate/tests/test_drugs.py -q
.venv/Scripts/python.exe -m pytest medgate/tests/test_review_round4_fixes.py -q

# 取证探针（R5-B1~B6 / S1 / S11 / 第五节各条的实测输出；脚本在仓库外，未入库）
.venv/Scripts/python.exe "C:/Users/DELL/AppData/Local/Temp/medgate_r5_probe/probe5.py"
.venv/Scripts/python.exe "C:/Users/DELL/AppData/Local/Temp/medgate_r5_probe/probe5b.py"

# 只看某条：说明书版本重叠 → 取旧版并误判剂量异常
#   probe5.py 的 Q1 段 / probe5b.py 的第 4 段（dose=2200 → over）
```

探针关键输出（原样摘录）：

```
Q1  find_label(v1 max0.5 / v2 max1.0 区间重叠) → v1；dose=0.75 → states dose=over，clues=['剂量异常']
Q2  find_label(spec='0.125mg') → 返回 spec=0.25mg 那版；dose=0.5 → dose=ok covered=True（无规格不符记录）
Q3  allergies=[] → contraindication=ok covered=True reasons=[]
    关键词为空 + 有过敏史 → contraindication=ok covered=True clues=[]
Q4  地高辛 dose=0.25 → ok（0.25×4/日=1mg > 0.5 上限，漏判）；dose=1.0 → over
Q5  dose_unit=MG / 毫克 / mg/日 → 全部 unknown、covered=False
Q6  coverage={total 3, covered 3, clean 0, clued 3}；#0 [('配伍禁忌',0.9),('说明书提示',0.8)]
    #2 [('适应症候选越界',0.5)]；governance_backlog=()
Q7  倒置区间/缺剂量/缺单位 → inserted=4 issues=[]；倒置那份判定为 label=missing
B3  「限用于 糖尿病患者」+ 病例「2型糖尿病」→ not_matched 线索=有（parent_code 入库未用）
    「限用于 房颤或心力衰竭患者」→ unknown relation=AND?
B1  canonical=('南昌','江西','CN')；pick→南昌0.30；gate→over_limit；query 限价一致=True
B6  同键同日 → duplicate error；同版本区间重叠 → 两条入库、issues=[]、判定 ambiguous=True
B5  老格式（无目录版本列）→ invalid=1 inserted=0
B7  3 条目录未命中 → 3 根「目录不符」线索
标签覆盖清点：test_drugs.py 10 条里反向断言（不该出线索时确实没出）只有 2 条（:96、:142）
```

## 七、做得好的地方

- **第 4 轮的整改不是打补丁，是收口**：`pick_price_standard` 把"价格版本 + 行生效区间 + 属地优先级 + 目录版本一致性 + 多义不取任意一条"合进一份实现，`query.py` 删掉了自己那份 60 行的选择逻辑（`query.py:279-311` 现在是调用方），并且在同一个提交里顺手把我列的 Q1/Q2/Q3/Q4/Q5 都做掉了。探针逐条复现"修前会错、修后正确"，这在四轮里是第一次。
- **要素词典化是对的方向**（`models/scope.py`、`import_scope_elements`）：R4-Q3 要的"人工维护入口"落了地，别名（`T2DM`、`高脂血症`/`血脂异常`）让 1.8 的适应症比对不再依赖诊断名逐字相等——这是本轮 1.6 最实的一步。
- **`import_price_standards` 的键纪律与目录导入对齐了**（文件内重复 error、跨文件改价 warning 写明旧值→新值），而且顺手把我 seed 里埋的 2026Q1/Q2 区间重叠改成了不重叠（`price_sample.csv` 首行注释还写明了"区间与 2026Q1 不重叠"）。
- **1.8 的三条纪律写在模块 docstring 里**（说明书缺失=未判定、单位不可比=未判定、适应症只出候选），`test_drugs.py:122` 还专门断言候选线索 `confidence<=0.5` 且带"需人工判定"——把"不越医师/药师的界"这件事变成了可测的东西。
- **黑框警告按「说明书提示」而不是违规类别处理**（`codes.py:32`、置信度 0.8），类别命名本身就在替临床端做语义降噪；`开发进度.md` 里那句"注意覆盖 ≠ 没问题"也是对的（虽然口径还差 R5-Q5）。
- **冒烟继续断行为数字**（要素 10 / 说明书 5 / 处方 3、已核 3、带线索 3），1.8 一入库就进了冒烟，不是只进单测。
