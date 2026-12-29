"""Verified single-table SELECTs shared by dialog SQL and document storage."""

from collections.abc import Sequence

from sqlglot import exp, parse
from sqlglot.errors import SqlglotError

# This grammar covers the table prompts, not general SQL. In particular a
# function in FROM, a nested SELECT, or a write must never reach a driver.
_ALLOWED_NODES = frozenset(
    """select from table tablealias bracket column identifier literal boolean null star alias distinct
    where and or not paren eq neq gt gte lt lte between in is like ilike
    group having order ordered limit offset neg add sub mul div mod
    case if cast trycast datatype datatypeparam count sum avg min max round abs ceil floor length
    lower upper trim substring concat coalesce nullif year month day date
    anonymous jsonextract jsonextractscalar jsonpath jsonpathroot jsonpathkey jsonpathsubscript
    """.split()
)
_ALLOWED_CALLS = frozenset({"json_extract", "json_extract_string", "json_extract_isnull", "json_unquote", "json_value"})


def table_select(statement: str, table: str) -> exp.Select:
    """Validate the entire query and return a fresh tree for trusted scope binding."""
    if not table or not statement.strip() or len(statement) > 65536 or "\\" in statement or "\x00" in statement:
        raise ValueError("Invalid table retrieval query")
    try:
        trees = parse(statement)
    except SqlglotError:
        raise ValueError("Invalid table retrieval syntax") from None
    if len(trees) != 1 or not isinstance(trees[0], exp.Select):
        raise ValueError("Expected a single table SELECT")
    query = trees[0]
    source = query.args.get("from_")
    if not isinstance(source, exp.From) or not isinstance(source.this, exp.Table):
        raise ValueError("Expected a table source")
    relation = source.this
    if not isinstance(relation.this, exp.Identifier) or relation.name != table or relation.db or relation.catalog:
        raise ValueError("SQL table outside the authorized scope")
    for node in query.walk():
        if node.key not in _ALLOWED_NODES or node.comments or (isinstance(node, exp.Select) and node is not query) or (isinstance(node, exp.Table) and node is not relation):
            raise ValueError("Unsupported table retrieval expression")
        if isinstance(node, exp.Anonymous) and node.name.lower() not in _ALLOWED_CALLS:
            raise ValueError("Unsupported table retrieval function")
        if isinstance(node, exp.Column) and (node.db or node.catalog or (node.table and node.table != relation.alias_or_name)):
            raise ValueError("Unexpected column qualifier")
        if isinstance(node, exp.Alias) and node.alias.lower() in {"doc_id", "docnm_kwd", "docnm", "kb_id", "kb_id_kwd"}:
            if not isinstance(node.this, exp.Column) or node.this.name.lower() != node.alias.lower():
                raise ValueError("Invalid source column alias")
        if isinstance(node, exp.TableAlias) and node.columns:
            raise ValueError("Renaming source columns is unsupported")
    return query


def scoped_select(statement: str, table: str, kb_ids: Sequence[str], doc_ids: Sequence[str] | None, *, milvus: bool = False) -> str:
    """AND trusted predicates outside any existing model-generated expression."""
    query = table_select(statement, table)
    for key, ids in (("kb_id", kb_ids), ("doc_id", doc_ids)):
        if ids is None:
            continue
        if not ids:
            if key == "doc_id":
                raise ValueError("Empty document scope")
            continue
        column = exp.column(key)
        values = [exp.Literal.string(value) for value in dict.fromkeys(ids)]
        if milvus and len(values) > 1:
            # Milvus IN uses array brackets, not the tuple emitted by SQL parsers.
            query.where(exp.or_(*(column.eq(value) for value in values)), copy=False)
        else:
            query.where(column.eq(values[0]) if len(values) == 1 else column.isin(*values), copy=False)
    return query.sql(comments=False)


def source_select(statement: str, table: str, name_column: str, multi_kb: bool, *, milvus: bool = False) -> str:
    """Project authorized sources from an aggregate without reparsing WHERE by regex."""
    query = table_select(statement, table)
    fields = ["doc_id", name_column]
    if multi_kb:
        fields.append("kb_id")
    sources = exp.select(*fields).from_(query.args["from_"].this.copy())
    if not milvus:
        sources = sources.distinct()
    if query.args.get("where"):
        sources.set("where", query.args["where"].copy())
    return sources.limit(20).sql(comments=False)
