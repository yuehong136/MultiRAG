package serenedb

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"strings"
	"time"

	"multirag/internal/engine/types"
)

const runSQLDefaultLimit = 1024

// scopedQuery validates the generated SELECT before limiting its one source to
// the authorized visible rows. Neither an aggregate nor a repair can widen it.
func scopedQuery(table, statement string, kbIDs []string) (string, []any, error) {
	if !validIdentifier(table) || strings.HasPrefix(table, "multirag_doc_meta_") || len(statement) > 65536 {
		return "", nil, errors.New("invalid SereneDB query or table")
	}
	selectSQL, err := types.ScopedSelect(statement, table, kbIDs, "", nil)
	if err != nil {
		return "", nil, errors.New("expected a scoped chunk SELECT")
	}
	args := make([]any, len(kbIDs))
	binds := make([]string, len(kbIDs))
	for i, kb := range kbIDs {
		args[i] = kb
		binds[i] = fmt.Sprintf("$%d", i+1)
	}
	query := fmt.Sprintf(`WITH "%[1]s" AS (
        SELECT * FROM public."%[1]s" WHERE kb_id IN (%[2]s)
        AND COALESCE(available_int, 1) = 1 AND COALESCE(removed_kwd, 'N') <> 'Y'
    ) SELECT * FROM (%[3]s) AS answer LIMIT %[4]d`, table, strings.Join(binds, ","), selectSQL, runSQLDefaultLimit)
	return query, args, nil
}

// RunSQL returns bounded table results using a dedicated read-only transaction.
func (e *Engine) RunSQL(ctx context.Context, tableName, sqlText string, kbIDs []string, format string) ([]map[string]any, error) {
	if format != "json" {
		return nil, errors.New("SereneDB retrieval requires JSON")
	}
	query, args, err := scopedQuery(tableName, sqlText, kbIDs)
	if err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	tx, err := e.db.BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, errors.New("SereneDB read transaction unavailable")
	}
	defer tx.Rollback()
	rows, err := queryMapsWith(ctx, tx, query, args...)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, errors.New("SereneDB table retrieval failed")
	}
	return rows, nil
}
