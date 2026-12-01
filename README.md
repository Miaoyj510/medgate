# MedGate · 医保智能审核与处方前置 Agent 平台（双闸门）

面向**医院医保办**与**药房前置审核**场景的双闸门前置核查平台。

> **第一道闸门核「钱」**：费用明细与医保目录、限价、支付范围是否对得上。
> **第二道闸门核「药」**：配伍禁忌、剂量异常、适应症是否越界。
> **系统只出线索与依据，结论由药师与医保办给出，全过程留痕可回放。**

本仓库是**求职作品集**项目：一份完整的 PRD（14 章、42 条 FR + 19 条 NFR 编号化）+ 可运行的实现工程（14 个增量，270 条用例，经 8 轮代码评审迭代）。

## 为什么做这个项目

2024 年 11 月国家卫健委《卫生健康行业人工智能应用场景参考指引》（国卫办规划函〔2024〕420 号）列出 84 项场景，其中医疗服务管理领域下分设**医药服务**与**医保服务**两个子域 [1]——本项目的两道闸门正好分别落在第 16/17 项与第 19 项，这是「两套知识库必须分开」的政策依据。

现实中的缺口很清楚：

| 现状 | 缺什么 |
| --- | --- |
| 国家平台：日均处理智能审核案例超 2000 万件、准确率 92% 以上 [3]，2024-09 起覆盖所有统筹地区 [4] | 能力在**结算后与监管侧**，医院开方前用不上 |
| 院端：已有医院跑出可复制结果（处方合格率 75%→95%、拦截率 16.61%、平均审核 ≤45 秒）[15][16] | 多为单点规则，缺**版本治理**与**双岗权限闭环** |
| 规则：两库 88 类规则 + 24.7 万条知识点按批公开 [5][9] | 规则是「文件」不是「可判定条件」 |

**本项目补的就是中间那一层**：规则可判定化 + 版本可治理化 + 双岗签核化 + 全程可回放。

## 不可协商的五条设计纪律

1. **判定在本地规则引擎**，大模型只做要素抽取、归类与依据说明。
2. **目录走确定性查询，不进向量库**；费用侧与用药侧**不共库**——目录的「限定支付范围」回答「医保付不付」，说明书的「禁忌」回答「能不能用」，混库会把支付政策误当医学结论。
3. **线索必须带四要素**：规则编号、依据原文、出处、版本三元组，缺一即丢弃并计数（幻觉率 = 0）。
4. **版本键 = 省份 × 就诊日期 × 年度**，解析不唯一即硬阻断，不得「取最新」兜底（目录版本错用率 = 0）。
5. **结论权在双岗**：费用侧医保办签、用药侧药师签，互斥不可代签；单岗不得直达归档。

## 仓库内容

| 路径 | 内容 |
| --- | --- |
| `PRD-医保智能审核与处方前置Agent平台.md` | **主交付物**：14 章 PRD，含 42 条 FR / 19 条 NFR 编号化、9 张 Mermaid 图、8 张静态原型、评测集构造方案、待验证项清单 |
| `medgate/` | 实现工程（Python 3.11+ / SQLAlchemy / FastAPI 待接入，详见下方「代码结构」） |
| `开发进度.md` | 增量式开发日志：每个增量改了哪些文件、影响到哪些功能与效果、验收口径 |
| `讲解/项目全面讲解.md` | 项目理解手册：为什么做、怎么运转、涉及哪些技术、之后如何改进 |
| `WORKFLOW.md` | 双 Agent 协作规程（实现方 / 评审方各自独立 worktree，合并后跑统一验证） |
| `reviews/` | 评审方的产出：8 轮评审报告 + 对应评审任务书（只审代码，不改实现） |
| `scripts/verify.ps1` / `verify.sh` | 合并验证门：建环境 → 装依赖 → ruff → pytest → 端到端冒烟 |
| `scripts/smoke_catalog.py` | 断言式冒烟：导入 → 双闸门 → 编排 → 双岗签核 → 申诉回环，断言行为数字而非退出码 |
| `scripts/migrate_s2.py` | 结构迁移脚本（报告缺表缺列、回填、歧义列 pending） |
| `.github/workflows/ci.yml` | CI：Python 3.11 / 3.12 跑 ruff + pytest + 冒烟 |
| `.worktrees/` | 评审方的独立 worktree（已在 `.gitignore` 中，不入库） |

## 实现工程当前进度

判定内核已跑通到「双岗签核 → 申诉回环 → 规则转换 → 评测影子」，共 14 个增量：

