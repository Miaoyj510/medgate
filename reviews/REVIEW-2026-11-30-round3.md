# 评审报告 · MedGate 第 3 轮（增量 1.4 + 1.5）

- **评审范围**：① 增量 1.4 目录确定性查询（`catalog/query.py`、`tests/test_catalog_query.py`、`cli.py::query-catalog`）；② 增量 1.5 编码映射与编码有效性线索（`models/code_mapping.py`、`coding/importer.py`、`coding/review.py`、`tests/test_coding_review.py`、`seed/mappings_sample.csv`、`seed/fee_lines_sample.json`、`cli.py::import-mappings/review-codes`、`scripts/smoke_catalog.py`）。只评审代码与实现，不评审 PRD 口径与文档结构。
- **评审提交**：`c7d0df7`（含 `0ec8a1b` 增量 1.4、`59315c8` 增量 1.5），分支 `review/medgate-v1`。第 2 轮报告（增量 1.3）见 `reviews/REVIEW-2026-11-30-round2.md`（提交 `8e384ea` + `f232f1a`），**本轮与第 2 轮的交叉引用都标了编号**（如「R2-B2」= 第 2 轮阻断项 B2）。
- **验证方式与结果**：
  - `powershell -File scripts/verify.ps1` 需要 `-ExecutionPolicy Bypass`，被本会话权限拦截；改用**仓库自带的同源脚本** `bash scripts/verify.sh`（WORKFLOW.md 第 6 节明确「Windows 上由 Git Bash 执行」，CI 也只调它）：
    **ruff `All checks passed!` → pytest 71 collected 全过（`18+15+13+10+8+7`，与任务书预期 71 一致）→ 冒烟通过（目录 24→21/3/1；编码 11；别名 6；映射 12；费用编码核查 覆盖 2 / 未判定 2 / 待办 2；版本键 2026-03-14→NRDL-2025、2025-12-31→NRDL-2024、2023-06-01 阻断）→ 全部通过。**
  - 网络实测可用（清华镜像），已按 verify.sh 第 2 步重装依赖；评审 worktree 的 `.venv` 若是 B1 之前创建的旧环境，不重装直接跑 pytest 会假红一条（`ModuleNotFoundError: openpyxl`）。
  - 全部阻断项与多数建议项实机复现，脚本 `.testtmp/repro_round3.py`（未跟踪，产物落 `.testtmp/` 后自删），输出见第五节。
  - 退出码实测：`query-catalog` 命中 → 0、未命中/仅候选 → 1；`review-codes` 有未判定 → 1；两者在版本键未解析时 → 1 ✓。

## 一、结论（一句话）

**需修改后合并**——1.4/1.5 的骨架与纪律是对的（版本未解析不得查询、多映射不自动择一、不出支付结论、线索四要素齐形），但**「确定性」只在通用名匹配上成立，在区间/体系/别名三个维度上都失守**：目录查询完全不看条目自身的生效区间（已失效条目仍判「在目录内」）、限价在**没有价格版本时仍返回 `known` 且取无排序的第一行**（复现取到已废止的 9.99 而非现行 0.42）、别名归一在多条映射时**静默取 id 最小的一条**并自称「主用」（所谓主用判定恒真），1.5 则把 `code_system` 参数永远传 `None`（跨体系同码判「编码有效」）并把 CSV 的「医保名称」整列丢弃、拿院内名冒充标准名。

## 二、阻断项（必须改才能合并）

