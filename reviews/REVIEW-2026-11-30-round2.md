# 评审报告 · MedGate 第 2 轮（评审意见落实 + 增量 1.3）

- **评审范围**：① 第 1 轮评审意见（B1—B5 / S1—S13 / Q1—Q4）落实情况；② 增量 1.3 版本键解析（`catalog/version.py`、`models/coding.py`、`catalog/importer.py::import_codes`、`cli.py::import-codes/resolve-version`、`tests/test_catalog_version.py`、`scripts/smoke_catalog.py`、`seed/codes_sample.csv`）。只评审代码与实现，不评审 PRD 口径与文档结构。
- **评审提交**：`afb28d5`（含增量 1.3 主体 `000f1c5`），分支 `review/medgate-v1`，工作目录 `医疗项目\.worktrees\评审`。
  > 评审进行中实现方又推了三个提交到 main（`0ec8a1b` 增量 1.4、`59315c8` 增量 1.5、`c7d0df7` 修版本键防护），`review/medgate-v1` 已被 fast-forward 到 `c7d0df7`。
  > **本报告的 `file:行` 一律指评审提交 `afb28d5`。** 其中被引用的 `catalog/version.py`、`catalog/importer.py`、`models/catalog.py`、`models/coding.py`、`tests/test_catalog_version.py`、`tests/test_catalog_import.py`、`medgate/pyproject.toml`、`config.py`、`db.py`、`.env.example`、`ci.yml`、`verify.sh` 在 1.4/1.5 中**未被改动**，行号与结论对 HEAD 同样成立；只有两个文件行号有位移：
  >
  > | 引用处 | afb28d5 | HEAD（`c7d0df7`） |
  > | --- | --- | --- |
  > | `cli.py` 导入命令退码 `return 0 if report.ok else 1` | `:43 / :53 / :65` | `:44 / :54 / :66 / :95` |
  > | `cli.py` HB-1 阻断出口 | `:81` | `:81`（另新增 `:107`、`:122` 两处同语义） |
  > | `cli.py` `main()` 异常捕获 | `:149-152` | `:220-223` |
  > | `scripts/smoke_catalog.py` 版本键断言 | `:86-96` | `:78-88` |
  >
  > 1.4/1.5 本体不在本轮范围（第 3 轮任务书已覆盖），但涉及 1.4 之处已逐条注明。
- **验证方式与结果**：
  - 因授权限制无法执行 `powershell -File scripts/verify.ps1`（`-ExecutionPolicy Bypass` 被拦），改用**仓库自带的同源脚本** `bash scripts/verify.sh`（WORKFLOW.md 明确「Windows 上由 Git Bash 执行」，CI 亦直接调用它）+ 单独跑 ruff/pytest/冒烟。
  - 为把 1.3 与后续增量隔离，另用 `git archive afb28d5` 导出到 `.testtmp/v13/` 单独跑一遍：**ruff `All checks passed!` → pytest 46 collected 全过 → 冒烟通过（目录 24→21/3/1、编码 11、别名 6、版本键三项断言）**。HEAD（`c7d0df7`）跑 `verify.sh`：**ruff 通过 → pytest 69 全过 → 冒烟通过 → 全部通过。**
  - 环境说明（非代码缺陷）：评审 worktree 的 `.venv` 创建于 B1 依赖修复之前，首跑 pytest 出现 1 条红 `ModuleNotFoundError: No module named 'openpyxl'`；执行 `pip install -e "./medgate[dev]"` 装上 `openpyxl==3.1.5` 后全绿。**旧环境不重装就跑会假红**，建议在 verify.ps1/sh 里加一条「依赖已同步」自检。
  - 所有阻断项与建议项均实机复现，复现脚本 `.testtmp/repro_round2.py`（未跟踪），输出见第六节。

## 一、结论（一句话）

**需修改后合并**——第 1 轮 22 条意见基本改在根因上（B2—B5、S1—S4、S6—S8、S10—S13 逐条复核通过），但增量 1.3 的「硬阻断」只在**目录轴**成立：**价格轴与编码轴都存在静默错版**（价格行自身的生效区间完全没参与筛选、编码库过期仍返回现行版本号），目录轴的候选集**从已入库条目反推**导致「新版没导进去 → 旧版被判唯一放行」这一最现实的错版场景完全无信号；而号称已支持的 `.xlsx` 遇到**真实 Excel 日期单元格**仍整批不入库，新增用例恰好只写了字符串日期，CI 依旧假绿。