| 增量 | 内容 | 状态 |
| --- | --- | --- |
| 1.1 | 工程骨架与配置层（凭据不落日志） | ✅ |
| 1.2 | 医保目录结构化层（表结构 + 导入器 + 校验报告） | ✅ |
| 1.3 | 版本键解析（省份 × 就诊日期 × 年度）+ HB-1 硬阻断 | ✅ |
| 1.4 | 目录确定性查询（精确 / 候选集 / 未判定原因） | ✅ |
| 1.5 | 编码映射与编码有效性线索 | ✅ |
| 1.6 | 限定支付范围要素比对（要素是有身份的编码对象，含父子闭包） | ✅ |
| 1.7 | 限价判定（多态、只有可比才出结论）+ 闸门一组合入口 | ✅ |
| 1.8 | 说明书结构化 + 禁忌 / 剂量 / 黑框 / 适应症候选（闸门二） | ✅ |
| 1.9 | DDI 相互作用图谱（药品对 + 数据自带分级 + 库覆盖范围） | ✅ |
| 1.10 | 双闸门编排：并行、汇合降级、三类跨闸门冲突、Handoff 契约 | ✅ |
| 1.11 | 双岗签核与留痕（归档四道闸、签核轮次、代签拦截、审计事件流） | ✅ |
| 1.12 | 申诉复核与六层证据包（快照固化、HB-10 真触发、四类结论） | ✅ |
| 1.13 | 两库规则批次转换流水线 + 版本影响面 + 规则号注册表 | ✅ |
| 1.14 | 四层对照评测集（合成分层构造）+ 离线评测 / 对抗测试 / 影子运行 | ✅ |
| 1.15 | HTTP 服务面 + 启动自检 + Docker 编排（真实进程链路已实测） | ✅ |

当前质量门：**ruff 通过 · pytest 343 passed · 端到端冒烟通过 · CI 绿 · 真实 HTTP 链路与 Docker 容器内链路均实测通过**。

### 代码结构

```
medgate/src/medgate/
├─ config.py / db.py / logging_setup.py     连接与配置基座
├─ models/          目录、编码、要素、说明书、DDI、案件/签核/审计、申诉/证据包、规则批次
├─ catalog/         目录导入 + 版本键解析 + 确定性查询
├─ coding/          院内码 ↔ 医保码映射与编码有效性
├─ elements.py      要素词典与匹配（1.6 与 1.8 共用的临床词汇表）
├─ codes.py         受控枚举唯一来源（线索类别 / 规则号 / 治理类别 / HB / DG / 事件名）
├─ cost/            闸门一：支付范围、限价、组合入口
├─ drugs/           闸门二：说明书、单位归一、用药核查、DDI
├─ orchestration/   编排（并行 / 冲突 / Handoff）、双岗签核、申诉复核
├─ rules/           规则流水线、影响面、命中报表、规则号注册表
├─ evaluation/      评测集合成分层构造、离线评测、对抗测试、影子运行
└─ common/          时间区间与文本归一（多处必须只有一份的实现）
```

### 已知的未闭合项（不粉饰）

| 项 | 现状 |
| --- | --- |
| 服务鉴权 | 接口层已有 1.15，但**身份仍来自静态登记表**，无真实账户体系；生产前必须接权限模型（PRD 9.8） |
| 大模型层 | 要素抽取 / 归类 / 依据说明的 LLM 调用尚未接入，当前全部由确定性规则产出 |
| 评测集规模 | 合成分层构造已实现，但样本量远低于 PRD 目标的 1,200 条，且金标与判定实现同源，存在自我实现风险 |
| 规则台账 | 规则号仍是代码内占位值，未接两库正式台账编号（注册表已就位，待替换） |
| 权限模型 | 签核资格来自静态登记表，非真实账户体系；接入前不得用于生产签核 |
| 生产形态 | 院内私有化部署、高可用与备份（PRD 13.8）未落地 |

## 本地运行

开发态默认 SQLite，**免装数据库**；大模型不调用也不影响判定链路。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e "./medgate[dev]"

