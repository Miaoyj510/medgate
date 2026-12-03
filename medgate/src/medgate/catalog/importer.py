"""医保目录导入器与导入校验报告。

对应 PRD 第 1 周 D1—D3：把目录 Excel/CSV 灌进结构化层，并产出一份能说清
「有多少条、多少条异常、异常在哪」的报告。

纪律：
  · 目录限价不公开的行，price_public=False 且不保存任何价格值，判定时输出「限价不可判定」（FR-COST-03 / HB-2）；
  · 缺必填字段、日期倒置等行**不入库**，只在报告里列为异常，不静默丢弃；
  · 重复行保留首条并报告，不覆盖；
  · 重复导入同一文件是幂等的（更新既有条目，不产生重复行）。
"""

from __future__ import annotations

import csv
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import MAX_LENGTHS, CatalogAlias, CatalogEntry, CodeMapping, PriceStandard
from ..models.coding import CODE_SYSTEMS

# 目录文件常见表头 → 内部字段
FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "generic_name": ("通用名", "通用名称", "药品名称", "药品通用名称", "generic_name"),
    "dosage_form": ("剂型", "剂型名称", "dosage_form"),
    "spec": ("规格", "规格型号", "剂型规格", "spec"),
    "class_flag": ("甲乙类", "医保目录类别", "目录类别", "class_flag"),
    "restriction_text": ("医保支付范围", "限定支付范围", "支付范围", "备注", "restriction_text"),
    "limit_price": ("支付标准", "价格", "限价", "limit_price"),
    "price_public": ("限价是否公开", "支付标准是否公开", "price_public"),
    "protocol_period": ("协议期", "协议有效期", "protocol_period"),
    "catalog_version": ("目录版本", "版本", "catalog_version"),
    "effective_from": ("生效日期", "开始日期", "执行日期", "effective_from"),
    "effective_to": ("失效日期", "结束日期", "废止日期", "effective_to"),
    "source_ref": ("数据来源", "来源", "source_ref"),
    # 别名表专用表头
    "alias_type": ("别名类型", "alias_type"),
    "alias_name": ("别名", "alias_name"),
}
REQUIRED_FIELDS = ("generic_name", "dosage_form", "spec", "class_flag", "catalog_version",
                   "effective_from", "effective_to")
TRUE_WORDS = {"是", "公开", "有", "true", "yes", "y", "1"}
FALSE_WORDS = {"否", "不公开", "无", "false", "no", "n", "0"}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# 甲乙类归一（评审 Q3）：真实目录文件常写「甲类/乙类」
CLASS_ALIASES = {"甲": "甲", "甲类": "甲", "乙": "乙", "乙类": "乙"}
DEFAULT_ALIAS_TYPE = "通用名"


@dataclass
class RowIssue:
    """单行问题。level: error（不入库）/ warning（入库但需人工关注）。"""

    row_no: int
    level: str
    field: str
    message: str
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"row_no": self.row_no, "level": self.level, "field": self.field,
                "message": self.message, "raw": self.raw}


@dataclass
class ImportReport:
    source: str
    total_rows: int = 0
    inserted: int = 0
    updated: int = 0
    invalid: int = 0
    undetermined: int = 0    # 不可形式化 / 不可判定的条数（S5 可判定率的分母用）
    sampled: int = 0         # S7 生成的样例条数
    by_version: dict[str, int] = field(default_factory=dict)
    issues: list[RowIssue] = field(default_factory=list)

    @property
    def errors(self) -> list[RowIssue]:
        return [i for i in self.issues if i.level == "error"]

    @property
    def warnings(self) -> list[RowIssue]:
        return [i for i in self.issues if i.level == "warning"]

    @property
    def ok(self) -> bool:
        return self.invalid == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "total_rows": self.total_rows,
            "inserted": self.inserted,
            "updated": self.updated,
            "invalid": self.invalid,
            "undetermined": self.undetermined,
            "sampled": self.sampled,
            "by_version": self.by_version,
            "issues": [i.to_dict() for i in self.issues],
        }

    def to_text(self) -> str:
        lines = [
            f"来源：{self.source}",
            f"总行数：{self.total_rows}　入库：{self.inserted}　更新：{self.updated}　"
            f"异常：{self.invalid}"
            + (f"　不可判定：{self.undetermined}　样例：{self.sampled}"
               if self.undetermined or self.sampled else ""),
        ]
        if self.by_version:
            lines.append("按版本：" + "，".join(f"{k}={v}" for k, v in sorted(self.by_version.items())))
        if self.issues:
            lines.append("异常清单：")
            for i in self.issues:
                lines.append(f"  第{i.row_no}行 [{i.level}] {i.field}：{i.message}")
        lines.append("结论：" + ("全部通过" if self.ok else f"存在 {self.invalid} 条异常，未入库"))
        return "\n".join(lines)