## 二、阻断项（必须改才能合并）

| 编号 | 文件:行 | 问题 | 为什么是问题（触发条件） | 建议改法 |
| --- | --- | --- | --- | --- |
| B1 | `medgate/src/medgate/catalog/importer.py:213-216`（`_map_row` 把非 str 值 `str()` 化）、`:221-239`（`_parse_date` 无带时间的格式） | Excel **日期格式单元格**读进来是 `datetime`，被 `_map_row` 转成 `"2026-01-01 00:00:00"` 后 `DATE_RE` 不匹配、四个 fallback 全失败 → 该行报 error 不入库 | 已复现（第六节 A）：用 openpyxl 写两个真日期单元格的文件，`total=2 inserted=0 invalid=2`，两条 error 是「生效日期无法解析：'2026-01-01 00:00:00'」与「失效日期…」，**库内 0 条**。真实医保目录附件里生效/失效日期列默认就是日期格式（不是文本），这正是第 1 轮 B1 承诺「接真实附件无需改代码」要覆盖的场景。新增用例 `tests/test_catalog_import.py:194-213` 在第 203 行写的是 `"2026-01-01"` 字符串，**恰好绕开了这颗雷**，所以 B1 只是「不崩」而非「能用」，CI 仍全绿 | `_map_row` 对 `date`/`datetime` 保留原对象（或 `strftime("%Y-%m-%d")`）；`_parse_date` 的 fallback 再补 `"%Y-%m-%d %H:%M:%S"`、`"%Y/%m/%d %H:%M:%S"` 兜住历史字符串；把用例改成写 `date(2026,1,1)`/`datetime(...)` 真日期单元格，断言 `inserted==2` |
| B2 | `medgate/src/medgate/catalog/version.py:179-192`（`_resolve_price_version` 的 where 只有 `CatalogEntry.effective_from/to`） | 价格版本查询**完全不看 `PriceStandard.effective_from/effective_to`**（模型 `models/catalog.py:128-129` 专门有这两列） | 已复现（第六节 E）：一条 `P-江西-2025（已废止）`、区间 2025-01-01~2025-12-31 的价格行，在就诊日期 2026-03-14 仍被解析为 `price_version="P-江西-2025（已废止）"`，`resolved=True`，**没有任何降级标记**。价格换版（省平台定期调价）后旧版本行仍在库里，于是拿过期限价判 HB-2 → NFR-03「版本错用率 = 0」被直接违反，且是**给出错误值**而不是阻断，比漏判更难发现 | where 补 `PriceStandard.effective_from <= day` 与 `or_(PriceStandard.effective_to.is_(None), PriceStandard.effective_to >= day)`；同一 (条目, 日期) 命中多个价格版本时按不唯一定性（见 S2），不得返回其中任意一个。**这条已经不是潜伏问题**：增量 1.4 的 `catalog/query.py:249-256` 因为 `price_version` 恒为 None 而跳过版本条件、直接 `rows[0]` 取任意一条价格行，1.7 的限价判定会原样继承本轮 B2 + S2 的错版 |
| B3 | `medgate/src/medgate/catalog/version.py:114-123`（候选版本 = `select distinct catalog_version from drug_catalog where 区间含当日`）；模型侧无版本登记表（`models/catalog.py` 只有条目/别名/协议/限价/diff 五表） | 目录版本候选集**从「已成功入库的条目」反推**，不是从版本登记事实出发。新版本条目没入库（导入失败、整批异常、还没跑）时，解析器看不见它 | 已复现（第六节 F）：导入 NRDL-2026 文件但两行都缺通用名（`inserted=0 invalid=2`），就诊日期 2026-06-01 → `candidates=('NRDL-2025',)`、`resolved=True`、`version_triple=2026-06-01~2026-06-01@NRDL-2025`。**该阻断的场景被判成「唯一版本」正常放行**，错误版本还会固化进线索、回放时稳定复现。触发条件极日常：年度目录更新脚本失败一次、或新目录文件表头变了整批报错，全院处方立刻开始用旧目录判 | 建版本登记表（如 `catalog_version(catalog_version, effective_from, effective_to, source_ref, imported_at, entry_count)`）作为解析权威：登记表内区间重叠→HB-1，登记了但 `entry_count=0`→HB-1；`drug_catalog` 只提供条目。若本轮不建表，最小可交付版本：解析后校验「该版本条目数 > 0」且「导入报告里是否存在覆盖该区间的其它版本」，并把候选来源写进 docstring 与开发进度，别让它冒充 HB-1 |
| B4 | `medgate/src/medgate/catalog/version.py:162-172`（`_resolve_code_version`：`where effective_from <= day order by effective_from desc limit 1`） | 编码库版本**只按下界过滤取最大**：① 不看 `CodeMapping.effective_to`，过期库仍被当作现行版本；② 五大编码库共用一个日期当「编码版本」 | 已复现①（第六节 B）：种子 11 条编码 `effective_to` 全为 2026-12-31，就诊日期 2027-06-01 → `code_version="2026-01-01"`，degraded_flags 里没有编码相关标记，**过期编码库被静默当作可用**——这就是本增量明令禁止的「取最新兜底」，只是换了个轴。已复现②（第六节 C）：为「医用耗材」加一条 2026-06-01 版后，2026-07-01 解析出 `code_version="2026-06-01"`，而「药品分类与代码」当时生效的仍是 2026-01-01 → 版本键里的编码版本号对药品库是错的（月度更新的真实节奏就是各库不同步） | where 补 `or_(effective_to.is_(None), effective_to >= day)`；返回按编码体系分别取版的 `code_versions: dict[str, str]`（`ICD-10`、`药品分类与代码`…各自最新，缺失/已过期的体系单独标降级），`code_version` 若保留则文档写清它只是「最近一次编码库更新日期」不是判定依据；补两条用例（全过期、跨库不同版） |

