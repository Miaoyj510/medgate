# 评审报告 · MedGate 增量 1.1 + 1.2

- **评审范围**：增量 1.1（`config.py` / `db.py` / `logging_setup.py` / `test_config.py` / `test_db.py`）、增量 1.2（`models/catalog.py` / `catalog/importer.py` / `cli.py` / `seed/` / `test_catalog_import.py`）、仓库机制（`scripts/verify.{ps1,sh}` / `scripts/smoke_catalog.py` / `.github/workflows/ci.yml` / `.gitignore` / `WORKFLOW.md` / `开发进度.md`）。只评审代码与实现，不评审 PRD 口径与文档结构。
- **评审提交**：`afd44c0`（分支 `review/medgate-v1`）。main 上多出的 `9d28401` 已核对，仅改 `开发进度.md` 协作机制表 4 行，不涉及代码；本报告引用的 `开发进度.md` 行号在两分支一致。
- **验证方式与结果**：在 review worktree 实跑 `scripts/verify.ps1`（MEDGATE_PYTHON 指向 3.12.14，PIP_INDEX_URL 走清华镜像）：ruff `All checks passed!` → pytest 16 条全过（退出码 0；`addopts="-q"` 与命令行 `-q` 叠加成 `-qq`，"16 passed" 文本被吞，只见 16 个点）→ 冒烟「24 行 → 入库 21 / 异常 3 / 警告 1，别名 6 条」→ 全部通过，退出码 0。本次运行重建了 `.venv`，等价于验证了「删掉 .venv 的干净环境」路径。另用 `.testtmp/review_repro.py`（未跟踪，不入库）对 15 个边界做了实机复现，下文所有阻断项与多数建议项均有复现输出支撑，复现命令见第五节。

## 一、结论（一句话）

**需修改后合并**——配置层、事务边界、红线存储约束（限价不公开不落值、跨版本不算重复）扎实且测试断言的是行为，但导入器对真实世界输入（Excel 数值单元格、空行、无别名类型列、非有限价格）存在 5 个已复现的缺陷，且声称支持的 `.xlsx` 因缺依赖根本不可用，而全 CSV 的测试让 CI 对此全绿。

红线符合性核对（B 项清单）：

| 红线 | 结论 |
| --- | --- |
| FR-CAT-02 目录不进向量库 | ✅ `pyproject.toml` 无任何向量依赖（pgvector/faiss 均未引入），`embedding_dim` 只是配置整数；目录五表全走关系查询 |
| FR-COST-03 / HB-2 限价不可得→不可判定 | ✅ 存储层已落地：`importer.py:260-261` 不公开即清空价格，`test_catalog_import.py:64-70` 断言库内为 None。⚠️ 但阻断项 B5 的 inf 价格入库会在下游判定侧打穿这条红线 |
| NFR-01 四要素序列化留位 | ✅ `source_ref`（出处）、`catalog_version`（版本）、`restriction_text`（依据原文候选）均在表内；线索序列化结构属后续增量，本轮未涉及 |
| NFR-03 三维版本键 | ✅ 字段齐全：`catalog_version` + `price_version` + `region_code`，唯一约束含版本。⚠️ 但 `drug_catalog.limit_price` 与 `price_standard.limit_price` 双份限价语义未定，见待确认 Q1 |
| PV-5~PV-9 凭据与真实数据 | ✅ `.env` 未跟踪（`git status --ignored` 实测只有 `.venv/` 与 egg-info），`public_fingerprint()` 不泄密（有测试），种子数据全部标注「示例数据（非真实目录）」、无患者信息。⚠️ 但 `repr(Settings)` 含明文密钥（S2）、`check_connection()` 可回显含密码的连接串（S1），两条已复现的暴露路径建议在 1.3 接 /health 前修掉 |
| 9.4 目录侧与说明书侧物理隔离 | ✅ 本轮只有目录侧表，未违反；`db.py` 单引擎基座不阻止后续隔离，但也没有强制隔离，说明书侧落地时需要第二引擎/库，提请实现方注意 |

## 二、阻断项（必须改才能合并）

