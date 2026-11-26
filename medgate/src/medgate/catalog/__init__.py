"""目录层：导入、校验、版本键解析与查询。"""

from .importer import (
    ImportReport,
    RowIssue,
    import_aliases,
    import_catalog,
    import_codes,
    read_rows,
)
from .version import (
    VersionBlockedError,
    VersionKey,
    assert_resolved,
    parse_region,
    resolve_version_key,
)

__all__ = [
    "ImportReport",
    "RowIssue",
    "VersionBlockedError",
    "VersionKey",
    "assert_resolved",
    "import_aliases",
    "import_catalog",
    "import_codes",
    "parse_region",
    "read_rows",
    "resolve_version_key",
]