## 三、建议项（可以改，不阻塞）

| 编号 | 文件:行 | 问题 | 建议 |
| --- | --- | --- | --- |
| S1 | `version.py:146-159`、`version.py:195-199` | `resolved=False` 只是**一个布尔字段**，不是不变式：阻断时 `price_version`/`code_version` 仍照常解析并返回。已复现（第六节 I）：目录轴因 NRDL-2025/NRDL-2026 重叠而阻断，但 `price_version="P-江西-2026"`（来自**被阻断版本**的条目）仍写进同一把键，`assert_resolved` 只挡 catalog。回答任务书追问 1「调用方会不会误当成功」——**会**：`VersionKey` 正常返回、字段齐全，忘调 `assert_resolved` 就当成成功 | 阻断时把其他轴一并置 `None`（或在 `__post_init__` 断言「未解析不得携带任何版本号」），并让 `resolve_version_key(..., strict=True)` 直接抛 `VersionBlockedError`。备注：增量 1.4 已在 `catalog/query.py:131-134` 加了 `if not version_key.resolved: raise`，但那是**调用方自觉**，版本键自身的不变式仍缺 |
| S2 | `version.py:190-192` + `:141-142` | 价格版本不唯一被**报成「价格版本缺失」**：`sorted(versions)[-1] if len(versions) == 1 else None`，而出口文案写死「价格版本缺失：限价判定将降级为不可判定」。已复现（第六节 D）：CN 价 + 省价两条并存 → `price_version=None` + degraded 写「缺失」，真实原因（多版本并存 / 没有属地优先规则）不可见；`price_regions=('CN','江西')` 带出来了却没有任何消费者 | 加 `price_candidates` 字段并按原因分文案（「价格版本不唯一：…」vs「无价格版本数据」）；定属地优先规则（统筹区 > 省 > CN），否则只要全国参考价为省价让路，限价判定就长期降级不可判定 |
| S3 | `importer.py:508-595`（`import_codes`） | 新代码没沿用第 1 轮已定的三条纪律：① 无字段长度校验（目录侧在 `importer.py:314-318` 有）；② `CODE_SYSTEMS` 白名单（`models/coding.py:19` 定义了，全仓无人引用）；③ `class_flag` 不做 `CLASS_ALIASES` 归一（目录侧 `importer.py:348-349` 已按 Q3 裁决归一） | 已复现（第六节 G）：`code` 40 字符、`name` 200 字符、`class_flag="超长字段没有长度校验"`（11 字符 > String(4)）**全部入库**，PostgreSQL 下整批失败；`code_system="医保药品分类代码"`（不在五大库）入库；`class_flag="甲类"` 原样留存，与目录侧「甲」不一致，跨表 join 时判不出 | 抽 `validate_code_row()`：长度按模型列宽（code_system 32 / code 32 / name 128 / class_flag 4 / source_ref 256）、`code_system not in CODE_SYSTEMS` 报 error、`class_flag` 走 `CLASS_ALIASES` 归一，非法值报 error |
| S4 | `importer.py:561-567` | 文件内查重键用**原始字符串** `eff_from`，DB 查重用解析后的 `eff_from_date`（`:569-575`）→ 同一生效日期的两种写法（`2026-01-01` 与 `2026/1/1`）不算文件内重复，落到 DB 命中既有行后走**更新分支静默覆盖**（`:588-592`）。已复现（第六节 G）：`inserted=3 updated=1`，第二行的名称覆盖了第一行，报告里既没有 duplicate 也没有 warning | 与第 1 轮 B2/B3 同一个根因（查重键 ≠ 落库键）：`key = (code_system, code, eff_from_date)`。第 6 列名也建议一并归一（现在直接吃原始表头，`pick()` 只认字面值） |
| S5 | `importer.py:545-552`（编码侧 `effective_to` 缺失即 error）、`:47-48`（目录侧 `REQUIRED_FIELDS` 含 `effective_to`）、`models/coding.py:35`、`models/catalog.py:58` | 「长期有效 / 尚未公布废止日期」的条目现在必须填一个失效日期，否则整行被拒。已复现（第六节 G 第 6 行）：留空 →「失效日期无法解析：''」invalid=1 | 若允许留空（列改 nullable + 解析侧把 NULL 当「未废止」），必须与 B2/B4 的 `effective_to IS NULL` 分支**一起改**——现在的候选查询用 `effective_to >= day`，一旦放开 NULL 就会静默漏版本（NULL 永不满足比较），比报错更糟；若坚持必填，请在 `.env.example`/导入规范里定哨兵值（如 `9999-12-31`）并在报告文案提示 |
| S6 | `version.py:53-58`（`version_triple`） | 三元组的两个日期恒等于就诊日期，**不含目录真实生效区间、不含价格版本、不含编码版本**（第六节 F 输出 `2026-06-01~2026-06-01@NRDL-2025`）。回答任务书追问 7——两个日期相同确实信息不足：条目窗口被后续导入更新（`importer.py:434-436` 会覆盖 `effective_from/to`）后，同一把 triple 不变而实际版本区间已变，回放时无法发现 | 改成 `{catalog_effective_from}~{catalog_effective_to}@{catalog_version}#{price_version}#{code_version}`（解析时顺带把版本窗口取出来），或者老实把 triple 定位为「人读摘要」、在 docstring 写清固化载荷是 `to_dict()` 全量（含 degraded_flags），别让 8.11 的回放契约建在一个有损字符串上 |
| S7 | `version.py:111`、`:114-123`、`:148` | 回答任务书追问 2：三维里**只有「就诊日期」参与了目录版本筛选**。省份/统筹区只进价格查询（`:185`），目录候选与编码版本都跟地区无关；`VersionKey.region` 存的其实是**统筹区**（`:148`），字段名易误读。今天国家目录全国唯一，所以不出错；但属地增补目录 / 省定规则接入时这把键无法区分属地，而文档写的是「省份 × 就诊日期 × 年度」三维 | 要么现在就把 region 条件带进目录/编码查询（先默认 `"CN"`，表加列即可），要么把 docstring 与开发进度里的「三维」改成「目录版本轴 + 编码轴 + 价格属地轴」，避免下游误以为省份已参与判定；`region` 改名 `city`/`统筹区` |
| S8 | `tests/test_catalog_version.py:19-34`、`:99-104`、`:114-116`；`scripts/smoke_catalog.py:79-96`；`tests/test_catalog_import.py:203` | 测试缺口正好盖住了本轮四个阻断：**1.3 的 tests 与冒烟里没有任何一处插入过 `PriceStandard`**（`git archive afb28d5` 隔离跑 grep，命中 0），所以 `test_missing_price_version_degrades_without_blocking` 断言的是「库里根本没价格数据」，价格轴的真实分支（多版本、区间、属地）零覆盖；编码版本只测 happy path；xlsx 只测字符串日期；`import_codes` 没有任何异常样本用例 | 每条阻断项配一条红→绿用例：价格行区间外不得命中（B2）、价格多版本→降级文案正确（S2）、编码库全过期→显式降级（B4）、跨库分别取版（B4）、真日期单元格 xlsx 可导入（B1）、codes 超长/非白名单体系/同日期异写法（S3/S4）；冒烟再加一条「插一条价格行后 resolve」的断言，让价格轴进入必跑路径。（HEAD 起 `tests/test_catalog_query.py:129` 才开始造价格行，但那是测 1.4 的取数，`_resolve_price_version` 的区间/属地/多版本分支仍零覆盖） |
| S9 | `开发进度.md:1.3 表格`、`1.2 表格`、`1.1 表格` | 用例条数又与实测不符（第 1 轮 S11 同类回归）：`test_catalog_version.py` 写「14 条用例」实测 **13**；`test_catalog_import.py` 写「19 条（8+11）」实测 **18**；`test_db.py` 写「6 条」实测 **7**。总数 46 是对的 | 用 `pytest --collect-only -q` 的输出抄数字，别手加；这条本身不影响代码，但它是「文档说的和跑出来的一样」这项纪律的信用成本 |