| 编号 | 文件:行 | 问题 | 为什么是问题（触发条件） | 建议改法 |
| --- | --- | --- | --- | --- |
| B1 | `medgate/src/medgate/catalog/query.py:213-220`（`_entries_of` 只按 `catalog_version + generic_name`）；`grep -n effective medgate/src/medgate/catalog/query.py` **命中 0** | 目录查询**不做条目级生效区间过滤**：`CatalogEntry.effective_from/effective_to`（`models/catalog.py:57-58`，导入器还专门校验过倒置）在查询路径上完全没被使用 | 已复现（第五节 R1）：某条目区间 2026-01-01~**2026-03-01**，就诊日期 2026-03-14，`query_catalog` 返回 `match_type=exact found=True`，未判定原因为 None。真实目录里「暂停执行 / 局部调出 / 协议到期」正是记在**行级**日期上（第 2 轮 Q2 已提出行级与版本级不一致的问题），于是**已失效条目被判「在目录内」**，1.6 支付范围与 1.7 限价都建立在这个命中上——该拦的没拦，且线索里版本三元组显示一切正常 | `_entries_of(session, catalog_version, generic_name, service_date)`：补 `CatalogEntry.effective_from <= day` 与 `or_(CatalogEntry.effective_to.is_(None), CatalogEntry.effective_to >= day)`；`day` 取 `version_key.service_date`（版本键里已有）。若行级日期刻意不作为判定依据，就必须把它从模型里删掉并写进文档——留着一个不参与筛选的生效日期，比没有更容易骗人 |
| B2 | `query.py:249-257`（`if price_version:` 为假时**连版本条件都不加**）、`:268-274`（`state="known"` + `rows[0]`） | 限价三态不完备：**没有价格版本时仍判 `known`**，并且多行命中时取**无排序的第一行**，既不看 `PriceStandard.effective_from/to`，也没有属地优先级 | 已复现（第五节 R3）：`price_version=None`（第 2 轮 R2-S2 的降级出口），库内两条价格行（`2025Q4/江西/9.99`，区间 2025 已废止；`2026Q1/CN/0.42`，现行）→ `limit_price_state="known"`、`limit_price="9.9900"`。**降级被伪装成已知**，且拿到的是过期限价 → HB-2「超限价」判定会按 9.99 放行一切。触发面：只要 `price_standard` 有历史版本行（换价是常态）就会发生；今天没暴雷只因为还没有任何导入器写 `price_standard`（第 2 轮 R2-B2 的根因） | ① `price_version` 为空 → 直接 `state="no_price_version"`（不得 known，这条是 R2-S2 要求的「降级出口必须可见」）；② 查询补价格行自身区间过滤；③ 按属地优先级（统筹区 > 省 > CN）与生效日期**排序后取唯一**，若同优先级仍多义 → `undetermined`，不许 `rows[0]` |
| B3 | `query.py:102-113`（`resolve_alias`）、`query.py:189-199`（`CatalogMatch(..., alias_used[0], alias_used[0])`） | 别名归一三个问题叠在一起：① 多条候选时**静默取一条**，docstring 说「把候选交给调用方」但函数签名只返回三元组，调用方拿不到候选；② 所谓「主用」判定 `r.alias_type in ("通用名","商品名","院内名")` **恒真**（导入器 `importer.py:504` 把缺省类型填成「通用名」），等价于取 `order_by(id)` 的第一条；③ `alias_type` 槽位被填成**别名文本**本身 | 已复现（第五节 R2）：同一院内名「复方制剂A」指向两个通用名 → `resolve_alias` 返回 `('阿莫西林克拉维酸钾片','片剂','875mg')`，`query_catalog` 直接 `exact` 命中该通用名，结果里**没有任何「归一不唯一」标记**；`to_dict()` 里 `via_alias = "复方制剂A:复方制剂A"`（property 只返回 name，所以 `test_alias_name_resolves_to_catalog_entry:94` 恰好测不到）。这就是第 2 轮 S1 的同类问题换到别名轴复发：不猜目录版本却猜了通用名，FR-CAT-06「归一失败返回候选集交人工确认」未落地 | ① `resolve_alias` 返回 `(generic, form, spec, candidates)`，`len(candidates) > 1` 时 `query_catalog` 走 `MATCH_CANDIDATE` 并给 reason「名称归一不唯一，需人工确认」；② 真的加「主用」概念（映射表加 `is_primary` 或在别名表上定序），否则删掉这段恒真判定；③ 第 4 个入参改传别名类型；把 `via_alias` 的 property 与 `to_dict` 统一成同一语义 |
| B4 | `medgate/src/medgate/coding/review.py:106-114`（`_lookup_code` 形参 `code_system`）、`:221` 与 `:239`（两个调用点**都传 `None`**） | 编码有效性核查跨编码体系误命中：`link.code_system` 明明在映射行里（`models/code_mapping.py:40`），查询却不带它 | 已复现（第五节 R4）：药品明细挂一个**只在「医用耗材」体系生效**的编码 `CL9999`（药品体系里该码 0 条）→ `covered=True`、无任何线索。PRD 9.7 四套映射的前提就是体系隔离，`code` 列在不同体系间重复是常态（如项目编码与耗材编码同数字）→ 把「编码不存在」判成「编码有效且已覆盖」，直接虚增覆盖率、漏掉真问题 | 调用点传体系：`_lookup_code(session, mapped_code, link.code_system, day)`；明细自带 `code` 时要求要素里带 `code_system`（缺失就判未判定，别猜）；同一 code 在多体系命中 → 出「编码体系歧义」线索并进待办池 |
| B5 | `review.py:129-141`（入口不校验版本键）、`:252`（间接经 `query_catalog` 抛错） | `review_fee_lines` **自己不检查** `version_key.resolved`，只在「明细有有效编码」这条支路上通过 `query.py:131-136` 间接抛 `VersionBlockedError` → 同一把未解析键产生**两种截然不同的行为** | 已复现（第五节 R10）：`resolved=False` 的键，① 无码明细 → 正常返回线索与覆盖率，`clues[0].version_triple == "UNRESOLVED"` 被固化进线索；② 有码明细 → 抛 `VersionBlockedError`，**整批中断且已算好的行结果随异常丢失**。CLI 挡住了（`cli.py:106-108` 先判 `key.resolved`），但库函数没有——1.6/1.7 与 FastAPI 服务侧都是直接调库函数，HB-1 在 1.5 的库入口是漏的 | 函数开头 `assert_resolved(version_key)`（`catalog/__init__.py` 已导出）；并把「线索的 version_triple 不得为 UNRESOLVED」做成断言或测试，防止任何调用方漏判 |
| B6 | `medgate/src/medgate/coding/importer.py:48-59`（只读了 9 个列，**没有 `医保名称`**）、`:119`（`icd_name=local_name`）、`:143`（`service_name=local_name`） | 映射 CSV 的「医保名称」列**整列被丢弃**，而模型里的「医保标准名」字段被填成**院内名称** | 已复现（第五节 R6）：CSV 给了 `医保名称=2型糖尿病`，导入后 `DiagnosisMapping.local_name='2型糖尿病（院内叫法）'` 且 `icd_name='2型糖尿病（院内叫法）'`——标准名槽位存的是院内叫法。种子文件该列**恰好全空**（`seed/mappings_sample.csv` 第 6 列无值），所以单测与冒烟全绿、看不出来。1.6 用 `icd_name` 比对限定支付范围时会拿院内叫法当 ICD 标准名，得出静默错误的结论；同理 `ServiceItemMapping.service_name` | 读 `row.get("医保名称")` 写 `icd_name`/`service_name`，取不到时置 `None`（**不要拿院内名顶包**）；顺带给 `_flat` 之后加一步「表头未识别列」告警——现在整列名写错（如「医保编码」写成「医保代码」）会静默导入空值，而 `report` 一切正常 |

