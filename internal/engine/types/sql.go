package types

import (
	"fmt"
	"regexp"
	"strings"

	"github.com/xwb1989/sqlparser"
)

var chunkTableName = regexp.MustCompile(`^multirag_[A-Za-z0-9_-]+$`)
var sqlQuotedToken = regexp.MustCompile(`'(?:[^']|'')*'|"(?:""|[^"])*"`)

// ScopedSelect parses a single generated SELECT and renders only its authorized
// source. A query produced by a model (including a repair) is never a grant.
func ScopedSelect(query, table string, kbIDs []string, database string, aliases map[string]string) (string, error) {
	if !chunkTableName.MatchString(table) || len(kbIDs) == 0 {
		return "", fmt.Errorf("SQL retrieval requires a chunk table and dataset scope")
	}
	for _, id := range kbIDs {
		if strings.TrimSpace(id) == "" {
			return "", fmt.Errorf("empty dataset scope")
		}
	}
	if database != "" && (len(kbIDs) != 1 || !strings.HasSuffix(table, "_"+kbIDs[0])) {
		return "", fmt.Errorf("Infinity SQL requires one dataset's physical table")
	}
	sel, err := parseTableSelect(query, table, aliases)
	if err != nil {
		return "", err
	}
	if database != "" {
		// Infinity 0.7 accepts the PostgreSQL startup database but still resolves
		// unqualified tables in default_db. Bind the trusted SDK database explicitly.
		source := sel.From[0].(*sqlparser.AliasedTableExpr)
		name := source.Expr.(sqlparser.TableName)
		name.Qualifier = sqlparser.NewTableIdent(database)
		source.Expr = name
		visible := &sqlparser.ComparisonExpr{Operator: "=", Left: &sqlparser.ColName{Name: sqlparser.NewColIdent("available_int")}, Right: sqlparser.NewIntVal([]byte("1"))}
		if sel.Where != nil {
			sel.Where.Expr = &sqlparser.ParenExpr{Expr: sel.Where.Expr}
		}
		sel.AddWhere(visible)
	}
	return renderTableSelect(sel), nil
}

func parseTableSelect(query, table string, aliases map[string]string) (*sqlparser.Select, error) {
	// The SQL parser uses backticks for quoted identifiers. Both backends use
	// ANSI double quotes. Preserve single-quoted literals during conversion.
	if len(query) > 65536 || strings.Contains(query, "\\") {
		return nil, fmt.Errorf("invalid retrieval SQL text")
	}
	query = sqlQuotedToken.ReplaceAllStringFunc(query, func(token string) string {
		if token[0] == '\'' {
			return token
		}
		return "`" + strings.ReplaceAll(strings.ReplaceAll(token[1:len(token)-1], `""`, `"`), "`", "``") + "`"
	})
	stmt, err := sqlparser.Parse(query)
	if err != nil {
		return nil, fmt.Errorf("parse retrieval SQL: %w", err)
	}
	sel, ok := stmt.(*sqlparser.Select)
	if !ok || len(sel.From) != 1 || sel.Lock != "" || sel.Hints != "" || sel.Cache != "" || len(sel.Comments) > 0 {
		return nil, fmt.Errorf("expected one read-only SELECT")
	}
	source, ok := sel.From[0].(*sqlparser.AliasedTableExpr)
	if !ok || source.Hints != nil || len(source.Partitions) > 0 {
		return nil, fmt.Errorf("expected one chunk table")
	}
	name, ok := source.Expr.(sqlparser.TableName)
	if !ok || !name.Qualifier.IsEmpty() || name.Name.String() != table {
		return nil, fmt.Errorf("SQL source is outside dataset scope")
	}
	err = sqlparser.Walk(func(node sqlparser.SQLNode) (bool, error) {
		switch n := node.(type) {
		case *sqlparser.Subquery, *sqlparser.Nextval, *sqlparser.MatchExpr:
			return false, fmt.Errorf("unsupported retrieval SQL expression")
		case *sqlparser.ColName:
			if actual, ok := aliases[n.Name.String()]; ok {
				n.Name = sqlparser.NewColIdent(actual)
			}
		case *sqlparser.ConvertExpr:
			if n.Type == nil || n.Type.Charset != "" {
				return false, fmt.Errorf("unsupported cast type")
			}
			switch strings.ToLower(n.Type.Type) {
			case "decimal", "signed", "char", "date", "datetime", "time":
			default:
				return false, fmt.Errorf("unsupported cast type")
			}
		case *sqlparser.AliasedExpr:
			switch n.As.Lowered() {
			case "doc_id", "docnm_kwd", "docnm", "kb_id", "kb_id_kwd":
				if col, ok := n.Expr.(*sqlparser.ColName); !ok || col.Name.Lowered() != n.As.Lowered() {
					return false, fmt.Errorf("invalid source column alias")
				}
			}
		case *sqlparser.FuncExpr:
			if !n.Qualifier.IsEmpty() {
				return false, fmt.Errorf("qualified functions are unsupported")
			}
			switch n.Name.Lowered() {
			case "count", "sum", "avg", "min", "max", "round", "abs", "ceil", "ceiling", "floor", "length", "lower", "upper", "trim", "substring", "substr", "concat", "coalesce", "nullif", "year", "month", "day", "date", "json_extract", "json_extract_string":
			default:
				return false, fmt.Errorf("unsupported retrieval SQL function %s", n.Name)
			}
		}
		return true, nil
	}, sel)
	if err != nil {
		return nil, err
	}
	return sel, nil
}

