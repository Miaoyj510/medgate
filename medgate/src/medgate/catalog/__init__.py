"""目录层：导入、校验、版本键解析与查询。"""

from .importer import (
    ImportReport,
    RowIssue,
    import_aliases,
    import_catalog,
    import_codes,
    import_price_standards,
    import_scope_elements,
    read_rows,
)
from .query import (
    MATCH_CANDIDATE,
    MATCH_EXACT,
    MATCH_NOT_FOUND,
    PURPOSE_CLASS,
    PURPOSE_EXISTENCE,
    PURPOSE_LIMIT_PRICE,
    PURPOSE_REIMBURSEMENT_SCOPE,
    CatalogMatch,
    CatalogQueryResult,
    query_catalog,
    resolve_alias,
)
from .version import (
    VersionBlockedError,
    VersionKey,
    assert_resolved,
    parse_region,
    resolve_version_key,
)

__all__ = [
    "MATCH_CANDIDATE",
    "MATCH_EXACT",
    "MATCH_NOT_FOUND",
    "PURPOSE_CLASS",
    "PURPOSE_EXISTENCE",
    "PURPOSE_LIMIT_PRICE",
    "PURPOSE_REIMBURSEMENT_SCOPE",
    "CatalogMatch",
    "CatalogQueryResult",
    "ImportReport",
    "RowIssue",
    "VersionBlockedError",
    "VersionKey",
    "assert_resolved",
    "import_aliases",
    "import_catalog",
    "import_codes",
    "import_price_standards",
    "import_scope_elements",
    "parse_region",
    "query_catalog",
    "resolve_alias",
    "read_rows",
    "resolve_version_key",
]