## 三、建议项（可以改，不阻塞）

| 编号 | 文件:行 | 问题 | 建议 |
| --- | --- | --- | --- |
| S1 | `review.py:237-249` | 编码与名称一致性用 `code_row.name != name` **精确比较**。已复现（第五节 R5）：明细名 `阿莫西林胶囊 0.25g*24片`、院内商品名 `阿莫仙` 都被判「编码与名称不一致」→ `covered=False` 计入未判定。真实费用明细的名称几乎都是院内写法，这条会把覆盖率打到接近 0，用假未判定淹没真问题（任务书 B3 的答案：**会误伤**，且不止同通用名不同规格，凡是带规格后缀/商品名都误伤） | 比较前先归一：走别名表（`CatalogAlias`，含 `norm_key`）把明细名换成通用名再比；比不中再做去空白/全半角/去规格后缀的规范化比较；并把「名称不一致」与「编码无效」**分级**——前者是质量提示（可仍算 covered 但带线索），后者才是不判定 |
| S2 | `review.py:239` | 同一查询跑了两遍：`:221` 已取到 `entry`，`:239` 又 `_lookup_code(...)` 取 `code_row`（同参数、同结果） | 删掉重复查询，直接复用 `entry`；顺带把 `:252` 的目录查询结果（`cat`）缓存到「通用名 → 条目」字典，避免 N 条明细 N 次 select（1.6 批量核查会放大） |
| S3 | `review.py:251-265` | 甲乙类一致性用**明细原始名称**查目录（不是映射后的通用名，也没给 `spec`）：目录查不到 → `cat.entries` 为空 → **整条校验静默跳过**，既不记未判定也不给提示。任务书 B4 的答案：**应当显式记**；另外同通用名多规格时 `query_catalog` 返回候选集（`entries` 为空）→ 同样静默跳过，即该校验实际只在「明细名恰好等于通用名且该版本下唯一」时才生效 | 用映射后的通用名 + 规格查目录；`cat.match_type != MATCH_EXACT` 时输出一条「甲乙类一致性未判定（目录条目不唯一/未命中）」的降级线索或 degraded 标记，别让它无声消失 |
| S4 | `coding/importer.py:57` | 主用标记解析 `(row.get("主用映射") or "是") not in ("否","false","False","0")`。已复现（第五节 R6b）：`主用映射=FALSE` → 入库 `is_primary=True`；`不`/`N`/`no` 同样被当主用。同仓已有 `_parse_bool` 与 `TRUE_WORDS/FALSE_WORDS`（`catalog/importer.py:49-50`、`:242-252`）却没复用，同一份文件在目录侧与映射侧会有不同判定 | `from ..catalog.importer import _parse_bool`，`is_primary = _parse_bool(row.get("主用映射")) is not False`（缺省仍视为主用），并在无法识别时报 warning 而不是默认主用 |
| S5 | `coding/importer.py:71-76` | 只查「能否解析」，**不查生效/失效倒置**（目录侧 `catalog/importer.py:303-305` 有这条），也**没有任何字段长度校验**（`mapping_type` 24 / `local_code` 48 / `code_system` 32 / `code` 32 / `local_name` 128 / `source_ref` 256）。已复现（R6b）：`生效 2026-12-31 ~ 失效 2026-01-01` 正常入库（`invalid=0`），该映射在就诊日永远查不到 → 被判「映射缺失」而不是「数据错误」；40 字符的 `code`、30 字符的 `code_system` 照常入库，PostgreSQL 下整批失败 | 补 `eff_from > eff_to` 报 error；长度按模型列宽校验（与第 2 轮 S3/S5 同一根因——**这条纪律已在 `import_codes` 与新映射导入器上复发两次**，建议抽一个通用的 `validate_lengths(row, {...})` 共用） |
| S6 | `coding/importer.py:48-59`、`:82-107` | 映射类型与编码体系**不校验一致性**：`映射类型=药品` + `医保编码体系=ICD-10` 照收；`code_system` 也不在 `CODE_SYSTEMS` 白名单内（同第 2 轮 S3）；文件内同键重复行没有 seen 查重（靠 DB 命中走更新分支静默覆盖，同第 2 轮 S4 类） | 建 `MAPPING_TYPE → 允许的 code_system` 映射表并校验；`code_system` 走 `CODE_SYSTEMS`；同文件同键重复报 duplicate |
| S7 | `review.py:172-174`、`:189-191`、`:202-204`、`:279-285` | 待办池按**行**产生：已复现（R9）5 条明细同一院内码 `XY9999` → `mapping_backlog` 5 条（unique local_code=1），真实清单里一个大户项目就能把待办池刷满；`coverage["reasons"]` 用自由文本当分桶键（同一问题不同措辞就分两桶，`test_coverage_reasons_are_reported` 只断言了总数） | 按 `(local_code, reason)` 聚合并带 `line_refs: [...]` 与 `count`；reason 改枚举码（如 `MAPPING_MISSING`）+ 展示文案分离，便于 1.6 统计与界面分组 |
| S8 | `medgate/src/medgate/models/code_mapping.py:66`；`coding/importer.py:53` | `scope_tags` 是**逗号分隔 Text**（任务书 B7）。1.6 要拿它与病例诊断比对：全/半角逗号混用（`_flat` 不做全半角归一）、标签内含逗号（「限用于2型糖尿病,伴并发症」）、顺序与去重都无处安放；种子第 10-12 行恰好都用半角逗号 | 短期：导入时 split → 去空去重 → 规范存储（并在 `row.get("要素标签")` 里检测全角「，」报 warning）；中期：拆 `diagnosis_mapping_tag(mapping_id, tag)` 关系表或存 JSON 数组并在模型注释写明解析约定。别把这个决定留到 1.6 中间做 |
| S9 | `query.py:55-63`（`CatalogMatch.to_dict`）、`query.py:88-99`（`CatalogQueryResult.to_dict`） | 任务书 A4 的答案：**用途没有做字段隔离**。`PURPOSE_EXISTENCE` 的结果里照样带 `class_flag`、`catalog_version`、`source_ref`，`limit_price`/`restriction_text` 字段恒在（只是为 None），下游完全可以拿 EXISTENCE 结果里的 `class_flag` 去做费用结论——docstring 承诺的「防止跨语义取用」目前只靠自觉 | 让 `to_dict(purpose=…)` 按用途白名单裁剪（EXISTENCE 只出命中与出处，CLASS 只出 class_flag…），或在结果对象上记录 `allowed_fields` 并在越界读取时抛错；至少补一条用例断言 `PURPOSE_EXISTENCE` 的序列化里不含 `limit_price` 键 |
| S10 | `tests/test_catalog_query.py:129-135`；`scripts/smoke_catalog.py:36-51` | 测试造数据的方式把漏洞盖住了：① 插入的 `PriceStandard` **不带生效区间**（正好绕开 R2-B2 与本轮 B2）；② `price_version` 是用 `key.__class__(**{**key.__dict__, "price_version": "2026Q1"})` **手工注入**的——等于承认解析器产不出这个值，却用注入绕过而不是去修解析器；③ 冒烟完全没有 `query_catalog` 断言（1.4 整块不在必跑路径里），也没有任何一条「条目行级失效」「跨体系同码」「别名不唯一」用例 | 三处补用例（对应 B1/B2/B3/B4 各一条红→绿）；把价格版本改为经解析器产出（先在 seed 或 fixture 里造出可解析的价格行）；冒烟加一条 `query_catalog(..., PURPOSE_LIMIT_PRICE)` 断言 `state ∈ {not_public, no_price_version}`，让「降级必须可见」进入必跑路径 |
| S11 | `开发进度.md:154`；`review.py:237-249` | 两处口径与实测不符：① `开发进度.md:154` 的 1.5 验证段写「pytest **69 passed**」——69 是 `59315c8` 时的实测数（67 个 test 函数 + 2 个参数化），`c7d0df7` 又加了 2 条用例，HEAD 实测 **71**（第 3 轮任务书写的 71 是对的），文档没跟着更新；② `c7d0df7` 提交信息把「编码与名称一致性校验」列为一项修复，但实现是 `review.py:237-249` 的**精确字符串比较**，真实明细名会大面积误报（见 S1），描述与行为口径不同 | ① 文档数字一律从 `pytest --collect-only -q` 抄，收尾提交（改测试的那些）也要同步这条；② 提交信息与开发进度里写清「一致性」的判定口径（是否归一、误伤预期、是否计入未判定），否则运营会按「已修」理解随之而来的误报潮 |