## 四、待确认（可能是设计取舍，请实现方回答）

| 编号 | 文件:行 | 你的疑问 | 两种可能改法 |
| --- | --- | --- | --- |
| Q1 | `version.py:129-132` | 换版过渡期新旧目录区间**重叠即整件阻断**（第六节 I 已复现）。PRD 说不得「取最新」，但省里执行新目录常有并行期，这期间**所有**就诊都会进 BLOCKED。这是刻意的（宁可停摆也不猜），还是需要一个权威切换口径？ | A：建「省份 × 目录版本 × 执行起止日期」登记表，按属地定唯一生效版本，重叠定义清楚后不再阻断；B：保持阻断，但受理界面要给出「人工定版 + 留痕」的动作与队列容量估算（并在开发进度写明过渡期会整批停摆） |
| Q2 | `models/catalog.py:57-58` + `version.py:114-123` | 生效区间挂在**每一行**条目上，同一 `catalog_version` 的 25 行日期写不一致（真实文件常见）时：解析按「任一行命中即算候选」，于是同一版本既可能被算进候选、又可能因命中的是错行而放行 1.4 的条目查询。是保留行级区间（并接受不一致）还是收归版本级？ | A：区间上移到版本登记表，条目不再带日期（或带但只作展示）；B：保留行级，导入时校验「同一目录版本内生效区间必须一致」，不一致报 error 并拒绝该版本入库 |
| Q3 | `version.py:185`（`region_code.in_([province, city, "CN"])`） | `price_standard.region_code` 的**值域没有权威定义**：是「江西」/「江西省」/「36」/「3601」还是「江西-南昌」？`parse_region` 产出的是不带「省」「市」字的短名（`:78-84`），而没有任何导入器写 `price_standard`（全仓只有测试与 1.4 读它），所以匹配规则现在无法验证，误命中与漏命中都可能。回答任务书追问 5：同日期不同属地目前**恒得 `price_version=None`**（因为库里没价格数据），属地差异完全没被 exercised | 1.7 之前先定 code table（建议 `province` 存国标行政区划 2 位码 + `city` 4 位码，`parse_region` 做一次名称→代码映射），并在 seed 里放一份含省/市/CN 三级价格行的样本，让属地维度真的参与一次判定 |
| Q4 | `cli.py:81`、`cli.py:149-152` + `version.py:98` | 回答任务书追问 8：阻断**确实**非零退出（实测 `resolve-version --date 2023-06-01` → 1 ✓，正常 → 0 ✓，argparse 用法错 → 2 ✓）。但**非法日期**（`_to_date` 抛 `ValueError`）也被 `main()` 捕获退 1，与 HB-1 阻断同值（实测 `--date 不是日期` → 1）。运维脚本无法区分「参数敲错」和「业务阻断」 | A：HB-1 独占退出码（如 3），参数/日期非法退 1、用法错退 2 并在 `--help` 与开发进度里写死语义；B：HB-1 保持 1，非法日期改退 2（并入「用法错」），文档明示 1 = 仅业务阻断 |

