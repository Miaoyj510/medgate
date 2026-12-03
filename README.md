# MedGate · 医保智能审核与处方前置 Agent 平台（双闸门）

面向**医院医保办**与**药房前置审核**场景的双闸门前置核查平台。

> **第一道闸门核「钱」**：费用明细与医保目录、限价、支付范围是否对得上。
> **第二道闸门核「药」**：配伍禁忌、剂量异常、适应症是否越界。
> **系统只出线索与依据，结论由药师与医保办给出，全过程留痕可回放。**

本仓库是**求职作品集**项目：一份完整的 PRD（14 章、42 条 FR + 19 条 NFR 编号化）+ 可运行的实现工程（29 个增量——1.29 分片进行中，603 条用例，经 **14 轮**代码评审迭代，产出 **12 份**评审报告 —— 第 9 轮与第 13 轮未单独出报告，第 9 轮内容并入第 10 轮补审）+ 一个**可点的演示工作台**。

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
| `medgate/` | 实现工程（Python 3.11+ / SQLAlchemy / FastAPI 服务面已接入，详见下方「代码结构」） |
| `medgate/src/medgate/webui/` | **演示工作台**（原生 HTML/CSS/ES 模块，零构建、零 npm、离线可用），由 FastAPI 直接托管在 `/console/` |
| `docs/shots/` | 演示工作台截图（作品集用） |
| `开发进度.md` | 增量式开发日志：每个增量改了哪些文件、影响到哪些功能与效果、验收口径；含**42 条 FR 三态对照表** |
| `讲解/项目全面讲解.md` | 项目理解手册：为什么做、怎么运转、涉及哪些技术、之后如何改进 |
| `WORKFLOW.md` | 双 Agent 协作规程（实现方 / 评审方各自独立 worktree，合并后跑统一验证） |
| `reviews/` | 评审方的产出：12 份评审报告 + 对应评审任务书（只审代码，不改实现） |
| `scripts/verify.ps1` / `verify.sh` | 合并验证门：建环境 → 装依赖 → ruff → pytest → 端到端冒烟 |
| `docs/演示脚本.md` | **5 分钟演示脚本**：分镜 + 台词 + 边界说明 + 可能被追问的三个问题 |
| `scripts/demo.ps1` / `demo.sh` / `demo_seed.py` | **一键起演示**：建演示库 → 灌种子 → 发布示例规则 → 受理 7 件不同状态的演示案 → 起 `/console/`（服务就绪后才开浏览器） |
| `scripts/demo_ui_check.py` | **演示工作台的界面端到端自检**：真浏览器跑一遍六个动作，逐项打勾（缺 playwright / Chrome 时跳过） |

> **CLI 的信任边界（评审第 11 轮 Q-2' 裁决）**：CLI 是**受信任的运维面** ——
> 能执行 CLI 的 shell 本来就握有数据库连接，令牌守不住这种对手。
> 但"**谁能发布规则**"仍按资格表判定，CLI 与 HTTP 走**同一条**校验。
> 生产部署时 CLI 只应授予运维账号，不应下发给业务用户。
| `scripts/smoke_catalog.py` | 断言式冒烟：导入 → 双闸门 → 编排 → 双岗签核 → 申诉回环，断言行为数字而非退出码 |
| `scripts/migrate_s2.py` | 结构迁移脚本（缺表缺列**由模型与库的实际 diff 推导**，不再手写列清单；回填、歧义列 pending） |
| `.github/workflows/ci.yml` | CI：Python 3.11 / 3.12 跑 ruff + pytest + 冒烟 |
| `.worktrees/` | 评审方的独立 worktree（已在 `.gitignore` 中，不入库） |

## 实现工程当前进度