## 四、待确认（可能是设计取舍）

| 编号 | 文件:行 | 你的疑问 | 两种可能改法 |
| --- | --- | --- | --- |
| Q1 | `query.py:171-174`（唯一性判 exact）+ `models/catalog.py:57-58` | 任务书 A1 的答案：三级命中语义本身站得住——同通用名多规格时给候选集（`test_ambiguous_generic_name_without_spec_returns_candidates` 已覆盖），「未给规格且该版本下唯一」判 exact 也不算猜。**真正的风险在生效区间**：同一通用名先后两条规格、其中一条被调出，靠的是**行级** `effective_to`，而查询不看它（B1）。也就是说「目录里是否还有这一条」这个问题，当前实现回答的是「这一版目录有没有印过它」，而不是「就诊当天它是否在目录内」 | A：行级日期为权威（B1 的改法，版本级日期只用于选版本）；B：行级日期降级为展示字段，「调出」一律通过版本切换表达（则需在导入时禁止同版本内日期不一致，回到第 2 轮 Q2 的裁决） |
| Q2 | `review.py:267-272`、`:279-285` | `covered_lines` = 映射唯一 ∧ 编码有效 ∧ 名称一致 ∧ 甲乙类一致。后两条是**数据质量**问题，不是「能不能继续做费用核对」的前置条件。把它们算进未判定，会让覆盖率同时表达两种含义（任务书 B6）。现状偏保守（宁可多判未判定），但配合 S1 的误伤会失真到不可用 | A：保持单一 covered 口径，但把名称/甲乙类不一致单独统计为「带线索的覆盖」；B：拆两层指标（可核对率 / 干净率），FR-COST-05 对外报前者、人工待办看后者 |
| Q3 | `review.py:141`（只取 `service_date`）vs `query.py:138`（取 `catalog_version`）vs `query.py:249`（取 `price_version`） | 任务书 C8 的答案：**是，会出现目录用 2025 版、编码用 2024 版的错配**。1.5 全程不读 `version_key.code_version`（grep `code_version` 在 `review.py` 命中 0），而是自己按 `day` 现查编码库；两个轴的「生效」定义还不一样（`review.py:98-103` 的 `_valid_at` 把 `None` 当未废止，而 `version.py:162-172` 的解析器不看 `effective_to`——见第 2 轮 R2-B4）。「版本键是唯一权威」这条在 1.4 守住了，在 1.5 只是借了个日期 | A：定死「下游只能用 `version_key` 里的版本号过滤，不得自己按 day 现查」，则 `code_versions` 必须按体系拆分后入键（第 2 轮 R2-B4 的改法），1.5 改为 `code_system + code + code_version` 查；B：允许按 day 现查，但把 `_valid_at` 抽成公共函数，让 1.3 的解析器与 1.5 的核查共用同一套区间语义（否则两处永远可能判出不同结论） |
| Q4 | `review.py:34-57`（`CodingClue`）+ `version.py:53-58`（`version_triple`） | 任务书 C9 的答案：四要素**形式齐了**（`rule_code` / `quote` / `source_ref` / `version_triple`），但三个缺口会让 1.6/1.7 返工：① `version_triple` 可为 `"UNRESOLVED"` 并被固化（R10 已复现）；② `quote` 是拼接出来的中文文案（如「医保编码 CL9999 在编码库中不存在或不在生效期内」），不是**依据原文**——目录侧的 `restriction_text` 才是原文，线索里没有它的位置；③ 没有省份/统筹区、没有业务件号，`line_ref` 只在单批内唯一 | A：1.6 之前把线索定型为「可回放快照」：`region + service_date + 版本键全量（含 degraded_flags）+ 依据原文字段 + 出处`，`version_triple` 修成第 2 轮 R2-S6 的建议格式；B：线索继续只存摘要，另建 `case_snapshot` 表整存 `version_key.to_dict()`，但要在文档写死「回放以快照表为准」 |