| 编号 | 文件:行 | 问题 | 为什么是问题（触发条件） | 建议改法 |
| --- | --- | --- | --- | --- |
| B1 | `medgate/pyproject.toml:10-20`；`medgate/src/medgate/catalog/importer.py:125` | 声称支持 `.xlsx`，但 `openpyxl` 不在依赖里 | 全新环境导入任何 `.xlsx` 直接 `ModuleNotFoundError: No module named 'openpyxl'`（已复现）。`开发进度.md:60` 承诺「接真实医保目录附件时无需改代码」，而真实附件恰是 Excel；测试与冒烟全用 CSV，CI 对此全绿——典型的 CI 假绿 | 依赖加 `openpyxl==3.1.5`（与现有钉版本风格一致），并补一条 xlsx 导入测试（可用 openpyxl 在 `.testtmp/` 现写一个最小 xlsx）；否则删掉 xlsx 支持并同步改文档 |
| B2 | `medgate/src/medgate/catalog/importer.py:363-372` | 别名查重用原始 `alias_type`（可为 `""`），落库却用 `alias_type or "通用名"`，键不一致 | 别名文件缺「别名类型」列（或该列为空）时：首次导入落库为「通用名」，二次导入仍按 `""` 查→查不到→再插→`IntegrityError: UNIQUE constraint failed`，整个事务回滚（已复现）。直接打脸「重复导入幂等」的承诺，且真实院内别名表经常没有类型列 | 在 `importer.py:353` 取完值后立即归一：`alias_type = str(...).strip() or "通用名"`，查重与落库用同一个值。补「无类型列别名文件二次导入」测试（现有 `test_alias_import` 只导一次，种子又恰好列列齐全，所以漏网） |
| B3 | `medgate/src/medgate/catalog/importer.py:314-317` | 文件内查重键 `"|".join([...])` 直接拼接原始值，未做 `str()` | Excel 数值单元格（规格列填 `0.25`、版本列填 `2026` 都是常见写法）经 openpyxl 读出是 float/int，`join` 抛 `TypeError: sequence item 3: expected str instance, float found`，**整批导入崩溃**而非单行报错（已用 mock read_rows 复现该代码路径）。B1 修好接上真实 Excel 后此雷必炸 | 键构造改为 `"|".join(str(row.get(f) or "").strip() for f in ("catalog_version","generic_name","dosage_form","spec"))`，与 `_to_entry` 的 str+strip 归一保持一致。注意 float `20.0` 会变 `"20.0"`，与文本 `"20"` 不算同键——如需更强归一可在 `_map_row` 里对数值做格式化，先保证不崩 |
| B4 | `medgate/src/medgate/catalog/importer.py:298`（`enumerate(rows, start=2)`）；`importer.py:122-123`（DictReader 吞空行）、`importer.py:135`（xlsx 过滤空行） | 报告行号是「过滤后序号」，不是源文件物理行号 | CSV 中间有空行时 DictReader 跳过、xlsx 空行被 `continue`，之后所有 `row_no` 整体前移。已复现：物理第 4 行的缺通用名错误被报告为「第3行」。报告的核心价值是「异常在哪」，行号错位会指使人改错行——医保目录场景下这是数据事故入口 | `read_rows` 改为返回 `(物理行号, row)` 序列：CSV 用 `csv.reader` 自行计数（或 `DictReader.line_num`），xlsx 用 `enumerate(ws.iter_rows(min_row=2), start=2)` 先编号再过滤空行；`import_catalog`/`import_aliases` 用传入的行号。补含空行文件的行号断言测试 |
| B5 | `medgate/src/medgate/catalog/importer.py:198-204`（`_parse_float`）、`importer.py:241`（只查负数） | `float()` 接受 `"nan"` / `"inf"` / `"Infinity"`，校验层放行非有限价格 | 已复现：支付标准填 `inf` 的行 invalid=0 正常入库，库内 `limit_price=inf`；填 `nan` 的行在 SQLite 里静默变 NULL（`price_public=True` 却无价格）。inf 会让下游任何「价格≤限价」判定恒真，直接打穿 HB-2 限价闸门；校验层的职责就是挡脏数据，这是分级漏洞不是口味 | `_parse_float` 里 `v = float(...)` 后加 `if not math.isfinite(v): return None`（返回 None 后现有「无法解析为数字」error 分支自然接管）；或单独报 error「支付标准必须为有限数值」。补 nan/inf 用例 |

## 三、建议项（可以改，不阻塞）