判定内核已跑通到「双岗签核 → 申诉回环 → 规则台账接线 → 评测影子 → HTTP 服务面 → 演示工作台」，共 29 个增量（1.29 分片进行中）：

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
| 1.16 | 目录与编码尾账（编码库月度差异清单 / 协议期判定 / 价格项目新旧映射） | ✅ |
| 1.17 | 用药侧尾账（疗程维度 / 适应症双向匹配 / 严重程度策略 / 院内约束层） | ✅ |
| 1.18 | 人工侧尾账（双向提醒 / 案件回放 / 超时升级 / 证据包补厚 / 规则迭代看板） | ✅ |
| 1.19 | LLM 要素抽取层（云端 MiniMax API + HB-8 注入防护 + DG-4 要素缺失清单） | ✅ |
| 1.20 | 评测扩规模 + 外部标注通道 + 并发压测 | ✅ |
| 1.21 | 第 10 轮评审 13 条阻断的落实：规则台账**接入判定**、接口**凭据**、就绪判定到**列级**、阻断件**入卷留痕** | ✅ |
| 1.22 | 演示工作台（案件 / 台账 / 评测三页）+ 评测金标四处口径修正 + 一键演示脚本 | ✅ |
| 1.23 | 第 11 轮评审 11 条阻断的落实：台账线索**端到端**成立、语气判定不串味、签核闭环、评测门不自证、写端点全覆盖凭据 | ✅ |
| 1.24 | 演示工作台的六个动作：复议裁定 / 归档 / 证据包 / 审计轨迹 / 规则人工确认与发布 / 跑影子（+ 三个前端实测缺陷） | ✅ |
| 1.25 | 第 12 轮评审 5 条阻断的落实：要素语气在带空格文本上不错位、否定诊断出**可处置的线索**、矛盾记载判未判定、台账**新增限定**真的参与判定、读端点凭据口径统一 | ✅ |
| 1.26 | 演示包收尾：7 件不同状态的演示案 + 首屏导览 + 5 分钟演示脚本 + 一键脚本实测 | ✅ |
| 1.27 | 第 14 轮评审 2 条阻断的落实：双免除件归档须**简化确认**（闸①'）、语气窗口补换行与后置标记、4 条裁决成文、裁决落地机械核对 | ✅ |
| 1.28 | 演示自检可信化：受理后**自动选中新件**、同页连续受理不撞 409、自检 ① 改**真判定**且不再静默崩（+ 11 条静态用例） | ✅ |
| 1.29 | 第 14 轮遗留 10 条建议的落实（**分片进行中**）：A = 公开面 `/catalog/query` 非法用途 500→**422** / `verify.sh` 不再叠 `-qq` / 存量弱令牌**轮换指引**成文 | 🚧 A 完成 |

当前质量门：**ruff 通过 · pytest 603 passed · 端到端冒烟通过 · CI 绿 · 真实 HTTP 链路与 Docker 容器内链路均实测通过 · 演示工作台真浏览器端到端自检 13 项全过（干净演示库连跑 3 遍）**。
> 自检的 ① 与 ①b 是**真判定**（受理前后案件号必须变、列表选中行必须就是新件；同页连续受理两件不得撞 409），
> 且脚本等不到元素时会记 FAIL 并打印汇总，不再静默崩。
> **已知未闭口项**：台账页曾间歇性卡在「载入中…」，本轮 3 遍复跑未复现、根因未定 —— 自检只会如实失败，不会掩盖它。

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
| 服务鉴权 | 1.21 起接口身份为**凭据 → 账户 → 资格表 → 角色**（令牌只存 sha256，冒名 403）；1.23 起**写端点全部接入凭据**、同一 case_id 重提被拒（否则可覆盖已受理卷宗）；1.25 起**读端点按公开性口径表统一**（`/audit` 此前与 `/detail` 口径相反）。但账户本身仍是手工登记，**未接院内统一认证**（OIDC / AD / LDAP），生产前必须接（PRD 9.8） |
| 部署前提 | **每个签核岗至少 2 人**（医保办 / 药师各 ≥2）。复议处理人须回避原签核人 —— 只有 1 人时该申诉永远无人可裁决，案件会停在「申诉复核中」。种子已备好第二医保办（赵医保）与第二药师（孙药师）演示这一约束 |
| 大模型层 | 抽取层已接入云端 MiniMax API（`LLM_MODE=api` + `MINIMAX_API_KEY`），默认 `off`；未配置凭据时链路与"没有大模型"完全一致 |
| 评测集规模 | 合成分层构造已实现（76 条），远低于 PRD 目标的 1,200 条；金标与判定实现同源，存在自我实现风险 —— 外部标注通道已就绪但**无真实标注数据** |
| 规则台账 | 1.21 起判定层**从生产规则集解析规则号**、台账 DSL 参与判定、发布 / 回滚有 CLI + API 入口；仍未接**两库真实批次**（台账里只有脱敏示例规则） |
| 权限模型 | 同上：角色来自资格表，账户体系未接；复议已加「处理人 ≠ 原签核人」回避，申诉状态里会列出**当前合格复议人**，无人可裁时看得见（不再静默卡住） |
| 生产形态 | 院内私有化部署、高可用与备份（PRD 13.8）未落地 |
| 要素词典语言面 | 要素词典与语气标记表**只覆盖中文**（PRD 数据假设）。英文 / 拼音诊断名**不被识别** —— 要支持得先给要素词典补别名（1.25 裁决 Q-4''） |

### 读端点的公开性口径（红线，1.25 裁决 Q-2''）