## 五、验证与复现命令

**1）全量验证（同源脚本，实跑通过）**

```bash
cd "D:\桌面\AIagent_project\医疗项目\.worktrees\评审"
PIP_INDEX_URL="https://pypi.tuna.tsinghua.edu.cn/simple" \
PYTHON="C:\Users\DELL\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe" \
bash scripts/verify.sh
# 使用解释器 3.12.14 → [3/5] ruff All checks passed! → [4/5] pytest 71 全过
# → [5/5] 冒烟通过（目录 24→21/3/1；编码 11；别名 6；映射 12；核查 覆盖2/未判定2/待办2；版本键三项）
# → 全部通过。
```

**2）用例计数**：`pytest --collect-only -q` → `test_catalog_import.py:18`、`test_catalog_query.py:15`、`test_catalog_version.py:13`、`test_coding_review.py:10`、`test_config.py:8`、`test_db.py:7`，合计 **71**，与任务书预期一致。

**3）阻断项复现**（`.testtmp/repro_round3.py`，用评审 worktree 的 `.venv/Scripts/python.exe` 运行，产物落 `medgate/.testtmp/` 后自删）：

```text
R1  条目区间 2026-01-01~2026-03-01，就诊 2026-03-14
    query_catalog → match_type=exact found=True reason=None                      【B1】
R2  同一院内名指向两个通用名 → resolve_alias=('阿莫西林克拉维酸钾片','片剂','875mg')
    query_catalog → exact 命中，无「不唯一」标记；to_dict via_alias="复方制剂A:复方制剂A"
    全角括号写法 → not_found（norm_key 有值有索引，查询从不使用）                 【B3】
R3  price_version=None + 两条价格行（2025Q4/江西/9.99 已废止、2026Q1/CN/0.42 现行）
    → limit_price_state=known limit_price="9.9900"；手工注入 2026Q1 才得 0.4200    【B2】
R4  CL9999 只在「医用耗材」体系生效，药品体系 0 条 → 药品明细 covered=True clues=0  【B4】
R5  明细名 "阿莫西林胶囊 0.25g*24片" 与 "阿莫仙" → 均判「编码与名称不一致」未判定   【S1】
R6  CSV 给了 医保名称=2型糖尿病 → 库里 icd_name='2型糖尿病（院内叫法）'            【B6】
R6b 主用映射=FALSE → is_primary=True；生效 2026-12-31~失效 2026-01-01 入库 invalid=0；
    40 字符 code / 30 字符 code_system 入库                                        【S4/S5】
R8  version_key.catalog_version=NRDL-2025 code_version=2026-01-01，
    编码核查只按 day 现查（grep code_version 在 review.py 命中 0）                 【Q3】
R9  5 行同一院内码 → mapping_backlog 5 条（unique local_code=1）                  【S7】
R10 resolved=False 的键：无码明细正常返回（triple="UNRESOLVED"），
    有码明细抛 VersionBlockedError（整批结果丢失）                                【B5】
```