| 编号 | 文件:行 | 问题 | 建议 |
| --- | --- | --- | --- |
| S1 | `medgate/src/medgate/db.py:80-81` | `check_connection()` 把 `str(exc)` 原样返回。已复现：`DATABASE_URL` 笔误缺 `://` 时，`ArgumentError: Could not parse SQLAlchemy URL from string 'postgresql+psycopg:medgate:supersecretpw@db:5432/medgate'` **连密码一起**进入返回值；该函数是规划中 /health 的数据源（`开发进度.md:34`），届时即成对外泄露口（PV-5） | 返回值只给异常类型名或通用文案（如「连接失败，详见日志」），完整异常走 `logger.debug(exc_info=True)`。1.3 接 /health 前务必修 |
| S2 | `medgate/src/medgate/config.py:45` | `minimax_api_key` 是普通 `str`，已复现 `repr(Settings)` 含明文密钥。任何一处 `log.info(settings)`、异常栈带 locals、调试打印都会泄密（PV-5 潜在路径；`public_fingerprint` 本身是安全的） | 改 `SecretStr`。注意联动：`config.py:84` 与 `:101` 的 `bool(self.minimax_api_key)` 要改成 `bool(self.minimax_api_key.get_secret_value())`（SecretStr 空串对象本身为真），并给 repr 不泄密补一条测试 |
| S3 | `medgate/src/medgate/catalog/importer.py:381-382` | 别名「更新」分支只 `updated += 1`，不改任何字段。已复现：别名规格 0.25g→0.5g 再导入，报告 updated=1，库内仍是 0.25g——报告说更新、实际没改，静默保留旧数据 | 与 `import_catalog` 更新分支对齐：setattr `dosage_form`/`spec`/`source_ref`/`norm_key`；补「别名修正后再导入」测试 |
| S4 | `medgate/src/medgate/catalog/importer.py:122`（CSV 硬编码 utf-8-sig）、`importer.py:137`（xlsx 行短于表头） | ① Excel 默认「CSV ANSI」导出是 GBK，已复现 `UnicodeDecodeError` 裸崩（traceback 带路径）；② xlsx 畸形文件行短于表头时 `raw[i]` 会 IndexError | ① 捕获 UnicodeDecodeError 后按 gbk 重试一次，或报「文件编码不支持，请另存为 UTF-8」的干净错误；② 改 `{h: raw[i] if i < len(raw) else None ...}` 容错。BOM 本身 utf-8-sig 处理是对的 |
| S5 | `medgate/src/medgate/catalog/importer.py:211-254`；`medgate/src/medgate/models/catalog.py:32-43` | 只校验 restriction_text 长度。已复现：200 字符通用名（>String(128)）在 SQLite 照常入库——SQLite 不强制 VARCHAR 长度，生产 PostgreSQL 会整批炸，开发/生产行为不一致 | validate_row 按模型 String 上限补长度校验（generic_name 128、dosage_form/spec 64、catalog_version 32 等），超长报 error |
| S6 | `medgate/src/medgate/catalog/importer.py:177` | 日期格式实测：`2026年1月1日`、`2026/1/1`、`2026.1.1` 都能解析（strptime 容忍非补零，这块做得好），但非补零 ISO `2026-1-1` 被 DATE_RE 挡掉后落不进任何 fallback，报 error | fallback 元组加 `"%Y-%m-%d"` 即可覆盖 `2026-1-1`。当前行为是显式报错不是静默丢，故不阻塞 |
| S7 | `medgate/src/medgate/db.py:31` | `split("sqlite:///")` 不识别 `sqlite+pysqlite:///` 驱动前缀与查询参数。本机 Windows/py3.12 实测驱动前缀竟被 pathlib 拼接侥幸落到正确目录（无垃圾目录），但 POSIX 下会在 cwd 建出 `sqlite+pysqlite:` 垃圾目录且真实父目录未必建出——平台间行为不一致 | 用 `sqlalchemy.engine.make_url(url)` 取 `.database` 再建目录，天然覆盖驱动前缀、`:memory:`、查询参数。相对路径/`:memory:`/Windows 绝对路径/带盘符路径现有实现实测均正确 |
| S8 | `medgate/src/medgate/catalog/importer.py:319-321`、`:338`、`:70` | 报告语义三处小毛病：① 重复提示写「通用名+剂型规格相同」但键含 catalog_version，跨版本不误判（行为对、文案误导）；② `by_version` 只计新增不计更新，重导入时全为 0 易误读；③ `skipped` 字段从未被赋值，to_text 永远打印「跳过：0」 | ① 文案补「同目录版本下」；② by_version 更新分支也累加（或改名 inserted_by_version）；③ 删掉 skipped 或赋予真实语义 |
| S9 | `medgate/tests/test_db.py`、`medgate/tests/test_catalog_import.py`、`medgate/tests/test_config.py:4-10,26-33` | 测试缺口与弱点：① `session_scope` 回滚无测试（我手工复现确认行为正确）；② 别名二次导入幂等无测试（B2 因此漏网）；③ 空文件/只有表头/含空行/数值单元格/nan/超长字段均无用例；④ `test_defaults_are_dev_and_sqlite` 依赖宿主机环境（若全局设了 DATABASE_URL/APP_ENV 会假红）；⑤ `test_invalid_values_are_rejected` 用 `except Exception: return`，任何无关异常都算通过，且没测 LOG_LEVEL/LLM_MODE 非法值 | ①②③ 补用例（断言行为，沿用现有 `.testtmp/`+uuid 模式）；④ 用 monkeypatch.delenv 隔离；⑤ 改 `pytest.raises(ValidationError)` 并参数化三个字段 |
| S10 | `.github/workflows/ci.yml:10`、`scripts/verify.sh:8-11`、`ci.yml:19-26` | ① CI 只有 ubuntu，开发机是 Windows，路径/编码/盘符差异（如 S7）CI 永远测不到；② verify.sh 无 Python>=3.11 守卫（verify.ps1 有），老系统上靠 pip 报错兜底；③ CI 内联步骤而非调用 verify.sh，两处将来会漂移；④ push(feature/**)+pull_request 会对同一分支双跑 | ① 矩阵加 `windows-latest`（至少 3.12 一格）；② verify.sh 补版本检查；③ CI 直接 `bash scripts/verify.sh` 单一事实源（setup-python 后 python3 即矩阵版本）；④ push 只留 main，其余交给 PR（可选） |
| S11 | `开发进度.md:27,65`；`WORKFLOW.md:73` | 文档与代码不符：① 声称「pytest 15 passed」，实际 16 条（4+4+8，main 分支同样写 15）；② 1.1 表格「7 条用例」漏了 afd44c0 新增的建目录测试（实为 8）；③ WORKFLOW 说冒烟是「init-db / import-catalog / catalog-stats」，实际 smoke_catalog.py 调库函数 import_catalog+import_aliases，根本不走 CLI | 数字与描述同步。冒烟描述建议如实写「库级导入冒烟（目录+别名），断言计数与异常字段」 |
| S12 | `medgate/src/medgate/cli.py:43,53,97-107` | ① 数据异常退出码 2 与 argparse 用法错误退出码 2 同值，脚本无法区分「文件有异常行」和「命令敲错」；② main() 不捕获业务异常，文件不存在/编码错误直接 traceback（带内部路径）给用户。种子文件刻意含 3 条异常→CLI 导入种子必退 2（已复现），冒烟走库函数不受影响（这个设计是对的），但 CI 或运维脚本若直接调 CLI 会误判 | ① 数据异常改退 1（或文档明示 2 的语义）；② main() 包一层 `except (FileNotFoundError, ValueError, UnicodeDecodeError)` 打印干净错误退 1 |
| S13 | `medgate/.env.example:11`；`medgate/src/medgate/catalog/importer.py:353-357` | ① 模板用相对路径 `sqlite:///./data/medgate.db`，落库位置随 CWD 漂移（config.py 默认值是绝对路径，两者不一致）；② `import_aliases` 表头只认字面「别名/通用名/剂型/规格」，不走 FIELD_ALIASES，别名文件写「通用名称」就全行报错，与目录导入器的容错度不一致（可选） | ① 模板注释说明相对路径相对 CWD，或改绝对占位；② import_aliases 复用 `_normalize_header` |

## 四、待确认（可能是设计取舍，请实现方回答）

| 编号 | 文件:行 | 你的疑问 | 两种可能改法 |
| --- | --- | --- | --- |
| Q1 | `medgate/src/medgate/models/catalog.py:40,42` vs `:88-104`、`:73-85` | `drug_catalog.limit_price`（无 price_version/region 维度）与 `price_standard.limit_price`（三维齐全）并存，`protocol_period` 字符串与 `drug_protocol` 表并存。1.3/1.4 的确定性查询以哪份为权威？若读 entry 级限价，NFR-03 三维版本键就被绕过了 | A：entry 级字段明确降级为「导入暂存/全国默认」，查询一律走 price_standard+drug_protocol，文档写死；B：删 entry 级冗余字段，导入时直接拆写子表 |
| Q2 | `medgate/src/medgate/models/catalog.py:40,100` | 限价用 Float。医保限价判定是边界比较（价格==限价、超限价几分钱），浮点误差在 HB-2 场景可能误判。是取舍（SQLite 无真 Decimal）还是疏忽？ | A：改 `Numeric(12,4)`（SQLite 下接受 warning，PG 下精确）；B：整数「分」存储，展示层除 100。若坚持 Float，请在判定侧写明容差策略 |
| Q3 | `medgate/src/medgate/catalog/importer.py:231-234` | 甲乙类只认「甲」「乙」，真实目录文件常写「甲类」「乙类」，当前一律 error 不入库。是刻意严格（逼上游清洗）还是别名表漏了值归一？ | A：值归一 `甲类→甲`（与表头别名同思路）；B：保持严格，但在报告 message 里提示「请清洗为甲/乙」，并写进导入规范 |
| Q4 | `medgate/src/medgate/catalog/importer.py:128` | xlsx 只读 `wb.active` 单 sheet。真实目录附件多 sheet（西药/中成药/协议期分列）时静默只导第一个。本轮是否刻意只做单 sheet？ | A：本轮明确单 sheet，遇多 sheet 报 warning 提示；B：加 `--sheet` 参数或遍历全部 sheet |

## 五、验证与复现命令

全部在 `D:\桌面\AIagent_project\医疗项目-review`（分支 review/medgate-v1，提交 afd44c0）执行。

**1）全量验证（实跑通过）**

```powershell
$env:PIP_INDEX_URL = "https://pypi.tuna.tsinghua.edu.cn/simple"
$env:MEDGATE_PYTHON = "C:\Users\DELL\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
powershell -NoProfile -ExecutionPolicy Bypass -File ".\scripts\verify.ps1"
# 实测：ruff All checks passed! → pytest 16 点全过（-qq 吞掉汇总文本）→
# 冒烟通过：24 行 → 入库 21 / 异常 3 / 警告 1，别名 6 条 → 全部通过，退出码 0
# 本次运行重建了 .venv，干净环境路径已验证
```

**2）种子计数核对**：`seed/catalog_sample.csv` 数据行 2–25 共 24 行；异常=第22行缺通用名、第23行日期倒置、第24行与第2行重复（NRDL-2025 阿莫西林胶囊）；警告=第25行限价不公开却带价格；NRDL-2024 入库 5、NRDL-2025 入库 16。与测试/冒烟断言 24/21/3/1 逐项一致，无静默失效。

**3）阻断项复现**（完整脚本在 `.testtmp/review_repro.py`，未跟踪；用 `.venv/Scripts/python.exe` 运行，产物落 `.testtmp/`）：

```text
B1  read_rows(任意.xlsx) → ModuleNotFoundError: No module named 'openpyxl'
    （importlib.util.find_spec("openpyxl") is None）
B2  无「别名类型」列的别名 CSV 导两次 → 第二次 IntegrityError: UNIQUE constraint failed:
    drug_catalog_alias.alias_type, alias_name, generic_name（事务回滚，库内仍 1 条）
B3  mock read_rows 返回 规格=0.25(float) 的行 → TypeError: sequence item 3: expected str instance, float found
B4  表头/正常行/空行/缺通用名行 的 CSV → 报告 row_no=3，物理行号应为 4
B5  支付标准=inf 行 → invalid=0 入库，库内 limit_price=inf；nan 行 → 库内静默变 NULL
```

**4）建议项复现要点**：

```text
S1  DATABASE_URL='postgresql+psycopg:medgate:supersecretpw@db:5432/medgate'（缺://）
    → check_connection() 返回文本含 supersecretpw（ArgumentError 回显整串）
S2  MINIMAX_API_KEY=super-secret-repro → 'super-secret-repro' in repr(Settings()) == True
S3  别名规格 0.25g→0.5g 再导入 → updated=1 但库内仍 0.25g
S4  GBK 编码 CSV → UnicodeDecodeError 裸崩
S5  200 字符通用名 → invalid=0，SQLite 库内长度 200
S6  _parse_date('2026-1-1')=None；'2026年1月1日'/'2026/1/1'/'2026.1.1' 均正确
S7  ensure_sqlite_dir 相对/:memory:/Windows绝对/带盘符 实测 OK；驱动前缀本机侥幸 OK（见正文）
```

**5）回归确认（此前修过的点未退化）**：

```text
catalog-stats：NRDL-2024 | 5 | 0，NRDL-2025 | 16 | 3 —— 限价不公开条数是整数，无 True 退化，退出码 0
session_scope：scope 内抛异常后库内 0 行 —— 回滚正确、连接释放（dispose 后无泄漏迹象）
CLI import-catalog 种子文件退出码=2（刻意异常样本所致，冒烟走库函数不受影响）
git status --ignored --short：仅 .venv/ 与 medgate/src/medgate.egg-info/；.env 不存在、未跟踪；
git ls-files 敏感模式扫描仅命中 .env.example（模板，密钥为空占位）
```

**6）环境说明**：直连 github.com 不通，推送走 `-c http.proxy=http://127.0.0.1:7897`；系统 python 3.9 不满足 >=3.11，全程用 MEDGATE_PYTHON 指定的 3.12.14；测试临时目录用仓库内 `.testtmp/`（本机系统临时目录有 PermissionError）。无环境原因导致的验证失败。

## 六、做得好的地方（具体到文件与做法）

- `scripts/smoke_catalog.py:3-4,50-63`：冒烟明确「断言期望行为，不是退出码」，并精确断言异常字段集合 `["duplicate","effective_to","generic_name"]`——种子刻意留脏行而 CI 不误红，这个设计直接化解了 CLI 退 2 与 CI 的冲突。
- `medgate/src/medgate/catalog/importer.py:260-261` + `tests/test_catalog_import.py:64-70`：HB-2「限价不公开不落任何价格值」落成代码+库内状态断言，不是只断言报告文案；`importer.py:243-245` 对「不公开却带价格」只告警不覆盖，分级纪律清楚。
- `medgate/src/medgate/models/catalog.py:23-26` + `tests/test_catalog_import.py:55-61`：业务唯一键含 `catalog_version`，跨版本同名不算重复有专门测试；`test_removal_case_exists_only_in_old_version` 用调出品样本断言版本语义，种子设计用心。
- `medgate/tests/conftest.py:6-13`：autouse 前后双重 `cache_clear()+dispose_engine()`，配置单例与引擎复用这两个最易互相污染的点被系统性隔离；`test_catalog_import.py:16-30` 用仓库内 `.testtmp/`+uuid+rmtree，绕开本机临时目录权限问题且不清理残留。
- `medgate/src/medgate/config.py:91-102` + `tests/test_config.py:36-42`：`public_fingerprint()` 只给 scheme/布尔指纹，且有「明文密钥不出现在摘要」的负向断言；`llm_enabled` 双条件（api 模式+有 key）杜绝误外发。
- `medgate/src/medgate/db.py:60-71`：`session_scope()` 提交/回滚/关闭三段式正确（异常路径实测回滚干净）；`db.py:23-37` 建目录修复让全新检出与 CI 免手工 mkdir，且配了专门测试（afd44c0）。
- `medgate/src/medgate/cli.py:62,98-104`：限价不公开统计用 `case+sum` 保证 SQLite 下返回整数（回归确认无 True 退化）；stdout/stderr 主动 reconfigure UTF-8，照顾 GBK 控制台。
- `medgate/src/medgate/catalog/importer.py:122,177`：CSV 用 utf-8-sig 可靠吃 BOM；日期 fallback 覆盖中文/斜杠/点号且 strptime 天然容忍非补零（`2026年1月1日` 实测通过）。
- `medgate/seed/catalog_sample.csv`：24 行全标注「示例数据（非真实目录）」，价格为明显虚构值，无患者信息；异常样本恰好覆盖每条校验分支，警告样本与 error 样本分级清晰。
- `.gitignore`（根+medgate 双层）：`.env`/`data/`/`*.db`/`.testtmp/`/`.venv/`/worktree 目录全覆盖，`git status --ignored` 实测无漏网敏感文件。