## 五、第 1 轮意见落实核对表

状态含义：✅ 改在根因 / ⚠️ 部分落实或在新代码里复发 / ➖ 本轮无判定层可验证。

| 原编号 | 状态 | 核对方式（怎么验证的） | 备注 |
| --- | --- | --- | --- |
| B1 xlsx 依赖 | ⚠️ | 读 `pyproject.toml:20`（`openpyxl==3.1.5` 已入依赖）；worktree 重装后 `test_xlsx_import_with_numeric_cells` 通过；再用 `.testtmp/repro_round2.py` A 段写**真日期单元格** | 依赖与「不崩」都到位，但**能用**没到位：真日期单元格整批不入库 → 本轮 B1 |
| B2 别名查重键 | ✅ | 读 `importer.py:504`（归一后再查重，`:466-471` 用同一值）；跑 `test_alias_import_is_idempotent_without_type_column`（通过） | 查重与落库同键，根因修掉了 |
| B3 数值单元格拼键 | ✅ | 读 `importer.py:408-411`（`str(...).strip()`）、`:213-216`（`20.0→"20"`）；复现 A 里 `0.25→spec="0.25"`、`2026(int)→catalog_version="2026"` | `20.0` 与文本 `"20"` 归一为同一条——这是**期望行为**（同一规格的两种写法该判重），不是混淆 |
| B4 物理行号 | ✅ | 读 `importer.py:151-167`（`reader.line_num`）、`:178-184`（先编号后过滤空行）；跑 `test_blank_lines_keep_physical_row_numbers`（断言行号 4）；复现 A 报告行号 2/3 与源文件物理行一致 | CSV/xlsx 两条路径同一约定，改得干净 |
| B5 非有限价格 | ✅ | 读 `importer.py:267`（`math.isfinite`）；跑 `test_nan_and_inf_prices_are_rejected`（invalid=2、库内 0 条）；核对空价格不误报——`:322` 的 `not in (None, "")` 守卫正确放行空值 | 任务书追问 3 的答案：空价格**不会**被判成「无法解析」 |
| S1 连接错误泄密 | ✅ | 读 `db.py:93-96`（只回异常类型名，原文进 debug 日志） | /health 接法前修掉，符合约定 |
| S2 SecretStr | ✅ | 读 `config.py:46`、`:85`、`:102`；跑 repr 不泄密用例 | 任务书追问 4 的答案：`llm_enabled` 确实按 `get_secret_value()` 判断，空密钥为假 |
| S3 别名更新生效 | ✅ | 读 `importer.py:484-490`（真正 setattr）；跑 `test_alias_update_applies_changes`（断言库里 spec 已改） | 报告与库内状态一致 |
| S4 编码回退 / 短行 | ✅ | 读 `importer.py:150-167`（UTF-8 → GBK，失败给干净文案）、`:184`（`min(len(header), len(raw))`） | GBK 路径不再裸 traceback |
| S5 字段长度校验 | ⚠️ | 读 `importer.py:314-318`（目录侧按 `MAX_LENGTHS`）；跑 `test_too_long_generic_name_is_rejected`；再用复现 G 测 `import_codes` | 目录侧到位；**新增的编码侧一条长度校验都没有** → 本轮 S3 |
| S6 非补零 ISO 日期 | ✅ | 读 `importer.py:234`（fallback 含 `%Y-%m-%d`）；跑 `test_non_padded_iso_date_is_parsed` | — |
| S7 `make_url` | ✅ | 读 `db.py:36-46`；跑 `test_ensure_sqlite_dir_handles_driver_prefix`、`test_engine_creates_missing_sqlite_directory`；核 `:memory:`/相对/盘符分支 | 任务书追问 5 的答案：`sqlite+pysqlite:///`、`:memory:`、相对路径、Windows 盘符均正确，不在 cwd 留垃圾目录 |
| S8 报告语义 | ✅ | 读 `importer.py:414`（文案补「同目录版本下」）、`:438`（by_version 计入更新）；`to_text:105-118` 已无「跳过」 | `skipped` 死字段已删 |
| S9 用例补齐 | ⚠️ | 逐个跑新增用例（18 条 import 用例全过，覆盖 nan/inf、空行行号、超长、非补零、甲类归一、别名更新、无类型列幂等、xlsx 数值、空文件、回滚） | 断言的是**行为**而非迁就实现（例：`test_nan_and_inf` 断言库内 0 条，不只是报告计数）；唯一盲点是「真日期单元格」，直接导致本轮 B1 漏网 → S8(本表) / 本轮 S8 |
| S10 CI 与同源脚本 | ✅ | 读 `.github/workflows/ci.yml:5`（push 只 main）、`:14`（`windows-latest` 进矩阵）、`:23`（CI 直接 `bash scripts/verify.sh`）；读 `verify.sh:12-24`（Python ≥3.11 守卫） | 本轮实测 CI 与本地同一入口，无漂移；`afb28d5` 的 UTF-8 收口也在这条线上 |
| S11 文档与代码同步 | ⚠️ | `pytest --collect-only -q` 对 `开发进度.md` 表格逐条核数：1.3 写 14 实 13、1.2 写 19 实 18、1.1 写 6 实 7；总数 46 正确 | 数字类回归 → 本轮 S9 |
| S12 退出码 | ✅ | 实测：`import-catalog` 种子（含刻意异常）→ 1、`import-codes` → 0、argparse 用法错 → 2、`main()` 捕获 `FileNotFoundError/ValueError/UnicodeDecodeError` 打干净文案 | 落实。新出现的「非法日期与 HB-1 同为 1」另立本轮 Q4 |
| S13 模板说明 / 别名表头 | ✅ | 读 `medgate/.env.example:11-12`（相对路径基准写清）；复现 H：表头写「通用名称」正确映射到 `generic_name`，`_normalize_alias_row:495-505` 走统一归一 | 别名文件不再只认字面表头 |
| Q1 限价权威来源 | ✅ / ➖ | 读 `models/catalog.py:9-15`（docstring 写死「判定一律走 `price_standard`+`drug_protocol`」）；grep 全仓读 `drug_catalog.limit_price` 的位置：仅统计与展示，1.4 `query.py:249-273` 取限价走 `PriceStandard` | 判定层尚未落地（1.7），但 1.4 查询没有绕过 |
| Q2 金额精度 | ✅ | 读 `models/catalog.py:64,127`（`Numeric(12,4)`）、`importer.py:272-280`（`Decimal(str(...)).quantize("0.0001")`）；跑 `test_limit_price_is_decimal` | SQLite 下实测返回 `Decimal`，无浮点退化 |
| Q3 甲乙类归一 | ⚠️ | 读 `importer.py:53`、`:348-349`（目录侧「甲类→甲」，用例通过）；复现 G：编码侧 `class_flag="甲类"` **原样入库** | 裁决在目录侧落地，新增编码侧没沿用 → 本轮 S3 |
| Q4 xlsx 多工作表 | ✅ | 读 `importer.py:383-390`（多 sheet 出 warning，明确只导首个） | 文案说清了只导首个工作表 |