**4）CLI 退出码实测**

```text
query-catalog --name 二甲双胍缓释片 --spec 0.5g          → 0
query-catalog --name 某个没登记的名字                     → 1（未命中）
query-catalog --date 2023-06-01 …                        → 1（HB-1，stderr 有原因）
review-codes（种子 fee_lines 含 2 条未判定）              → 1
import-mappings（种子 12 行全合法）                       → 0
```

**5）静态核对**

```text
grep -n "effective" medgate/src/medgate/catalog/query.py            → 无命中（B1 的直接证据）
grep -n "code_version" medgate/src/medgate/coding/review.py         → 无命中（Q3 的直接证据）
grep -rn "norm_key" medgate/src/medgate/                            → 仅 importer 写入 + 模型定义，无查询使用
git status --ignored --short（worktree）                             → 仅 .venv/、.testtmp/、__pycache__、egg-info；无敏感文件
```

## 六、做得好的地方

- `query.py:131-136`：版本未解析时**抛 HB-1 而不是返回「查不到」**，注释把「把版本不确定伪装成药品不存在」讲得很清楚——这正是第 2 轮 S1 要求的调用侧防护，方向完全对（缺口只在库函数入口，见 B5）。
- `review.py:98-103`：`_valid_at` 把 `None` 当作「未废止」，比 1.3 的 `_resolve_code_version`（完全不看 `effective_to`，第 2 轮 R2-B4）**语义更正确**——同一个概念在新代码里已经写对了，回头把 1.3 的解析器对齐即可，这是本仓库少见的「后写的代码纠正先写的设计」。
- `review.py:176-204`：主用唯一 / 多个主用 / 无主用三态分开处理，**没有一态自动择一**，每态都产出原因 + 候选清单 + 可执行 hint 的待办项。「映射不唯一不自动择一」这条硬纪律落地是到位的。
- `review.py` 整体边界干净（任务书 B1 的答案 ✅）：只引 `PURPOSE_CLASS`，类别只有「编码不符 / 信息缺失」，没有一处产出支付范围或限价结论；`RULE_CODE_*` 也走编码侧命名空间，不与 1.6/1.7 的规则号混淆。
- `test_catalog_query.py:166-175`：用「读源码断言不含 `vector`/`embedding`」把 FR-CAT-02（目录不进向量库）钉成回归测试；`test_version_isolation_no_cross_version_leak:103-114` 用 2026 新增品种 + 2026 调出品双向断言版本隔离，是全仓最好的一条用例。
- `test_coding_review.py:142-147`：映射导入幂等断言 `inserted=0 / updated=12 / total_rows=12`，断的是**库内状态与计数**而非文案；`:101-112` 的甲乙类不一致用例先改数据再断言线索，是真行为测试。
- `models/code_mapping.py`：M1/M2 共表（`mapping_type` 区分）、M3/M4 分表并把各自专有字段（`scope_tags` / `old_service_code` + `price_version`）留在自己表里，唯一键一律含 `effective_from` → 映射的月度版本形态与 1.3 的编码库一致，没有做成一张大杂表。
- `cli.py:98-113`、`:115-133`：两条新命令都在**未解析版本键时先阻断再查询**，并把「有未判定条目」也编成非零退出（脚本可判定），`json.loads` 的畸形文件错误由 `main()` 兜成干净文案（`json.JSONDecodeError` 是 `ValueError` 子类，路径正确）。
- `seed/fee_lines_sample.json` 四条样本恰好铺满四条分支（两条命中主用映射、一条院内码无映射、一条既无院内码也无医保码），冒烟据此断言覆盖 2 / 未判定 2 / 待办 2，是低成本高价值的种子设计。