// DialogSelect binds the request's trusted data sets and optional documents
// before every execution, including model-generated repairs. Infinity already
// names the data set in its physical table.
func DialogSelect(query, table string, kbIDs, docIDs []string, infinity bool) (string, error) {
	if !chunkTableName.MatchString(table) || len(kbIDs) == 0 || (docIDs != nil && len(docIDs) == 0) {
		return "", fmt.Errorf("empty retrieval scope")
	}
	if infinity && (len(kbIDs) != 1 || !strings.HasSuffix(table, "_"+kbIDs[0])) {
		return "", fmt.Errorf("unexpected Infinity table")
	}
	sel, err := parseTableSelect(query, table, nil)
	if err != nil {
		return "", err
	}
	if sel.Where != nil {
		sel.Where.Expr = &sqlparser.ParenExpr{Expr: sel.Where.Expr}
	}
	for _, scope := range []struct {
		key string
		ids []string
	}{{"kb_id", kbIDs}, {"doc_id", docIDs}} {
		if scope.ids == nil || infinity && scope.key == "kb_id" {
			continue
		}
		values := make(sqlparser.ValTuple, 0, len(scope.ids))
		for _, id := range scope.ids {
			if id == "" || strings.ContainsAny(id, "\x00\\") {
				return "", fmt.Errorf("invalid retrieval scope")
			}
			values = append(values, sqlparser.NewStrVal([]byte(id)))
		}
		expr := &sqlparser.ComparisonExpr{Operator: sqlparser.InStr, Left: &sqlparser.ColName{Name: sqlparser.NewColIdent(scope.key)}, Right: values}
		if len(values) == 1 {
			expr.Operator = sqlparser.EqualStr
			expr.Right = values[0]
		}
		sel.AddWhere(expr)
	}
	return renderTableSelect(sel), nil
}

// CitationSelect reuses the parsed predicate and source alias. String literals
// containing LIMIT, GROUP BY or WHERE cannot alter the selected document set.
func CitationSelect(query, table, nameColumn string, multiKB bool) (string, error) {
	sel, err := parseTableSelect(query, table, nil)
	if err != nil {
		return "", err
	}
	if sel.Where == nil || nameColumn != "docnm" && nameColumn != "docnm_kwd" {
		return "", fmt.Errorf("expected scoped citation source")
	}
	refs := &sqlparser.Select{From: sel.From, Where: sel.Where, Limit: &sqlparser.Limit{Rowcount: sqlparser.NewIntVal([]byte("20"))}}
	columns := []string{"doc_id", nameColumn}
	if multiKB {
		columns = append(columns, "kb_id")
	}
	for _, field := range columns {
		refs.SelectExprs = append(refs.SelectExprs, &sqlparser.AliasedExpr{Expr: &sqlparser.ColName{Name: sqlparser.NewColIdent(field)}})
	}
	return renderTableSelect(refs), nil
}

func renderTableSelect(sel *sqlparser.Select) string {
	// Render the parsed tree, discarding dialect-specific syntax outside it.
	buf := sqlparser.NewTrackedBuffer(func(b *sqlparser.TrackedBuffer, node sqlparser.SQLNode) {
		switch n := node.(type) {
		case *sqlparser.ConvertExpr:
			b.Myprintf("cast(%v as %v)", n.Expr, n.Type)
			return
		case *sqlparser.SQLVal:
			if n.Type == sqlparser.StrVal {
				b.WriteString("'" + strings.ReplaceAll(string(n.Val), "'", "''") + "'")
				return
			}
		case sqlparser.ColIdent:
			if !n.IsEmpty() {
				b.WriteString(`"` + strings.ReplaceAll(n.String(), `"`, `""`) + `"`)
				return
			}
		case sqlparser.TableIdent:
			if !n.IsEmpty() {
				b.WriteString(`"` + strings.ReplaceAll(n.String(), `"`, `""`) + `"`)
				return
			}
		}
		node.Format(b)
	})
	buf.Myprintf("%v", sel)
	return buf.String()
}
