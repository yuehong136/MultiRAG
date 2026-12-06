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
	// The SQL parser uses backticks for quoted identifiers. Both backends use
	// ANSI double quotes. Preserve single-quoted literals during conversion.
	if strings.Contains(query, "\\") {
		return "", fmt.Errorf("backslash escapes are unsupported in retrieval SQL")
	}
	query = sqlQuotedToken.ReplaceAllStringFunc(query, func(token string) string {
		if token[0] == '\'' {
			return token
		}
		return "`" + strings.ReplaceAll(strings.ReplaceAll(token[1:len(token)-1], `""`, `"`), "`", "``") + "`"
	})
	stmt, err := sqlparser.Parse(query)
	if err != nil {
		return "", fmt.Errorf("parse retrieval SQL: %w", err)
	}
	sel, ok := stmt.(*sqlparser.Select)
	if !ok || len(sel.From) != 1 || sel.Lock != "" || sel.Hints != "" || sel.Cache != "" || len(sel.Comments) > 0 {
		return "", fmt.Errorf("expected one read-only SELECT")
	}
	source, ok := sel.From[0].(*sqlparser.AliasedTableExpr)
	if !ok || source.Hints != nil || len(source.Partitions) > 0 {
		return "", fmt.Errorf("expected one chunk table")
	}
	name, ok := source.Expr.(sqlparser.TableName)
	if !ok || !name.Qualifier.IsEmpty() || name.Name.String() != table {
		return "", fmt.Errorf("SQL source is outside dataset scope")
	}
	err = sqlparser.Walk(func(node sqlparser.SQLNode) (bool, error) {
		switch n := node.(type) {
		case *sqlparser.Subquery, *sqlparser.Nextval, *sqlparser.MatchExpr:
			return false, fmt.Errorf("unsupported retrieval SQL expression")
		case *sqlparser.ColName:
			if actual, ok := aliases[n.Name.String()]; ok {
				n.Name = sqlparser.NewColIdent(actual)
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
		return "", err
	}
	if database != "" {
		// Infinity 0.7 accepts the PostgreSQL startup database but still resolves
		// unqualified tables in default_db. Bind the trusted SDK database explicitly.
		name.Qualifier = sqlparser.NewTableIdent(database)
		source.Expr = name
		visible := &sqlparser.ComparisonExpr{Operator: "=", Left: &sqlparser.ColName{Name: sqlparser.NewColIdent("available_int")}, Right: sqlparser.NewIntVal([]byte("1"))}
		if sel.Where != nil {
			sel.Where.Expr = &sqlparser.ParenExpr{Expr: sel.Where.Expr}
		}
		sel.AddWhere(visible)
	}
	// Render the parsed tree, discarding dialect-specific syntax outside it.
	buf := sqlparser.NewTrackedBuffer(func(b *sqlparser.TrackedBuffer, node sqlparser.SQLNode) {
		switch n := node.(type) {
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
	return buf.String(), nil
}