## 六、验证与复现命令

**1）1.3 状态全量验证（隔离跑，等价于 verify.ps1 的 3~5 步）**

```bash
cd "D:\桌面\AIagent_project\医疗项目\.worktrees\评审"
mkdir -p .testtmp/v13 && git archive afb28d5 | tar -x -C .testtmp/v13
cd .testtmp/v13
WP="D:/桌面/AIagent_project/医疗项目/.worktrees/评审/.venv/Scripts/python.exe"
export PYTHONUTF8=1 PYTHONIOENCODING=utf-8 PYTHONPATH="$PWD/medgate/src"
"$WP" -m ruff check medgate/src medgate/tests          # All checks passed!
"$WP" -m pytest medgate/tests -q                       # 46 collected，全过（-qq 吞掉汇总文本）
"$WP" scripts/smoke_catalog.py                         # 冒烟通过：目录 24→21/3/1；编码 11；别名 6；版本键三项
```

**2）HEAD（`c7d0df7`）同源脚本全量验证**

```bash
cd "D:\桌面\AIagent_project\医疗项目\.worktrees\评审"
PIP_INDEX_URL="https://pypi.tuna.tsinghua.edu.cn/simple" \
PYTHON="C:\Users\DELL\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe" \
bash scripts/verify.sh
# 使用解释器 3.12.14 → ruff All checks passed! → pytest 69 全过 → 冒烟通过 → 全部通过。
```