| 类别 | 端点 | 凭据 |
| --- | --- | --- |
| **运维公开面**（不含案件数据） | `/health` `/ready` `/version/resolve` `/catalog/query` `/rules/production` `/rules/conflicts` | 公开 |
| **案件敏感面**（案件内容与操作轨迹） | `/cases*`（含 1.27 新增的 `/cases/{id}/confirm-no-findings`）`/appeals*` `/cases/{id}/audit` `/cases/{id}/notifications` `/cases/{id}/replay` | **必须带凭据** |
| **治理面**（含案件级聚合） | `/rules/candidates` `/rules/board` `/rules/false-positives` `/shadow/summary` `/evaluation/*` `/review/*` | **必须带凭据** |

> 此前 `/audit` 与 `/cases/{id}/detail` 口径相反（同一案件数据两种口径），
> 枚举 case_id 就能读走全部操作留痕 —— 1.25 起按上表统一。
> 演示工作台自带凭据（`medgate/seed/api_credentials_sample.csv`，**公开的演示令牌**）；
> 真实部署由 `medgate register-credential` 逐个签发并轮换。

## 演示工作台（一条命令）

```powershell
.\scripts\demo.ps1            # Windows：建演示库 → 起服务 → 自动打开浏览器
bash scripts/demo.sh             # Linux / macOS
```

打开后是 **<http://127.0.0.1:8000/console/>**：三个页面分别演示「案件工作台」「规则台账」「评测与影子」。
首屏有一条**可关闭的导览条**，写清了 5 分钟演示路线；完整讲稿见
**[`docs/演示脚本.md`](docs/演示脚本.md)**。

演示库自带 **7 件不同状态的案件**，让"生命周期"一眼可见：

| 案件 | 状态 | 演示什么 |
| --- | --- | --- |
| DEMO-0001 | 待签核 | 四类信号齐发（限价 / 禁忌 / 跨闸门冲突 / 说明书提示） |
| DEMO-0002 | 待签核 | 干净件 |
| DEMO-0003 | **已归档** | 完整闭环的成品件（双签 → 跨闸裁决 → 归档） |
| DEMO-0004 | **已驳回** | 费用侧驳回 → 整件挂起 |
| DEMO-0005 | **申诉复核中** | 证据包已就绪 → 可直接点「裁定」 |
| DEMO-0006 | **硬阻断** | 版本冲突时系统**不给结论**，只说缺什么 |
| DEMO-0007 | 双岗齐备 | 纯费用件：用药侧**免除签核**（显式声明 + 留痕） |

| 案件工作台 | 规则台账 | 评测与影子 |
| --- | --- | --- |
| ![案件工作台](docs/shots/01-案件工作台.png) | ![规则台账](docs/shots/02-规则台账.png) | ![评测与影子](docs/shots/03-评测与影子.png) |

| 申诉待复议 | 硬阻断 | 已归档 |
| --- | --- | --- |
| ![申诉待复议](docs/shots/06-申诉待复议.png) | ![硬阻断](docs/shots/07-硬阻断.png) | ![已归档](docs/shots/08-已归档.png) |

工作台能点的部分（其余是只读展示）：

- **案件列表**：按状态筛选、关键词搜索；每行显示线索分布（违规 / 提示 / 候选）与跨闸门冲突数。
- **线索卡**：按 **HB-4 四要素**呈现 —— 规则编号 / 依据原文 / 出处 / 版本三元组，
  另附分组、置信度、是否被台账规则覆盖、口径是否冲突。
- **双岗签核**：认可 / 驳回 / 升级，跨闸门冲突须两岗各签一次；
  「升级」按 DG-9 **不放行**（另一方签完也不会自动归档）。
- **免除签核**：显式声明「该侧无判定内容」，只能由对侧岗位或规则维护岗作出。
- **申诉回环**：对任一线索发起申诉；对申诉可**看六层证据包**（原始记录 → 编码 →
  目录条目 → 规则条款 → 判定链路 → 人工签核轨迹）、**复议裁定**（四类结论 + 理由必填）。
- **归档**：双岗齐备且跨闸门冲突已裁决后「归档案件」，归档理由进审计；归档是终态。
- **审计轨迹**：一键回看本案的受理 → 签核 → 申诉 → 证据包 → 复议 → 归档全链路事件。
- **身份切换**：右上角切换演示账户（医保办 / 药师 / 规则维护岗），
  签核按钮随角色变化 —— 费用侧只由医保办签、用药侧只由药师签；
  角色不符的动作**置灰并说明原因**（药师取不了费用线索的证据包）。
- **规则台账**：**候选规则**（人工确认 → 发布）、生产规则集、属地规则冲突提示、
  迭代看板、疑似误报清单、回滚、**跑一次影子**。
- **评测与影子**：离线评测阈值、三项零容忍指标、影子命中分布。

> 想自己点一遍？`scripts/demo_ui_check.py` 会用真浏览器把上面六个动作跑一遍并逐项打勾
> （需要 `pip install playwright`；没有浏览器时脚本跳过并说明原因）。