def list_xlsx_sheets(path: str | Path) -> list[str]:
    """列出 xlsx 的工作表名（用于多 sheet 提示，评审 Q4）。"""
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    names = list(wb.sheetnames)
    wb.close()
    return names


def read_rows(path: str | Path) -> list[tuple[int, dict[str, Any]]]:
    """读取目录文件，返回 (物理行号, 字段字典) 序列。

    支持 .csv 与 .xlsx（真实医保目录附件为 Excel）。
    物理行号从 1 开始、表头为第 1 行、数据从第 2 行；空行会被跳过但**行号不前移**，
    报告里的「第 N 行」因此始终指向源文件的真实位置（评审 B4）。
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"目录文件不存在：{p}")
    suffix = p.suffix.lower()
    if suffix == ".csv":
        return _read_csv(p)
    if suffix in {".xlsx", ".xlsm"}:
        return _read_xlsx(p)
    raise ValueError(f"不支持的文件类型：{suffix}（支持 .csv / .xlsx）")


def _read_csv(path: Path) -> list[tuple[int, dict[str, Any]]]:
    """CSV：优先 UTF-8（含 BOM），失败回退 GBK（Excel「CSV ANSI」导出）。"""
    last_error: UnicodeDecodeError | None = None
    for encoding in ("utf-8-sig", "gbk"):
        try:
            with path.open("r", encoding=encoding, newline="") as fh:
                reader = csv.DictReader(fh)
                rows: list[tuple[int, dict[str, Any]]] = []
                for record in reader:
                    if not record:
                        continue
                    rows.append((reader.line_num, dict(record)))
                return rows
        except UnicodeDecodeError as exc:
            last_error = exc
            continue
    raise ValueError(
        f"文件编码无法识别（UTF-8 / GBK 均失败），请另存为 UTF-8 后重试：{path}"
    ) from last_error


def _read_xlsx(path: Path) -> list[tuple[int, dict[str, Any]]]:
    """xlsx：只读首个工作表；行短于表头时补 None，不因畸形行整批崩溃。"""
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    rows: list[tuple[int, dict[str, Any]]] = []
    header: list[str] = []
    for row_index, raw in enumerate(ws.iter_rows(values_only=True), start=1):
        if row_index == 1:
            header = [str(h).strip() if h is not None else "" for h in raw]
            continue
        if raw is None or all(v is None or str(v).strip() == "" for v in raw):
            continue
        rows.append((row_index, {header[i]: raw[i] for i in range(min(len(header), len(raw)))}))
    wb.close()
    return rows


def _normalize_header(name: str) -> str | None:
    key = str(name).strip().replace(" ", "")
    for field_name, aliases in FIELD_ALIASES.items():
        for alias in aliases:
            if key == alias.replace(" ", ""):
                return field_name
    return None


def _map_row(raw: dict[str, Any]) -> dict[str, Any]:
    """表头映射 + 值归一。

    Excel 数值单元格读出来是 int/float（规格列写 0.25、版本列写 2026 都很常见），
    这里统一转成去除首尾空白的字符串，避免后续拼键时抛 TypeError（评审 B3）。
    """
    mapped: dict[str, Any] = {}
    for key, value in raw.items():
        field_name = _normalize_header(key)
        if field_name is None:
            continue
        if value is None:
            value = ""
        elif isinstance(value, str):
            value = value.strip()
        elif isinstance(value, datetime):
            value = value.date()          # Excel 日期单元格：保留日期语义，不要变成 "2026-01-01 00:00:00"
        elif isinstance(value, date):
            pass                          # 同上，保留原对象
        elif isinstance(value, float) and value.is_integer():
            value = str(int(value))
        else:
            value = str(value).strip()
        mapped[field_name] = value
    return mapped


def _parse_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value in (None, ""):
        return None
    text = str(value).strip()
    if DATE_RE.match(text):
        try:
            return datetime.strptime(text, "%Y-%m-%d").date()
        except ValueError:
            return None
    for fmt in ("%Y/%m/%d", "%Y.%m.%d", "%Y年%m月%d日", "%Y-%m-%d",
                "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _parse_bool(value: Any) -> bool | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in TRUE_WORDS:
        return True
    if text in FALSE_WORDS:
        return False
    return None


def _parse_float(value: Any) -> float | None:
    """解析有限数值。

    float() 接受 nan / inf / Infinity，若直接放行，inf 会让下游「价格 <= 限价」
    恒真、打穿 HB-2 限价闸门，nan 在 SQLite 下还会静默变 NULL（评审 B5）。
    """
    if value in (None, ""):
        return None
    try:
        parsed = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _parse_money(value: Any) -> Decimal | None:
    """金额统一为 4 位小数的 Decimal（评审 Q2：限价是边界比较，浮点会误判）。"""
    parsed = _parse_float(value)
    if parsed is None:
        return None
    try:
        return Decimal(str(parsed)).quantize(Decimal("0.0001"))
    except (InvalidOperation, ValueError):
        return None


def _norm_key(name: str, dosage_form: str, spec: str) -> str:
    return "|".join(x.strip() for x in (name, dosage_form, spec))


def validate_row(row: dict[str, Any], row_no: int) -> list[RowIssue]:
    """单行校验。返回问题列表；出现 error 级问题则该行不入库。"""
    issues: list[RowIssue] = []
    for required in REQUIRED_FIELDS:
        value = row.get(required)
        if value in (None, ""):
            issues.append(RowIssue(row_no, "error", required, "缺少必填字段", row))

    eff_from = _parse_date(row.get("effective_from"))
    eff_to = _parse_date(row.get("effective_to"))
    if row.get("effective_from") not in (None, "") and eff_from is None:
        issues.append(RowIssue(row_no, "error", "effective_from",
                               f"生效日期无法解析：{row.get('effective_from')!r}", row))
    if row.get("effective_to") not in (None, "") and eff_to is None:
        issues.append(RowIssue(row_no, "error", "effective_to",
                               f"失效日期无法解析：{row.get('effective_to')!r}", row))
    if eff_from and eff_to and eff_from > eff_to:
        issues.append(RowIssue(row_no, "error", "effective_to",
                               f"生效日期 {eff_from} 晚于失效日期 {eff_to}", row))

    class_flag = str(row.get("class_flag") or "").strip()
    if class_flag:
        class_flag = CLASS_ALIASES.get(class_flag, class_flag)
        if class_flag not in {"甲", "乙"}:
            issues.append(RowIssue(row_no, "error", "class_flag",
                                   f"甲乙类只能是「甲」或「乙」（或「甲类/乙类」），收到 {row.get('class_flag')!r}", row))

    for field_name, max_len in MAX_LENGTHS.items():
        value = row.get(field_name)
        if isinstance(value, str) and len(value) > max_len:
            issues.append(RowIssue(row_no, "error", field_name,
                                   f"字段超长（{len(value)} > {max_len} 字符），SQLite 放行但 PostgreSQL 会失败", row))

    limit_price = _parse_float(row.get("limit_price"))
    price_public = _parse_bool(row.get("price_public"))
    if row.get("limit_price") not in (None, "") and limit_price is None:
        issues.append(RowIssue(row_no, "error", "limit_price",
                               f"支付标准无法解析为数字：{row.get('limit_price')!r}", row))
    if limit_price is not None and limit_price < 0:
        issues.append(RowIssue(row_no, "error", "limit_price", "支付标准不能为负", row))
    if price_public is False and limit_price is not None:
        issues.append(RowIssue(row_no, "warning", "limit_price",
                               "该条目限价不公开，文件中的价格值已忽略，判定时输出「限价不可判定」", row))
    if price_public is None and limit_price is not None:
        issues.append(RowIssue(row_no, "warning", "price_public",
                               "未标注限价是否公开，按公开处理", row))

    restriction = row.get("restriction_text")
    if isinstance(restriction, str) and len(restriction) > 1000:
        issues.append(RowIssue(row_no, "error", "restriction_text",
                               "限定支付范围文本超长（>1000 字符）", row))
    return issues


def _sync_protocol(session: Session, entry: CatalogEntry, raw_period: str | None) -> str | None:
    """把目录里的「协议期」列落成 `drug_protocol` 行（FR-CAT-07）。

    目录文件里协议期是一列（如 `2026-12-31`），本项目按**协议期截止日**解释，
    协议期起始取条目自身的生效日。落成行之后，协议期判定才有数据可依——
    此前 `drug_protocol` 表**从未被写入过**，判定分支永远走不到。
    """
    from ..models import DrugProtocol

    text = (raw_period or "").strip()
    end = _parse_date(text) if text else None
    if text and end is None:
        # 协议期写成一句人话（"详见协议"）而解析不出日期：
        # 此前照落 protocol_end=None → protocol.py 只在「起止都没有」时判未判定，
        # 于是"有起始无截止"被判成 PROTOCOL_WITHIN / determined=True，
        # 等于把"协议期不可读"读成"永远在协议期内"（R10-B10，方向是放行）。
        # 这里**不落协议期行**：没有协议期行时 protocol.py 判 PROTOCOL_NONE，
        # 即"支付状态不可判定"（不给结论）。
        return text
    existing = session.scalars(
        select(DrugProtocol).where(DrugProtocol.catalog_entry_id == entry.id)
    ).first()
    if not text:
        if existing is not None:
            session.delete(existing)
        return None
    if existing is None:
        session.add(DrugProtocol(
            catalog_entry_id=entry.id,
            protocol_start=entry.effective_from,
            protocol_end=end,
            scope_text=text,
        ))
        return None
    existing.protocol_start = entry.effective_from
    existing.protocol_end = end
    existing.scope_text = text
    return None


def _to_entry(row: dict[str, Any]) -> CatalogEntry:
    price_public = _parse_bool(row.get("price_public"))
    if price_public is None:
        price_public = True
    # 限价不公开 → 不保留任何价格值（FR-COST-03 / HB-2）
    limit_price = None if price_public is False else _parse_money(row.get("limit_price"))
    protocol = row.get("protocol_period")
    class_flag = CLASS_ALIASES.get(str(row.get("class_flag") or "").strip(),
                                   str(row.get("class_flag") or "").strip())
    return CatalogEntry(
        catalog_version=str(row.get("catalog_version") or "").strip(),
        effective_from=_parse_date(row.get("effective_from")),
        effective_to=_parse_date(row.get("effective_to")),
        generic_name=str(row.get("generic_name") or "").strip(),
        dosage_form=str(row.get("dosage_form") or "").strip(),
        spec=str(row.get("spec") or "").strip(),
        class_flag=class_flag,
        restriction_text=(str(row["restriction_text"]).strip()
                          if row.get("restriction_text") else None),
        limit_price=limit_price,
        price_public=bool(price_public),
        protocol_period=(str(protocol).strip() if protocol else None),
        source_ref=(str(row["source_ref"]).strip() if row.get("source_ref") else None),
    )


def import_catalog(
    path: str | Path,
    session: Session,
    *,
    default_version: str | None = None,
    default_effective_from: str | None = None,
    default_effective_to: str | None = None,
) -> ImportReport:
    """导入目录文件并产出校验报告。

    幂等：同一文件重复导入不会产生重复条目（按业务唯一键 upsert）。
    """
    report = ImportReport(source=str(path))
    rows = read_rows(path)
    seen: dict[str, int] = {}
    version_ranges: dict[str, tuple[date, date]] = {}

    if Path(path).suffix.lower() in {".xlsx", ".xlsm"}:
        sheets = list_xlsx_sheets(path)
        if len(sheets) > 1:
            report.issues.append(RowIssue(
                1, "warning", "sheet",
                f"文件含多个工作表（{'、'.join(sheets)}），本轮只导入首个工作表 {sheets[0]}；"
                "如需全部导入请先拆分或改用命令行参数指定工作表",
                {}))

    for idx, raw_row in rows:   # idx = 源文件物理行号
        report.total_rows += 1
        row = _map_row(raw_row)
        if default_version and not row.get("catalog_version"):
            row["catalog_version"] = default_version
        if default_effective_from and not row.get("effective_from"):
            row["effective_from"] = default_effective_from
        if default_effective_to and not row.get("effective_to"):
            row["effective_to"] = default_effective_to

        # 版本登记要覆盖"文件里出现过的版本"，哪怕该版本的条目全部校验失败：
        # 否则导入失败 → 版本没进登记表 → 解析器看不见它 → 旧版本被误判为唯一（R2-B3）
        raw_version = str(row.get("catalog_version") or "").strip()
        raw_from = _parse_date(row.get("effective_from"))
        raw_to = _parse_date(row.get("effective_to"))
        if raw_version and raw_from and raw_to:
            prev = version_ranges.get(raw_version)
            if prev is None:
                version_ranges[raw_version] = (raw_from, raw_to)
            else:
                version_ranges[raw_version] = (min(prev[0], raw_from), max(prev[1], raw_to))

        issues = validate_row(row, idx)
        report.issues.extend(issues)
        if any(i.level == "error" for i in issues):
            report.invalid += 1
            continue

        key = "|".join(
            str(row.get(field_name) or "").strip()
            for field_name in ("catalog_version", "generic_name", "dosage_form", "spec")
        )
        if key in seen:
            report.issues.append(RowIssue(idx, "error", "duplicate",
                                          f"与第 {seen[key]} 行重复（同目录版本下 通用名+剂型规格 相同），保留首条",
                                          row))
            report.invalid += 1
            continue
        seen[key] = idx

        entry = _to_entry(row)
        existing = session.scalars(
            select(CatalogEntry).where(
                CatalogEntry.catalog_version == entry.catalog_version,
                CatalogEntry.generic_name == entry.generic_name,
                CatalogEntry.dosage_form == entry.dosage_form,
                CatalogEntry.spec == entry.spec,
            )
        ).first()
        if existing is None:
            session.add(entry)
            session.flush()
            _bad_period = _sync_protocol(session, entry, row.get("protocol_period"))
            if _bad_period is not None:
                report.issues.append(RowIssue(
                    idx, "warning", "protocol_period",
                    f"协议期无法解析为日期：{_bad_period!r}；该条目未落协议期行，"
                    "协议期支付状态按「不可判定」处理（不给拒付结论）",
                    raw_row))
            report.inserted += 1
            report.by_version[entry.catalog_version] = report.by_version.get(entry.catalog_version, 0) + 1
        else:
            for attr in ("effective_from", "effective_to", "class_flag", "restriction_text",
                         "limit_price", "price_public", "protocol_period", "source_ref"):
                setattr(existing, attr, getattr(entry, attr))
            session.flush()
            _bad_period = _sync_protocol(session, existing, row.get("protocol_period"))
            if _bad_period is not None:
                report.issues.append(RowIssue(
                    idx, "warning", "protocol_period",
                    f"协议期无法解析为日期：{_bad_period!r}；该条目未落协议期行，"
                    "协议期支付状态按「不可判定」处理（不给拒付结论）",
                    raw_row))
            report.updated += 1
            report.by_version[entry.catalog_version] = report.by_version.get(entry.catalog_version, 0) + 1
    session.flush()
    _register_catalog_versions(session, version_ranges)
    return report


def _register_catalog_versions(
    session: Session, version_ranges: dict[str, tuple[date, date]]
) -> None:
    """把目录版本登记到版本登记表（版本解析的权威来源）。

    没有这张表，版本候选只能从"已入库条目"反推——新版本没导进来时，
    旧版本会被误判成唯一版本并静默放行错版（R2-B3）。
    条目数为 0 的版本同样要登记：它必须让解析器阻断，而不是当作不存在。
    """
    from ..models import CatalogVersion

    for version, (eff_from, eff_to) in version_ranges.items():
        entry_count = len(
            session.scalars(
                select(CatalogEntry).where(CatalogEntry.catalog_version == version)
            ).all()
        )
        row = session.scalars(
            select(CatalogVersion).where(CatalogVersion.catalog_version == version)
        ).first()
        if row is None:
            session.add(CatalogVersion(
                catalog_version=version, effective_from=eff_from, effective_to=eff_to,
                entry_count=entry_count, imported_at=date.today(),
            ))
        else:
            row.effective_from = eff_from
            row.effective_to = eff_to
            row.entry_count = entry_count
            row.imported_at = date.today()
    session.flush()


def _normalize_alias_row(raw: dict[str, Any]) -> dict[str, Any]:
    """别名行归一：表头走统一映射，值去空白；别名类型缺省为「通用名」，主用标记另取。"""
    row: dict[str, Any] = {}
    for key, value in raw.items():
        name = _normalize_header(key)
        if name is None:
            continue
        if value is None:
            text = ""
        elif isinstance(value, str):
            text = value.strip()
        elif isinstance(value, datetime):
            text = value.date().isoformat()
        elif isinstance(value, date):
            text = value.isoformat()
        else:
            text = str(value).strip()
        row[name] = text
    row["alias_type"] = row.get("alias_type", "") or DEFAULT_ALIAS_TYPE
    # 留空保留为空串：**不**默认填"是"。留空 = 未声明主用（R10-B10）。
    row["is_primary"] = row.get("is_primary", "") or row.get("主用映射", "")
    return row


def import_aliases(path: str | Path, session: Session) -> ImportReport:
    """导入名称别名表（院内名 / 商品名 → 通用名 + 剂型规格）。

    · 别名类型归一后再查重与落库（评审 B2：原先查重用原值、落库用归一值，
      缺类型列时二次导入会撞唯一约束）；
    · 表头走统一归一（评审 S13）；
    · 命中已有别名时真正更新字段（评审 S3）；
    · **主用标记**（评审 R3-B3）：同一别名可映射到多个通用名，用 is_primary 指定主用；
      导入器不再把缺省类型填成"通用名"，否则"主用"判定会恒真。
    """
    report = ImportReport(source=str(path))
    for idx, raw_row in read_rows(path):
        report.total_rows += 1
        row = _normalize_alias_row(raw_row)
        alias_type = row.get("alias_type", "")
        alias_name = row.get("alias_name", "")
        generic_name = row.get("generic_name", "")
        dosage_form = row.get("dosage_form", "")
        spec = row.get("spec", "")
        _primary_raw = str(row.get("is_primary", "") or "").strip()
        if _primary_raw == "":
            is_primary = False
            report.issues.append(RowIssue(
                idx, "warning", "is_primary",
                "「主用映射」留空：按未声明主用处理（判定方按未唯一确定核对），"
                "请显式标注「是/否」",
                raw_row))
        else:
            is_primary = _primary_raw not in ("否", "false", "False", "0", "no", "NO")
        if not alias_name or not generic_name:
            report.issues.append(RowIssue(idx, "error", "alias_name",
                                          "别名与通用名均为必填", raw_row))
            report.invalid += 1
            continue
        norm_key = _norm_key(alias_name, dosage_form, spec)
        exists = session.scalars(
            select(CatalogAlias).where(
                CatalogAlias.alias_type == alias_type,
                CatalogAlias.alias_name == alias_name,
                CatalogAlias.generic_name == generic_name,
            )
        ).first()
        if exists is None:
            session.add(CatalogAlias(
                alias_type=alias_type,
                alias_name=alias_name,
                is_primary=is_primary,
                norm_key=norm_key,
                generic_name=generic_name,
                dosage_form=dosage_form or None,
                spec=spec or None,
                source_ref=row.get("source_ref") or None,
            ))
            report.inserted += 1
        else:
            exists.norm_key = norm_key
            exists.is_primary = is_primary
            exists.dosage_form = dosage_form or None
            exists.spec = spec or None
            if row.get("source_ref"):
                exists.source_ref = row["source_ref"]
            report.updated += 1
    session.flush()
    return report


def import_codes(path: str | Path, session: Session) -> ImportReport:
    """导入医保编码库条目（五大编码库）。

    编码库**月度更新**，因此唯一键是 (编码体系, 编码, 生效日期)：
    同一编码在不同月份可以有不同版本，版本键按就诊日期取当时生效的最新一版。
    """
    report = ImportReport(source=str(path))
    seen: set[tuple[str, str, str]] = set()
    for idx, raw_row in read_rows(path):
        report.total_rows += 1
        # 编码表有自己的一套表头（编码体系/编码/名称/甲乙类/生效日期/…），
        # 不走目录表的 FIELD_ALIASES，直接按原表头取值。
        flat: dict[str, str] = {}
        for key, value in raw_row.items():
            flat[str(key).strip()] = "" if value is None else str(value).strip()

        def pick(*names: str) -> str:
            for n in names:
                if flat.get(n):
                    return flat[n]
            return ""

        code_system = pick("编码体系", "code_system")
        code = pick("编码", "code")
        name = pick("名称", "name")
        class_flag = pick("甲乙类", "class_flag")
        eff_from = pick("生效日期", "effective_from")
        eff_to = pick("失效日期", "effective_to")
        source_ref = pick("来源", "source_ref")

        problems: list[RowIssue] = []
        if not code_system:
            problems.append(RowIssue(idx, "error", "code_system", "缺少编码体系", raw_row))
        elif code_system not in CODE_SYSTEMS:
            # 编码体系必须落在五大体系内（R11-S-17'）：
            # 此前乱码体系照样 inserted 成功，之后在判定层变成
            # "体系不可识别"，但库里已经多了一条永远判不了的条目。
            problems.append(RowIssue(
                idx, "error", "code_system",
                f"编码体系「{code_system}」不在五大体系内"
                f"（{'/'.join(CODE_SYSTEMS)}）", raw_row))
        if not code:
            problems.append(RowIssue(idx, "error", "code", "缺少编码", raw_row))
        if not name:
            problems.append(RowIssue(idx, "error", "name", "缺少名称", raw_row))
        eff_from_date = _parse_date(eff_from)
        eff_to_date = _parse_date(eff_to)
        if eff_from_date is None:
            problems.append(RowIssue(idx, "error", "effective_from",
                                    f"生效日期无法解析：{eff_from!r}", raw_row))
        if eff_to_date is None:
            problems.append(RowIssue(idx, "error", "effective_to",
                                    f"失效日期无法解析：{eff_to!r}", raw_row))
        if eff_from_date and eff_to_date and eff_from_date > eff_to_date:
            problems.append(RowIssue(idx, "error", "effective_to",
                                    f"生效日期 {eff_from_date} 晚于失效日期 {eff_to_date}", raw_row))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue

        key = (code_system, code, eff_from)
        if key in seen:
            report.issues.append(RowIssue(idx, "error", "duplicate",
                                          f"与本文件内既有行重复（{code_system}/{code}/{eff_from}）", raw_row))
            report.invalid += 1
            continue
        seen.add(key)

        exists = session.scalars(
            select(CodeMapping).where(
                CodeMapping.code_system == code_system,
                CodeMapping.code == code,
                CodeMapping.effective_from == eff_from_date,
            )
        ).first()
        if exists is None:
            session.add(CodeMapping(
                code_system=code_system,
                code=code,
                name=name,
                class_flag=class_flag or None,
                effective_from=eff_from_date,
                effective_to=eff_to_date,
                source_ref=source_ref or None,
            ))
            report.inserted += 1
        else:
            exists.name = name
            exists.class_flag = class_flag or None
            exists.effective_to = eff_to_date
            if source_ref:
                exists.source_ref = source_ref
            report.updated += 1
    session.flush()
    return report


def import_scope_elements(path: str | Path, session: Session) -> ImportReport:
    """导入限定支付范围要素词典（第 4 轮评审 R4-Q3：词典要有人工维护入口）。

    要素是**有身份的编码对象**：编码、名称、父要素、别名、生效区间。
    父要素与别名决定条款解析时取哪些要素（最长匹配 + 占用）。
    """
    from ..models import ScopeElement

    report = ImportReport(source=str(path))
    seen: set[str] = set()
    for idx, raw_row in read_rows(path):
        report.total_rows += 1
        row: dict[str, Any] = {}
        for key, value in raw_row.items():
            name = str(key).strip()
            if value is None:
                row[name] = ""
            elif isinstance(value, datetime):
                row[name] = value.date().isoformat()
            elif isinstance(value, date):
                row[name] = value.isoformat()
            else:
                row[name] = str(value).strip()
        code = row.get("要素编码") or ""
        name = row.get("要素名称") or ""
        parent = row.get("父要素") or ""
        aliases = row.get("别名") or ""
        eff_from = _parse_date(row.get("生效日期"))
        eff_to = _parse_date(row.get("失效日期"))
        source_ref = row.get("来源") or ""

        problems: list[RowIssue] = []
        if not code:
            problems.append(RowIssue(idx, "error", "要素编码", "缺少要素编码", raw_row))
        if not name:
            problems.append(RowIssue(idx, "error", "要素名称", "缺少要素名称", raw_row))
        if eff_from is None:
            problems.append(RowIssue(idx, "error", "生效日期", "生效日期无法解析", raw_row))
        if eff_to is None:
            problems.append(RowIssue(idx, "error", "失效日期", "失效日期无法解析", raw_row))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue
        if code in seen:
            report.issues.append(RowIssue(idx, "error", "duplicate",
                                          f"要素编码 {code} 在本文件内重复，保留首条", raw_row))
            report.invalid += 1
            continue
        seen.add(code)

        exists = session.scalars(
            select(ScopeElement).where(ScopeElement.code == code)
        ).first()
        if exists is None:
            session.add(ScopeElement(
                code=code, name=name, parent_code=parent or None,
                aliases=aliases or None, effective_from=eff_from, effective_to=eff_to,
                source_ref=source_ref or None,
            ))
            report.inserted += 1
        else:
            exists.name = name
            exists.parent_code = parent or None
            exists.aliases = aliases or None
            exists.effective_from = eff_from
            exists.effective_to = eff_to
            if source_ref:
                exists.source_ref = source_ref
            report.updated += 1
    session.flush()
    return report


def import_price_standards(path: str | Path, session: Session) -> ImportReport:
    """导入价格标准（限价的权威来源，PRD 9.2.1 price_standard）。

    第 4 轮评审修订：
      · **必须带目录版本列**（R4-B5）：价格文件没有目录版本时，多版本重叠会静默取
        "版本字符串最大"的一条；现在缺列 → 命中 0 报 error；命中多版本 → 报 error。
      · **键冲突纪律与目录导入对齐**（R4-B6）：文件内同键重复 → error（保留首条）；
        跨文件更新已有行 → warning（写明旧值→新值）；同一 (条目, 地区) 的多个价格
        版本区间重叠 → 报出来。
    """
    report = ImportReport(source=str(path))
    seen: dict[tuple, int] = {}
    for idx, raw_row in read_rows(path):
        report.total_rows += 1
        row: dict[str, Any] = {}
        for key, value in raw_row.items():
            name = str(key).strip()
            if value is None:
                row[name] = ""
            elif isinstance(value, datetime):
                row[name] = value.date().isoformat()
            elif isinstance(value, date):
                row[name] = value.isoformat()
            else:
                row[name] = str(value).strip()

        generic_name = row.get("通用名") or ""
        dosage_form = row.get("剂型") or ""
        spec = row.get("规格") or ""
        catalog_version = row.get("目录版本") or ""
        price_version = row.get("价格版本") or ""
        region_code = row.get("地区") or ""
        unit = row.get("计价单位") or ""
        limit_raw = row.get("支付标准") or ""
        eff_from = _parse_date(row.get("生效日期"))
        eff_to = _parse_date(row.get("失效日期"))
        source_ref = row.get("来源") or ""

        problems: list[RowIssue] = []
        if not generic_name:
            problems.append(RowIssue(idx, "error", "通用名", "缺少通用名", raw_row))
        if not price_version:
            problems.append(RowIssue(idx, "error", "价格版本", "缺少价格版本", raw_row))
        if not region_code:
            problems.append(RowIssue(idx, "error", "地区", "缺少地区", raw_row))
        if not unit:
            problems.append(RowIssue(idx, "error", "计价单位",
                                    "缺少计价单位（单位缺失将无法比较限价）", raw_row))
        limit_price = _parse_money(limit_raw) if limit_raw else None
        if limit_raw and limit_price is None:
            problems.append(RowIssue(idx, "error", "支付标准",
                                    f"支付标准无法解析为有限数值：{limit_raw!r}", raw_row))
        if eff_from is None:
            problems.append(RowIssue(idx, "error", "生效日期", "生效日期无法解析", raw_row))
        if eff_to is None:
            problems.append(RowIssue(idx, "error", "失效日期", "失效日期无法解析", raw_row))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue

        # 目录版本：缺列 → 命中 0 报 error；命中多版本 → 报 error（R4-B5）
        if not catalog_version:
            report.issues.append(RowIssue(
                idx, "error", "目录版本",
                "价格文件缺少「目录版本」列：多目录版本重叠时无法定位条目", raw_row))
            report.invalid += 1
            continue
        matched = list(session.scalars(
            select(CatalogEntry).where(
                CatalogEntry.catalog_version == catalog_version,
                CatalogEntry.generic_name == generic_name,
                CatalogEntry.dosage_form == dosage_form,
                CatalogEntry.spec == spec,
            )
        ).all())
        if not matched:
            report.issues.append(RowIssue(
                idx, "error", "catalog_entry",
                f"找不到目录条目：{catalog_version}/{generic_name}/{dosage_form}/{spec}", raw_row))
            report.invalid += 1
            continue
        if len(matched) > 1:
            versions = sorted({e.catalog_version for e in matched})
            report.issues.append(RowIssue(
                idx, "error", "catalog_entry",
                f"该价格行同时被目录版本 {'/'.join(versions)} 覆盖，请标注目录版本", raw_row))
            report.invalid += 1
            continue
        entry = matched[0]

        key = (entry.id, price_version, region_code, eff_from)
        if key in seen:
            report.issues.append(RowIssue(
                idx, "error", "duplicate",
                f"与第 {seen[key]} 行重复（同条目/价格版本/地区/生效日），保留首条", raw_row))
            report.invalid += 1
            continue
        seen[key] = idx

        exists = session.scalars(
            select(PriceStandard).where(
                PriceStandard.catalog_entry_id == entry.id,
                PriceStandard.price_version == price_version,
                PriceStandard.region_code == region_code,
                PriceStandard.effective_from == eff_from,
            )
        ).first()
        if exists is None:
            session.add(PriceStandard(
                catalog_entry_id=entry.id, price_version=price_version,
                catalog_version=catalog_version, region_code=region_code,
                limit_price=limit_price, unit=unit,
                effective_from=eff_from, effective_to=eff_to,
                source_ref=source_ref or None,
            ))
            report.inserted += 1
            # 同一 (条目, 地区) 的其他价格版本区间重叠 → 报出来（R4-B6）
            for other in session.scalars(
                select(PriceStandard).where(
                    PriceStandard.catalog_entry_id == entry.id,
                    PriceStandard.region_code == region_code,
                    PriceStandard.price_version != price_version,
                )
            ).all():
                if other.effective_from and eff_from and other.effective_to and eff_to:
                    if other.effective_from <= eff_to and eff_from <= other.effective_to:
                        report.issues.append(RowIssue(
                            idx, "warning", "overlap",
                            f"与价格版本 {other.price_version} 的生效区间重叠"
                            f"（{other.effective_from}~{other.effective_to}）", raw_row))
        else:
            old_price = exists.limit_price
            exists.limit_price = limit_price
            exists.unit = unit
            exists.catalog_version = catalog_version
            exists.effective_to = eff_to
            if source_ref:
                exists.source_ref = source_ref
            report.updated += 1
            if old_price is not None and limit_price is not None and old_price != limit_price:
                report.issues.append(RowIssue(
                    idx, "warning", "price_changed",
                    f"支付标准由 {old_price} 改为 {limit_price}（{price_version}/{region_code}），"
                    "生效区间随之改写，请确认旧行的废止方式", raw_row))
    session.flush()
    return report