**3）用例计数（核 S9）**

```bash
cd .testtmp/v13 && "$WP" -m pytest medgate/tests --collect-only -q
# tests/test_catalog_import.py: 18   tests/test_catalog_version.py: 13
# tests/test_config.py: 8            tests/test_db.py: 7            合计 46
```

**4）阻断项与建议项复现**（`.testtmp/repro_round2.py`，未跟踪；产物落 `.testtmp/`，跑完自删）

```text
A  xlsx 真日期单元格：openpyxl 读到 datetime(2026,1,1,0,0) → _map_row → '2026-01-01 00:00:00'
   total=2 inserted=0 invalid=2；库内 0 条；_parse_date('2026-01-01 00:00:00') = None      【B1】
B  就诊日期 2027-06-01（编码行 effective_to 全为 2026-12-31）
   code_version='2026-01-01'，degraded_flags 无编码相关标记                              【B4①】
C  给「医用耗材」加 2026-06-01 版，就诊 2026-07-01 → code_version='2026-06-01'（药品库实为 2026-01-01）【B4②】
D  两条价格行（CN + 江西，同一区间）→ price_version=None，degraded 写「价格版本缺失」，
   price_regions=('CN','江西')                                                          【S2】
E  价格行区间 2025-01-01~2025-12-31，就诊 2026-03-14 → price_version='P-江西-2025（已废止）'【B2】
F  NRDL-2026 整文件异常（inserted=0）→ 就诊 2026-06-01 candidates=('NRDL-2025',) resolved=True
   version_triple='2026-06-01~2026-06-01@NRDL-2025'                                     【B3】
G  import_codes：total=5 inserted=3 updated=1 invalid=1
   入库含 system='医保药品分类代码'（非白名单）、code=40×'X'、name=200×'名'、class_flag=11 字符、
   class_flag='甲类' 未归一；2026-01-01 与 2026/1/1 同月两写法 → 静默覆盖非报重复；
   失效日期留空 → error「失效日期无法解析：''」                                          【S3/S4/S5】
H  别名表头「通用名称」→ _normalize_alias_row 正确得 generic_name                        【S13 ✅】
I  目录轴阻断（NRDL-2025/NRDL-2026 重叠）时 price_version='P-江西-2026' 仍返回、code_version='2026-01-01'【S1】
```