> 演示账户（李医保 / 张药师 / 王维护 / 赵医保 / 孙药师）与令牌写在
> `medgate/seed/api_credentials_sample.csv` —— **公开的演示凭据，非真实凭据**，
> 真实部署由 `medgate register-credential` 逐个签发并轮换。
> 身份模型：**凭据 → 账户 → 资格表 → 角色**，服务端解析，不接受自报角色。

工作台是**零构建**的：没有 npm、没有打包步骤、不引 CDN 字体（演示可能离线），
静态资源随 `pip install medgate` 一起安装，容器里同样可用。

---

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
# 复议处理人**不得是原签核人**（回避）：本件的签核人是「李医保」，
# 复议要由另一个医保办「赵医保」作出
& $py -m medgate.cli appeal-decide --appeal 1 --decision "撤销线索" --actor "赵医保" --role "医保办审核员" --reason "临床必要性成立"
```

也可以只看单侧：`review-fee`（闸门一）、`review-prescriptions`（闸门二）、
`query-catalog`（目录确定性查询）、`resolve-version`（版本键解析）。

### 规则台账：发布 / 回滚 / 看板 / 影子运行

```powershell
# 1) 灌入台账（批次 → 候选规则 → 规则号注册表）
& $py -m medgate.cli import-rule-batches    --file medgate/seed/rule_batch_sample.csv
& $py -m medgate.cli import-rule-candidates --file medgate/seed/rule_candidates_sample.csv
& $py -m medgate.cli import-rule-codes       --file medgate/seed/rule_codes_sample.csv

# 2) 看当日生效的生产规则集（已确认 + 已发布 + 在生效期内 + 落在灰度范围内）
& $py -m medgate.cli rules-production

# 3) 发布 / 回滚（**发布前必须三方确认**，release() 自己会校验）
& $py -m medgate.cli rules-release --rule-code COST-LIMIT-LOCAL-001 --released-by "规则维护岗"
& $py -m medgate.cli rules-rollback --release-id 1 --reason "误报率偏高"

# 4) 看板与误报清单、影子运行、超时扫描、案件回放
& $py -m medgate.cli rules-board
& $py -m medgate.cli rule-false-positives
& $py -m medgate.cli shadow-run --file medgate/seed/case_sample.json
& $py -m medgate.cli shadow-summary
& $py -m medgate.cli scan-overdue-signoffs
& $py -m medgate.cli replay-case --case-id CASE-2026-0001

# 吊销某账户的全部令牌（运维动作）
& $py -m medgate.cli revoke-credential --actor "李医保"
```

> **1.21 起判定层读台账、1.23 起端到端成立**：发布上面那条「南昌 0.30 元/片」的属地增补规则后，
> 同一件 0.42 元/片的二甲双胍明细会出「限价不符」，线索上的 `rule_code`
> 是台账规则号 `COST-LIMIT-LOCAL-001`（而不是内置默认号），
> 并带 `rule_namespace` / `rule_official_no` 与台账原条款文本。
>
> 1.21 刚做完时这句话**在案件级还不成立**（台账线索因缺依据原文被 HB-4 丢弃），
> 第 11 轮评审抓出来了（Z-1），1.23 才真正闭环。

```powershell
& $py -m medgate.cli --help          # 全部命令
```

库级 API（评测集构造、对抗测试等）：

```python
from medgate.rules import impact_analysis, import_rule_candidates, suspected_false_positives
from medgate.evaluation import build_evaluation_set, run_adversarial_suite, run_offline_evaluation, run_shadow
```

### HTTP 服务面：身份凭据（1.21 起）

接口层不再是「报一个名字就算数」，而是 **凭据 → 账户 → 资格表 → 角色**：

```powershell
# 给账户签发一枚令牌（库里只存 sha256 哈希，明文只在这一刻输出）
& $py -m medgate.cli register-credential --actor "李医保"

# 调用时必须同时带 X-Token 与 X-Actor（两者必须一致，否则 403）
curl -X POST http://127.0.0.1:8000/cases/CASE-2026-0001/sign `
  -H "X-Actor: 李医保" -H "X-Token: <上一步输出的令牌>" `
  -H "Content-Type: application/json" `
  -d '{"gate":"cost","conclusion":"agree","reason":"费用侧已核"}'
```

试点演示可用种子里的演示令牌（`medgate/seed/api_credentials_sample.csv`，
**示例凭据、非真实凭据**）；生产请逐个签发并轮换。

> **存量弱令牌不会被自动清理（R14-S-10）**：长度下限（≥20 字符）只在
> **新登记**时由库层 `register_credential` 把关，鉴权时 `resolve_actor`
> **不复核长度** —— 这是为兼容存量凭据刻意留的口子，不是漏洞遗漏。
> 因此上线前必须人工轮换一遍：`revoke-credential --actor <账户>` 之后
> 重新 `register-credential`。系统不会替你发现历史短令牌。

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