## 七、任务书追问清单逐条回答

| 追问 | 回答（依据） |
| --- | --- |
| A1 命中三级是否站得住 | 语义成立（唯一才 exact、多规格给候选），见 `query.py:155-183` + 用例 `:178-201`；**但缺条目级生效区间**，"在目录里" ≠ "当天在目录里" → B1 / Q1 |
| A2 别名取哪一条 | 取 `order_by(id)` 的第一条，「主用」判定恒真且不返回候选 → B3 |
| A3 版本隔离还有没有绕过路径 | 有两条：① 限价取数在 `price_version=None` 时**不加版本条件**（B2）；② 条目级区间不参与过滤（B1）。`_entries_of` 按版本过滤这一条是干净的（`query.py:216-219`） |
| A4 用途字段是否隔离 | 没有隔离，`to_dict` 恒带 `class_flag` 等 → S9 |
| A5 限价三态是否完备 | 不完备，存在**第四态被错判成 known**：无价格版本但有价格行 → B2 |
| A6 会不会被用在目录侧不该出的结论 | 当前调用点没有越界（1.5 只用 CLASS），但缺字段隔离 + `restriction_text` 出口无用途约束 → S9；`query.py` docstring 已写明「目录回答付不付，不回答能不能用」 |
| B1 编码核查是否越界出支付/限价结论 | 未越界 ✅（`review.py:23` 只引 `PURPOSE_CLASS`，无限价/支付范围结论） |
| B2 `_lookup_code` 未按体系过滤 | 确认，且两个调用点都传 `None` → B4（复现 R4） |
| B3 编码与名称一致性 | 覆盖了「编码有效但药品对不上」（用例 `:150-156`），但**误伤严重**（精确 `==`，R5）→ S1 |
| B4 目录查不到条目时甲乙类校验被跳过 | 是，静默跳过，无未判定记录 → S3 |
| B5 待办池同一院内码多条 | 是（R9：5 行 → 5 条），需按 local_code 聚合 → S7 |
| B6 覆盖率语义 / 空明细 | 空明细 `total_lines=0` 正确（`len(lines)`）；但 covered 口径混装了「有效性」与「数据质量」两件事 → Q2 |
| B7 `scope_tags` 结构 | 逗号分隔 Text 会卡住 1.6（全/半角、标签内含逗号、无去重）→ S8 |
| C8 两块对「同一版本」的理解是否一致 | 不一致：1.4 用 `catalog_version`，1.5 只借 `service_date` 且从不读 `code_version`；区间语义也不同（`_valid_at` 认 NULL，解析器不看 `effective_to`）→ Q3 / 第 2 轮 R2-B4 |
| C9 线索四要素是否齐 | 形式齐、实质缺三件（UNRESOLVED 可入线索、quote 非依据原文、无属地与件号）→ Q4 |