**5）CLI 退出码实测**（核 Q4）

```text
resolve-version --date 2026-03-14 → 0        resolve-version --date 2023-06-01（HB-1）→ 1
resolve-version --date 不是日期 → 1          --bogus-flag（argparse）→ 2
import-catalog 种子（刻意异常）→ 1           import-codes 种子 → 0
```

**6）环境说明**：本轮网络实际可用（第 2 轮任务书写「网络不通」，实测清华镜像可达并已用于装依赖）；系统 python 3.9，全程用 `PYTHON`/`MEDGATE_PYTHON` 指定的 3.12.14；临时目录用仓库内 `.testtmp/`。**未 push**（等通知）。

## 七、做得好的地方

- `version.py:114-134`：把「0 个候选」与「多个候选」**收敛到同一条 `blocked_reason` 出口**，目录轴没有任何 `order_by(...).limit(1)` 式兜底，`catalog_candidates` 还随键一起带出——阻断是**可解释**的，不是一句「失败」。这正是 HB-1 该有的形状（问题只在另外两个轴，见 B2/B4）。
- `version.py:24-33` + `:60-75`：`VersionBlockedError` 带 `reason` 与 `candidates` 结构化字段，`to_dict()` 把 `degraded_flags`/`blocked_reason` 原样吐给 CLI（`cli.py:77-78` 逐字段打印），排障时一次看全，不必读代码。
- `version.py:144` + `tests/test_catalog_version.py:107-111`：分组版本「未接入」是**显式降级标记**而不是静默空值，且有用例钉住——降级只增加未判定这条纪律在 1.3 是守住了的。
- `models/coding.py:25`：唯一键 `(code_system, code, effective_from)` 让同一编码的多个**月度版本并存**成为数据形态而非例外，且不同编码体系同日期同码不冲突（复现 G 实测通过）。
- `models/coding.py:7`：docstring 明确「本表只承载编码条目，映射关系与待办池属增量 1.5」，把增量边界写死在代码里，防止下一轮顺手把映射塞进来。
- `scripts/smoke_catalog.py:86-96`：冒烟把版本键的三个断言（含 `2023-06-01` **必须**阻断）纳入 verify 必跑步骤——换版边界日回归从此有网，这一条是本轮多数问题「至少不会继续恶化」的保障。
- 第 1 轮 B4 的修法（`importer.py:151-167`、`:178-184`）：先编号后过滤，CSV 与 xlsx 共用同一约定，而不是给 CSV 单独打补丁；`_read_csv` 的 GBK 回退还保留了「两个编码都失败才报错」的干净文案。
- `importer.py:255-269` 的 `_parse_float` 把 `isfinite` 放在解析层而不是校验层，注释写清了「inf 打穿 HB-2、nan 静默变 NULL」的因果——这类注释是半年后还有人敢动这段代码的前提。