# 1) 建表 + 灌入脱敏种子（顺序无关，命令与文件一一对应）
$py = ".\.venv\Scripts\python.exe"
& $py -m medgate.cli init-db
& $py -m medgate.cli import-catalog        --file medgate/seed/catalog_sample.csv
& $py -m medgate.cli import-codes          --file medgate/seed/codes_sample.csv
& $py -m medgate.cli import-aliases        --file medgate/seed/catalog_aliases.csv
& $py -m medgate.cli import-mappings       --file medgate/seed/mappings_sample.csv
& $py -m medgate.cli import-prices         --file medgate/seed/price_sample.csv
& $py -m medgate.cli import-scope-elements --file medgate/seed/scope_elements_sample.csv
& $py -m medgate.cli import-labels         --file medgate/seed/drug_labels_sample.csv
& $py -m medgate.cli import-ddi-libraries  --file medgate/seed/ddi_libraries_sample.csv
& $py -m medgate.cli import-ddi-rules      --file medgate/seed/ddi_rules_sample.csv
& $py -m medgate.cli import-ddi-scope      --file medgate/seed/ddi_scope_sample.csv
```

> 种子文件里的日期落在 2026 年，示例案件的就诊日期是 2026-03-14。
> **数据库结构有变化时请删掉 `medgate/data/*.db` 重建**，或用
> `python scripts/migrate_s2.py --apply` 加列并回填（报告会列出无法自动回填的行）。

### 跑一件完整业务件（受理 → 双闸门 → 双岗 → 申诉）

```powershell
# 受理 + 编排：两闸门并行、跨闸门冲突检测，并把案件与 handoff 快照落库
& $py -m medgate.cli review-case --file medgate/seed/case_sample.json

# 签核前要先登记资格，否则一律拒绝（HB-9 含代签）
& $py -m medgate.cli register-signer --actor "李医保" --role "医保办审核员"
& $py -m medgate.cli register-signer --actor "张药师" --role "临床药师"

# 双岗各签一次
& $py -m medgate.cli sign --case CASE-2026-0001 --gate cost --role "医保办审核员" --actor "李医保" --conclusion agree --reason "费用侧已核"
& $py -m medgate.cli sign --case CASE-2026-0001 --gate drug --role "临床药师"   --actor "张药师" --conclusion agree --reason "用药侧已核"

# 此时 case-status 仍是 archivable=False —— 跨闸门冲突未裁决
& $py -m medgate.cli case-status --case CASE-2026-0001

# 冲突须两岗各签一次 cross，才算裁决完成
& $py -m medgate.cli sign --case CASE-2026-0001 --gate cross --role "医保办审核员" --actor "李医保" --conclusion agree --reason "共同裁决之一"
& $py -m medgate.cli sign --case CASE-2026-0001 --gate cross --role "临床药师"   --actor "张药师" --conclusion agree --reason "共同裁决之二"
& $py -m medgate.cli case-status --case CASE-2026-0001     # archivable=True

# 医师对某条线索申诉 → 六层证据包 → 四类结论之一
& $py -m medgate.cli appeal-submit --case CASE-2026-0001 --clue "fee_line:L1" --role "医保办审核员" --reason "该明细属合理用药" --action "撤销线索"
& $py -m medgate.cli appeal-pack   --appeal 1
& $py -m medgate.cli appeal-decide --appeal 1 --decision "撤销线索" --actor "李医保" --role "医保办审核员" --reason "临床必要性成立"
```

也可以只看单侧：`review-fee`（闸门一）、`review-prescriptions`（闸门二）、
`query-catalog`（目录确定性查询）、`resolve-version`（版本键解析）。

### 规则与评测

```powershell
& $py -m medgate.cli --help          # 全部命令
```

规则流水线的 S1/S2 走 CLI（`import-ddi-*` 之外的 `import-rule-*` 见 `--help`），
S3~S8 与影响面、评测集、对抗测试、影子运行目前是库级 API：

```python
from medgate.rules import impact_analysis, import_rule_candidates, suspected_false_positives
from medgate.evaluation import build_evaluation_set, run_adversarial_suite, run_offline_evaluation, run_shadow
```

### 合并后统一验证（**verify 未通过 = 合并未完成**）

```powershell
.\scripts\verify.ps1        # Windows
bash scripts/verify.sh        # Linux / CI
```

冒烟脚本断言的是**行为数字**而不是退出码：目录 24 行 → 入库 21 / 异常 3 / 警告 1、
闸门一覆盖 3/3、DDI 药对 3 对已核 3、编排冲突 3 处、双岗与申诉回环跑通。

## 关键指标口径（公开对标 vs 自建目标分列）

| 指标 | 公开对标 | 本项目自建目标 |
| --- | --- | --- |
| 事前提醒接入率 | 全国 71%（三级 92% / 一级及以下 64%）[6] | 试点机构 100% 接入 |
| 拦截率 | 16.61%（云梦县，2026 年 1—7 月）[16] | 观察带 12%—18% |
| 处方合格率 | 75%→95%（临泽县）[15] | 试点基线 +5 个百分点 |
| 幻觉率 / 越权召回率 / 目录版本错用率 | 未找到可比公开口径 | **均为 0** |

> 金额与比率**不可跨口径混用**：「智能审核准确率 92%」属医保侧审减口径，「拦截率 16.61%」属院方药学口径。

## 合规声明

- 本产品**不做**自动拒付、自动扣款、「AI 认定违规」、AI 诊断与处方生成——处方须由接诊医师本人开具（《互联网诊疗监管细则（试行）》第二十一条 [21]）。
- 生成内容须显式 + 隐式标识，并完成算法备案与安全评估 [23][24]。
- 生产形态为**院内私有化**，数据不出院；出域仅限白名单字段并逐次留痕。
- 仓库内的目录、编码、说明书与评测数据**均为脱敏或合成示例**，不是真实医保目录或药品数据；接入真实数据前须核实各数据集的许可条款。

## 资料来源

全部公开来源编号见 PRD 第 14.2 节（共 27 条，含发布方与时间）；无法核实的事项如实列在 14.3.2「确认不存在」清单中。标注约定：`[A]` 政策原文与官方口径、`[B]` 机构一手披露、`[C]` 报道转述、`[S]` 学术论文与开源数据集（许可需单独核实）、`[D]` 本项目自建口径。

## 免责声明

本仓库为个人求职作品集项目，用于展示产品设计与工程实现思路，**不用于真实医疗场景的诊疗、医保审核或拒付决策**。任何生产使用须另行完成合规评估、等保备案与院内验证。
